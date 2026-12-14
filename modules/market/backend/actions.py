"""Corporate actions per instrument and the adjustment factors read from them.

Only raw prices are stored. A cash dividend's factor is 1 - amount / the raw
close of the trading day before the ex-date (CRSP); splits and stock dividends
are ratios; sources that publish factors (Baostock, Tushare) are used as given.
Actions are known for the spans that were fetched; ``revision`` moves with them.
"""

from __future__ import annotations

import threading
from bisect import bisect_left, bisect_right

import numpy as np
from talyx_sdk.i18n import t

from . import calendars
from .common import DAY_NS, MarketError, iso_of_ns
from .store import DocumentStore, SeriesKey, SeriesStore, Spans

_FACTOR_KINDS = frozenset({"factor", "cash_dividend", "split", "stock_dividend"})
_MAX_TIMESTAMP_NS = np.iinfo(np.int64).max


class Actions:
    def __init__(self, documents: DocumentStore, store: SeriesStore):
        self.documents, self.store = documents, store
        self.on_commit = None
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        # instrument -> (actions revision, daily pointer revision, factors): a live bar's adjustment reads no file.
        self._factors: dict[tuple[str, SeriesKey | None], tuple[tuple, tuple[np.ndarray, np.ndarray, np.ndarray]]] = {}

    def read(self, instrument_id: str) -> dict:
        return self.documents.read(instrument_id) or {"revision": 0, "spans": [], "rows": [], "source": None}

    def write(self, instrument_id: str, rows: list[dict], *, start: int, end: int, source: str, revision: int) -> bool:
        """Merge the actions of one fetched span; returns True when anything changed."""
        with self._guard:
            lock = self._locks.setdefault(instrument_id, threading.Lock())
        with lock:
            old = self.read(instrument_id)

            def row_key(row: dict) -> tuple:
                if row["kind"] == "cash_dividend":
                    return (row["exDate"], row["kind"], str(row.get("amount") or ""))
                return (row["exDate"], row["kind"])

            existing = {row_key(r): r for r in old["rows"]}
            changed = False
            for row in rows:
                key = row_key(row)
                value = {**row, "sourceId": source}
                if existing.get(key) != value:
                    existing[key] = value
                    changed = True
            # A new document: the stored one is shared with readers (DocumentStore).
            doc = {**old, "rows": sorted(existing.values(), key=lambda r: (int(r["exDate"]), r["kind"], str(r.get("amount") or ""))),
                   "spans": Spans.add(old["spans"], start, end, "have"), "source": source,
                   "revision": max(old["revision"] + 1, revision) if changed else old["revision"]}
            self.documents.write(instrument_id, doc)
            if changed and self.on_commit is not None:
                self.on_commit(instrument_id)
            return changed

    def missing(self, instrument_id: str, start: int, end: int) -> list[tuple[int, int]]:
        return Spans.missing(self.read(instrument_id)["spans"], start, end)

    def factors(self, instrument_id: str, daily: SeriesKey | None, calendar: str = "24_7",
                after: int | None = None, before: int | None = None, *,
                as_of: int | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(ex-date times, split ratios, dividend factors) for adjusting this instrument; worked out again only when
        its actions or its daily closes changed. Queries with ``as_of`` filter raw actions before computing and never
        share the un-dated cache slot."""
        doc = self.read(instrument_id)
        rows = self.as_of_rows(self.events(doc["rows"], after, before), as_of)
        if not rows:
            return np.empty(0, np.int64), np.empty(0), np.empty(0)
        pointer = self.store.pointer(daily) if daily is not None else None
        if as_of is not None:
            return self._work_out(rows, self.store.read(daily) if pointer else {},
                                  self.reference_days(rows, calendar) if daily is not None else {},
                                  pointer["spans"] if pointer else [])
        # Keep one curve per series. Many different bar windows use the same range of events.
        version = (doc["revision"], pointer["revision"] if pointer else -1, rows[0]["exDate"], rows[-1]["exDate"])
        key = (instrument_id, daily)
        cached = self._factors.get(key)
        if cached is not None and cached[0] == version:
            return cached[1]
        factors = self._work_out(rows, self.store.read(daily) if pointer else {},
                                 self.reference_days(rows, calendar) if daily is not None else {},
                                 pointer["spans"] if pointer else [])
        self._factors[key] = (version, factors)
        return factors

    def factor_rows(self, instrument_id: str, daily: SeriesKey | None, calendar: str = "24_7",
                    after: int | None = None, before: int | None = None, *,
                    as_of: int | None = None) -> list[dict]:
        """Point-in-time adjustment factor rows carrying each factor's original ``knownAt`` and ``basis``."""
        doc = self.read(instrument_id)
        rows = self.as_of_rows(self.events(doc["rows"], after, before), as_of)
        if not rows:
            return []
        pointer = self.store.pointer(daily) if daily is not None else None
        references = self.reference_days(rows, calendar) if daily is not None else {}
        ref_close_times = self._reference_close_times(references, calendar) if references else {}
        return self._work_out_rows(rows, self.store.read(daily) if pointer else {},
                                   references, pointer["spans"] if pointer else [],
                                   ref_close_times=ref_close_times)

    @staticmethod
    def as_of_rows(rows: list[dict], as_of: int | None) -> list[dict]:
        """Keep only action rows effective (``exDate <= as_of``) and known (``knownAt <= as_of``).

        Under ``as_of``, future ex-date events are excluded before source overlay or reference-close lookup.
        Effective factor-relevant events missing or carrying an unparseable ``knownAt`` raise ``MarketError("no_data")``
        instead of being silently dropped or forged.
        """
        if as_of is None:
            return rows
        kept: list[dict] = []
        for row in rows:
            ex = int(row["exDate"])
            if ex > as_of:
                continue
            if row.get("kind") not in _FACTOR_KINDS:
                continue
            valid, known = _parse_known_at(row)
            if not valid or known is None:
                raise MarketError(
                    "no_data",
                    t("Missing or invalid knownAt for corporate action on {ex}", ex=iso_of_ns(ex)[:10]),
                    source_id=row.get("sourceId"),
                )
            if known <= as_of:
                kept.append(row)
        return kept

    @staticmethod
    def events(rows, after, before):
        """Only ex-dates that can change a requested price or fall in a research window."""
        def ex(row):
            return int(row["exDate"])
        lo = bisect_right(rows, after, key=ex) if after is not None else 0
        hi = bisect_left(rows, before, key=ex) if before is not None else len(rows)
        return rows[lo:hi]

    @staticmethod
    def reference_days(rows, calendar):
        given = {int(row["exDate"]) for row in rows if row["kind"] == "factor"}
        days = {}
        for row in rows:
            ex = int(row["exDate"])
            if row["kind"] != "cash_dividend" or ex in given or not float(row["amount"] or 0):
                continue
            if calendars.canonical(calendar) == calendars.CONTINUOUS:
                days[ex] = ex - DAY_NS
            else:
                sessions = calendars._session_midnights(calendar)
                pos = int(sessions.searchsorted(ex)) - 1
                if pos < 0:
                    raise MarketError("no_data", t("No trading calendar before ex-date {ex}", ex=iso_of_ns(ex)[:10]))
                days[ex] = int(sessions[pos])
        return days

    @staticmethod
    def _reference_close_times(references: dict[int, int], calendar: str) -> dict[int, int]:
        """Close instant of each cash dividend's reference trading session (bounded by ``exDate``)."""
        if not references:
            return {}
        if calendars.canonical(calendar) == calendars.CONTINUOUS:
            return {ex: day + DAY_NS for ex, day in references.items()}
        sessions = calendars._session_midnights(calendar)
        _, _, session_closes, _, _ = calendars._schedule(calendar)
        out: dict[int, int] = {}
        for ex, day in references.items():
            pos = int(sessions.searchsorted(day))
            if pos < len(sessions) and int(sessions[pos]) == day:
                out[ex] = min(int(session_closes[pos]), ex)
            else:
                out[ex] = ex
        return out

    @staticmethod
    def _work_out_rows(rows: list[dict], closes: dict, references: dict, spans: list, *,
                       ref_close_times: dict[int, int] | None = None) -> list[dict]:
        out: list[dict] = []
        # A source's own factor for an ex-date stands for that date's dividend and split rows.
        given = {int(row["exDate"]) for row in rows if row["kind"] == "factor"}
        # Combine multiple cash dividends on the same ex-date (e.g. regular + special dividend).
        cash_by_ex: dict[int, float] = {}
        cash_known_by_ex: dict[int, list[int | None]] = {}
        for row in rows:
            ex = int(row["exDate"])
            if ex in given and row["kind"] != "factor":
                continue
            if row["kind"] == "cash_dividend" and ex in references:
                cash_by_ex[ex] = cash_by_ex.get(ex, 0.0) + float(row["amount"] or 0.0)
                cash_known_by_ex.setdefault(ex, []).append(_known_at(row))
        emitted_cash: set[int] = set()
        for row in rows:
            ex = int(row["exDate"])
            if ex in given and row["kind"] != "factor":
                continue
            if row["kind"] in ("split", "stock_dividend"):
                out.append({
                    "exDate": ex,
                    "splitFactor": float(row["ratio"]),
                    "dividendFactor": 1.0,
                    "knownAt": _known_at(row),
                    "basis": "computed",
                })
            elif row["kind"] == "factor":
                out.append({
                    "exDate": ex,
                    "splitFactor": float(row.get("ratio") or 1.0),
                    "dividendFactor": float(row["dividendFactor"]),
                    "knownAt": _known_at(row),
                    "basis": "source",
                })
            elif ex in references and row["kind"] == "cash_dividend" and ex not in emitted_cash:
                emitted_cash.add(ex)
                previous = reference_close(closes, references[ex], spans)
                if previous is None:
                    raise MarketError("no_data", t("Missing daily reference close for cash dividend on {ex}", ex=iso_of_ns(ex)[:10]))
                knowns = cash_known_by_ex[ex]
                if any(k is None for k in knowns):
                    merged_known = None
                else:
                    ref_known = ref_close_times.get(ex) if ref_close_times is not None else None
                    merged_known = max(knowns) if ref_known is None else max(*knowns, ref_known)
                out.append({
                    "exDate": ex,
                    "splitFactor": 1.0,
                    "dividendFactor": 1.0 - cash_by_ex[ex] / previous,
                    "knownAt": merged_known,
                    "basis": "computed",
                })
        return out

    @staticmethod
    def _work_out(rows: list[dict], closes: dict, references: dict, spans: list) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        computed = Actions._work_out_rows(rows, closes, references, spans)
        return (
            np.asarray([item["exDate"] for item in computed], dtype=np.int64),
            np.asarray([item["splitFactor"] for item in computed], dtype=float),
            np.asarray([item["dividendFactor"] for item in computed], dtype=float),
        )


def _parse_known_at(row: dict) -> tuple[bool, int | None]:
    raw = row.get("knownAt")
    # The public clock uses signed 64-bit nanoseconds. An overflow is not a late disclosure.
    if isinstance(raw, str) and len(raw) <= 19 and raw.isascii() and raw.isdecimal():
        raw = int(raw)
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= _MAX_TIMESTAMP_NS:
        return True, raw
    return False, None


def _known_at(row: dict) -> int | None:
    valid, value = _parse_known_at(row)
    return value if valid else None


def reference_close(closes: dict, day: int, spans: list) -> float | None:
    if not closes:
        return None
    index = int(np.searchsorted(closes["time"], day, side="right")) - 1
    if index < 0 or not closes["close"][index] > 0:
        return None
    held = int(closes["time"][index])
    # A suspension can leave an earlier last trade. It is usable only if the source has
    # answered the intervening window, including the expected preceding session.
    if held != day and Spans.missing(spans, held + 1, day + 1):
        return None
    return float(closes["close"][index])
