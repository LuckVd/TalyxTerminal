"""Pure daily watch engine: readiness gating (G08), point-in-time adjustment & factor calculation (G06/G07),
deterministic ranking, and inter-day watch diffing (G10).

Everything here is pure and deterministic: no network, no SQLite, no wall-clock reads, and no imports of Quant or
Market private modules. All temporal inputs are filtered defensively against ``session_date`` and ``data_cutoff_at``
so perturbing any bar, corporate action, share announcement, classification, or constituent change after ``D`` can
never change ``D``'s watch list.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .domain import (
    COMPARISON_IDENTITY_KEYS,
    SCHEMA_VERSION,
    SUSPENSION_EVIDENCE_SOURCES,
    Channel,
    CoverageClass,
    DomainError,
    Mode,
    Outcome,
    Publication,
    ReasonCode,
    Validity,
    content_digest,
)
from .recipes import DailyWatchRecipe

_NS_PER_MS = 1_000_000
_NS_PER_SEC = 1_000_000_000
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_ISO_TS_RE = re.compile(
    r"^(?P<head>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?)"
    r"(?:\.(?P<frac>\d{1,9}))?"
    r"(?P<tz>[Zz]|[+-]\d{2}:\d{2}(?::\d{2})?)$"
)


# ── Pure input & result structures ─────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class WatchInputBundle:
    """All read-only Market evidence collected for one trading day ``D`` up to ``data_cutoff_at``."""

    session_date: date
    data_cutoff_at: str
    calendar_id: str
    calendar_evidence: str
    calendar_covered_until: str | None
    calendar_sessions: tuple[dict[str, Any], ...]
    members_meta: dict[str, Any]
    members: tuple[dict[str, Any], ...]
    instruments: dict[str, dict[str, Any]]
    bars: dict[str, dict[str, Any]]
    factors: dict[str, dict[str, Any]]
    classifications: dict[str, dict[str, Any]]
    shares: dict[str, dict[str, Any]]
    coverage_rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    market_downloads: tuple[dict[str, Any], ...] = ()
    suspension_evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    st: dict[str, dict[str, Any]] = field(default_factory=dict)
    data_through: str | None = None
    input_revisions: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InstrumentGateRecord:
    instrument_id: str | None
    symbol: str
    name: str | None
    coverage_class: CoverageClass
    exclusion_code: str | None
    reason: str | None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReadinessVerdict:
    ready: bool
    session_date: date
    data_cutoff_at: str
    data_through: str | None
    universe_count: int
    eligible_count: int
    excluded_explainable_count: int
    unknown_missing_count: int
    invalid_count: int
    blocking_reasons: tuple[dict[str, Any], ...]
    blocking_codes: tuple[str, ...]
    records: tuple[InstrumentGateRecord, ...]
    coverage_summary: dict[str, int]
    evidence_status: str           # "verified" | "tentative" | "blocked"
    data_quality: dict[str, Any]
    window_dates: tuple[str, ...]  # exchange trading days up to D used for rolling computation
    validated_window_bars: dict[str, tuple[tuple[str, float, float], ...]] = field(default_factory=dict, repr=False)
    validated_adjusted_closes: dict[str, tuple[float, ...]] = field(default_factory=dict, repr=False)
    tentative: bool = False
    missing_stocks: tuple[dict[str, Any], ...] = ()
    missing_limit: int = 0
    complete_count: int = 0


@dataclass(frozen=True)
class WatchComputation:
    readiness: ReadinessVerdict
    outcome: Outcome
    universe_count: int
    ranked_count: int
    selected_count: int
    excluded_count: int
    ranking: tuple[dict[str, Any], ...]
    top_list: tuple[dict[str, Any], ...]
    exclusions: tuple[dict[str, Any], ...]
    preprocessing_stats: dict[str, Any]


# ── Timestamp & date helpers ───────────────────────────────────────────────────────────────────────────────────────

_ISO_TZ_SUFFIX_RE = re.compile(r"(?P<tz>[+-]\d{2}:\d{2}(?::\d{2})?)$")


def _validate_iso_tz_offset(tz: str) -> bool:
    if tz in {"Z", "z"}:
        return True
    parts = tz[1:].split(":")
    if len(parts) not in (2, 3):
        return False
    hours, minutes = int(parts[0]), int(parts[1])
    seconds = int(parts[2]) if len(parts) == 3 else 0
    return 0 <= hours <= 23 and 0 <= minutes <= 59 and 0 <= seconds <= 59


def _parse_iso_ns_strict(raw: Any, *, field_name: str, context: dict[str, Any] | None = None) -> int:
    """Parse a timezone-aware ISO-8601 timestamp into exact UTC integer nanoseconds (zero sub-ms truncation)."""
    if isinstance(raw, bool) or not isinstance(raw, str):
        raise DomainError(
            code="invalid_timestamp",
            message=f"{field_name} must be an ISO-8601 timestamp string with timezone",  # i18n: ignore
            details={**(context or {}), field_name: raw},
        )
    text = raw.strip()
    if not text:
        raise DomainError(
            code="invalid_timestamp",
            message=f"{field_name} must not be empty",  # i18n: ignore
            details={**(context or {}), field_name: raw},
        )
    match = _ISO_TS_RE.match(text)
    if match is None:
        # Distinguish naive ISO datetimes (missing timezone) from malformed timestamps.
        try:
            probe = datetime.fromisoformat(text)
        except (ValueError, OverflowError) as exc:
            raise DomainError(
                code="invalid_timestamp",
                message=f"{field_name} is not a valid ISO-8601 timestamp",  # i18n: ignore
                details={**(context or {}), field_name: raw},
            ) from exc
        if probe.tzinfo is None:
            raise DomainError(
                code="naive_datetime",
                message="timestamp must carry a timezone",
                details={**(context or {}), "value": raw},
            )
        raise DomainError(
            code="invalid_timestamp",
            message=f"{field_name} is not a valid ISO-8601 timestamp",  # i18n: ignore
            details={**(context or {}), field_name: raw},
        )
    head = match.group("head").replace(" ", "T")
    frac = match.group("frac") or ""
    tz = match.group("tz")
    if not _validate_iso_tz_offset(tz):
        raise DomainError(
            code="invalid_timestamp",
            message=f"{field_name} has an out-of-range timezone offset",  # i18n: ignore
            details={**(context or {}), field_name: raw},
        )
    normalized_tz = "+00:00" if tz in {"Z", "z"} else tz
    try:
        moment = datetime.fromisoformat(f"{head}{normalized_tz}")
        if moment.tzinfo is None:
            raise DomainError(
                code="naive_datetime",
                message="timestamp must carry a timezone",
                details={**(context or {}), "value": raw},
            )
        delta = moment.astimezone(UTC) - _EPOCH_UTC
    except (ValueError, OverflowError) as exc:
        raise DomainError(
            code="invalid_timestamp",
            message=f"{field_name} is not a valid ISO-8601 timestamp",  # i18n: ignore
            details={**(context or {}), field_name: raw},
        ) from exc
    whole_secs = delta.days * 86_400 + delta.seconds
    subsec_ns = int(frac.ljust(9, "0")) if frac else 0
    return whole_secs * _NS_PER_SEC + subsec_ns


def _parse_iso_ms_strict(raw: Any, *, field_name: str, context: dict[str, Any] | None = None) -> int:
    return _parse_iso_ns_strict(raw, field_name=field_name, context=context) // _NS_PER_MS


def parse_iso_ns(text: Any) -> int | None:
    if text is None or text == "":
        return None
    return _parse_iso_ns_strict(text, field_name="timestamp")


def parse_iso_ms(text: Any) -> int | None:
    if text is None or text == "":
        return None
    return _parse_iso_ms_strict(text, field_name="timestamp")


def _resolve_cutoff_ns(*, cutoff_ns: int | None, cutoff_ms: int | None) -> int:
    if cutoff_ns is not None:
        return int(cutoff_ns)
    if cutoff_ms is not None:
        return int(cutoff_ms) * _NS_PER_MS
    raise DomainError(code="invalid_timestamp", message="cutoff_ns or cutoff_ms is required")


def _parse_iso_date_strict(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.isoformat() == text else None


def _ns_to_local_date(value: Any, timezone: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise DomainError(code="invalid_date", message="boolean value is not a valid date", details={"value": value})
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        strict = _parse_iso_date_strict(text)
        if strict is None:
            raise DomainError(code="invalid_date", message="invalid calendar date", details={"value": text})
        return strict
    if text.lstrip("-").isdigit():
        ns = int(text)
        try:
            return datetime.fromtimestamp(ns / 1_000_000_000, tz=ZoneInfo(timezone)).date().isoformat()
        except (ValueError, OverflowError, OSError) as exc:
            raise DomainError(code="invalid_date", message="timestamp out of range", details={"value": text}) from exc
    normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    tz_match = _ISO_TZ_SUFFIX_RE.search(normalized)
    if tz_match and not _validate_iso_tz_offset(tz_match.group("tz")):
        raise DomainError(code="invalid_date", message="invalid timezone offset", details={"value": text})
    try:
        moment = datetime.fromisoformat(normalized)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(ZoneInfo(timezone)).date().isoformat()
    except (ValueError, OverflowError) as exc:
        raise DomainError(code="invalid_date", message="invalid ISO date/timestamp", details={"value": text}) from exc


def _local_midnight_ns(day_iso: str, timezone: str) -> int:
    day = date.fromisoformat(day_iso)
    moment = datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(timezone))
    return int(moment.astimezone(UTC).timestamp()) * 1_000_000_000


def _gap_bounds_ns(gap: dict[str, Any]) -> tuple[int | None, int | None]:
    def to_ns(raw: Any) -> int | None:
        if raw is None:
            return None
        text = str(raw).strip()
        if text.lstrip("-").isdigit():
            return int(text)
        normalized = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        moment = datetime.fromisoformat(normalized)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return int(round(moment.astimezone(UTC).timestamp() * 1_000_000_000))
    return to_ns(gap.get("start")), to_ns(gap.get("end"))


def _is_trusted_suspension(evidence: dict[str, Any] | None,
                           trusted_sources: frozenset[str]) -> bool:
    if not isinstance(evidence, dict) or evidence.get("suspended") is not True:
        return False
    detail = evidence.get("evidence")
    if not isinstance(detail, dict):
        return False
    if detail.get("source") not in trusted_sources:
        return False
    start, end, receipt = detail.get("from"), detail.get("to"), detail.get("receipt")
    if not start or not end or not receipt:
        return False
    return True


def _suspension_covers_day(evidence: dict[str, Any], day_iso: str, timezone: str) -> bool:
    detail = evidence["evidence"]
    try:
        start_day = _ns_to_local_date(detail["from"], timezone)
        end_day = _ns_to_local_date(detail["to"], timezone)
    except DomainError:
        return False
    if not start_day or not end_day:
        return False
    return start_day <= day_iso <= end_day


# ── Point-in-time market adjustment & reference extraction ─────────────────────────────────────────────────────────

def round_adjusted(values: np.ndarray) -> np.ndarray:
    """Matches Market's ``bars.round_adjusted``: 4 decimals, or more below 1 for 6 significant digits."""
    safe = np.where((values == 0) | ~np.isfinite(values), 1.0, values)
    with np.errstate(divide="ignore", invalid="ignore"):
        magnitude = np.floor(np.log10(np.abs(safe)))
    decimals = np.clip(5 - magnitude, 4, 12).astype(np.int64)
    result = values.copy()
    for digits in np.unique(decimals):
        mask = (decimals == digits) & np.isfinite(values)
        if mask.any():
            result[mask] = np.round(values[mask], int(digits))
    return result


def _extract_pit_factor_events_with_known(
    factor_rows: list[dict[str, Any]],
    *,
    session_date_iso: str,
    cutoff_ns: int,
) -> list[tuple[str, float, float, int]]:
    """Strictly validate factor row dates/timestamps and extract participating point-in-time events with ``knownAt``.

    Every row's ``exDate`` (strict ``YYYY-MM-DD`` calendar date) and ``knownAt`` (mandatory timezone-aware ISO-8601,
    parsed to exact UTC nanoseconds without sub-millisecond truncation) are validated unconditionally so malformed or
    missing timestamps cannot silently participate or raise unhandled exceptions. Valid future events
    (``exDate > session_date_iso`` or ``knownAt > cutoff_ns``) are ignored without affecting historical dates (G07).
    """
    events: list[tuple[str, float, float, int]] = []
    for idx, row in enumerate(factor_rows):
        if not isinstance(row, dict):
            raise DomainError(
                code="invalid_factor_row",
                message="复权因子记录结构非法（必须为对象）",  # i18n: ignore
                details={"index": idx},
            )
        raw_ex = row.get("exDate")
        ex_date = _parse_iso_date_strict(raw_ex)
        if ex_date is None:
            raise DomainError(
                code="invalid_factor_date",
                message="复权事件 exDate 非法或不存在，禁止参与复权计算",  # i18n: ignore
                details={"index": idx, "exDate": raw_ex},
            )
        raw_known = row.get("knownAt")
        if raw_known is None:
            raise DomainError(
                code="missing_factor_known_at",
                message="复权事件缺少 knownAt 已知时间，无可信替代证据，禁止参与复权计算",  # i18n: ignore
                details={"index": idx, "exDate": ex_date, "knownAt": None},
            )
        try:
            known_ns = _parse_iso_ns_strict(
                raw_known, field_name="knownAt", context={"index": idx, "exDate": ex_date},
            )
        except DomainError as exc:
            raise DomainError(
                code="invalid_factor_known_at",
                message=f"复权事件 knownAt 时间戳非法: {exc.message}",  # i18n: ignore
                details={"index": idx, "exDate": ex_date, "knownAt": raw_known, "reason": exc.code},
            ) from exc
        if ex_date > session_date_iso:
            continue
        if known_ns > cutoff_ns:
            continue
        raw_split = row.get("splitFactor") if row.get("splitFactor") is not None else 1.0
        raw_div = row.get("dividendFactor") if row.get("dividendFactor") is not None else 1.0
        if isinstance(raw_split, bool) or isinstance(raw_div, bool):
            raise DomainError(code="invalid_factor_row", message="boolean adjustment factor is not allowed",
                              details={"index": idx, "exDate": ex_date})
        try:
            split = float(raw_split)
            div = float(raw_div)
        except (TypeError, ValueError) as exc:
            raise DomainError(code="invalid_factor_row", message="non-numeric adjustment factor",
                              details={"index": idx, "exDate": ex_date}) from exc
        if not (math.isfinite(split) and split > 0 and math.isfinite(div) and div > 0):
            raise DomainError(code="invalid_factor_row", message="non-finite or non-positive adjustment factor",
                              details={"index": idx, "exDate": ex_date})
        events.append((ex_date, split, div, known_ns))
    events.sort(key=lambda item: (item[0], item[3]))
    return events


def _extract_pit_factor_events(
    factor_rows: list[dict[str, Any]],
    *,
    session_date_iso: str,
    cutoff_ns: int,
) -> list[tuple[str, float, float]]:
    """Strictly validate factor row dates/timestamps and extract participating point-in-time events."""
    return [
        (ex_date, split, div)
        for ex_date, split, div, _known_ns in _extract_pit_factor_events_with_known(
            factor_rows, session_date_iso=session_date_iso, cutoff_ns=cutoff_ns,
        )
    ]


def adjust_close_pit(dates: list[str], raw_closes: np.ndarray, factor_rows: list[dict[str, Any]], *,
                     session_date_iso: str, cutoff_ms: int | None = None, cutoff_ns: int | None = None,
                     adjustment: str) -> np.ndarray:
    """Point-in-time backward adjustment anchored at ``session_date_iso``.

    Only adjustment rows with ``exDate <= session_date_iso`` and exact ``knownAt <= cutoff_ns`` participate; valid rows
    strictly after ``session_date_iso`` or strictly after ``cutoff_ns`` are ignored so future corporate actions never
    leak into historical watch lists.
    """
    if adjustment == "raw" or not factor_rows:
        return raw_closes.astype(float, copy=True)
    resolved_cutoff_ns = _resolve_cutoff_ns(cutoff_ns=cutoff_ns, cutoff_ms=cutoff_ms)
    events = _extract_pit_factor_events(factor_rows, session_date_iso=session_date_iso, cutoff_ns=resolved_cutoff_ns)
    if not events or len(dates) == 0:
        return raw_closes.astype(float, copy=True)
    ex_dates = [item[0] for item in events]
    steps = np.asarray(
        [(1.0 / split) * (div if adjustment == "split_dividend" else 1.0) for _, split, div in events],
        dtype=np.float64,
    )
    # Price multiplier anchored at session_date: product of steps for all exDates strictly after each bar's date.
    price_cum = np.concatenate((np.cumprod(steps[::-1])[::-1], [1.0]))
    import bisect
    indices = np.asarray([bisect.bisect_right(ex_dates, d) for d in dates], dtype=np.int64)
    multipliers = price_cum[indices]
    adjusted = round_adjusted(raw_closes.astype(np.float64) * multipliers)
    if not np.all(np.isfinite(adjusted) & (adjusted > 0)):
        raise DomainError(code="invalid_adjusted_close", message="adjusted close contains non-finite or non-positive values")
    return adjusted


def resolve_industry_pit(rows: list[dict[str, Any]], *, session_date_iso: str,
                         cutoff_ms: int | None = None, cutoff_ns: int | None = None,
                         timezone: str) -> str | None:
    """Point-in-time industry at ``session_date_iso``, matching Quant's sector-else-industry precedence."""
    resolved_cutoff_ns = _resolve_cutoff_ns(cutoff_ns=cutoff_ns, cutoff_ms=cutoff_ms)
    eligible: list[dict[str, Any]] = []
    for row in rows:
        name = row.get("name")
        if not name:
            continue
        raw_known = row.get("knownAt")
        if raw_known is None:
            raise DomainError(
                code="missing_known_at",
                message="行业分类记录缺少 knownAt 已知时间",  # i18n: ignore
                details={"name": name},
            )
        known_ns = _parse_iso_ns_strict(raw_known, field_name="knownAt")
        if known_ns > resolved_cutoff_ns:
            continue
        start = _ns_to_local_date(row.get("start"), timezone) if row.get("start") is not None else None
        end = _ns_to_local_date(row.get("end"), timezone) if row.get("end") is not None else None
        if start is not None and session_date_iso < start:
            continue
        if end is not None and session_date_iso >= end:
            continue
        eligible.append({**row, "_start": start or "", "_known": known_ns})
    if not eligible:
        return None
    level = "sector" if any(r.get("level") == "sector" for r in eligible) else "industry"
    matched = [r for r in eligible if r.get("level") == level]
    if not matched:
        return None
    matched.sort(key=lambda r: (r["_start"], r["_known"]))
    return str(matched[-1]["name"])


def _parse_pit_share_records(
    rows: list[dict[str, Any]],
    *,
    cutoff_ns: int,
    kind: str,
    timezone: str,
) -> list[tuple[int, str | None, float]]:
    """Extract sorted ``(known_ns, report_date_iso, shares)`` records of ``kind`` known on or before ``cutoff_ns``."""
    records: list[tuple[int, str | None, float]] = []
    for row in rows:
        if row.get("kind") != kind:
            continue
        raw_known = row.get("knownAt")
        if raw_known is None:
            raise DomainError(
                code="missing_known_at",
                message="股本记录缺少 knownAt 已知时间",  # i18n: ignore
                details={"date": row.get("date"), "kind": kind},
            )
        known_ns = _parse_iso_ns_strict(raw_known, field_name="knownAt")
        if known_ns > cutoff_ns:
            continue
        try:
            value = float(row["shares"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(value) and value > 0):
            continue
        raw_date = row.get("date")
        rep_date = _ns_to_local_date(raw_date, timezone) if raw_date is not None else None
        records.append((known_ns, rep_date, value))
    records.sort(key=lambda item: item[0])
    return records


def _apply_pit_split_alignment(
    shares_val: float,
    report_date: str | None,
    *,
    as_of_date: str,
    as_of_cutoff_ns: int,
    split_events: list[tuple[str, float, float, int]],
) -> float:
    """Adjust reported shares by known split factors strictly between ``report_date`` and ``as_of_date`` (zero lookahead)."""
    if report_date is None or not split_events:
        return shares_val
    mult = 1.0
    for ex_date, split, _div, ev_known_ns in split_events:
        if split != 1.0 and report_date < ex_date <= as_of_date and ev_known_ns <= as_of_cutoff_ns:
            mult *= split
    return shares_val * mult


def resolve_shares_pit(
    rows: list[dict[str, Any]],
    *,
    cutoff_ms: int | None = None,
    cutoff_ns: int | None = None,
    kind: str = "outstanding",
    split_adjust: bool = False,
    session_date_iso: str | None = None,
    factor_rows: list[dict[str, Any]] | None = None,
    timezone: str = "Asia/Shanghai",
) -> float | None:
    """Most recent ``kind`` (``outstanding`` or ``float``) shares known on or before ``cutoff_ns``.

    When ``split_adjust=True`` and ``session_date_iso`` is given, aligns the reported share count by all known split
    events in ``(report_date, session_date_iso]`` with ``knownAt <= cutoff_ns`` (zero lookahead).
    """
    resolved_cutoff_ns = _resolve_cutoff_ns(cutoff_ns=cutoff_ns, cutoff_ms=cutoff_ms)
    records = _parse_pit_share_records(rows, cutoff_ns=resolved_cutoff_ns, kind=kind, timezone=timezone)
    if not records:
        return None
    _known_ns, rep_date, value = records[-1]
    if split_adjust and session_date_iso is not None and factor_rows:
        events = _extract_pit_factor_events_with_known(
            list(factor_rows), session_date_iso=session_date_iso, cutoff_ns=resolved_cutoff_ns,
        )
        return _apply_pit_split_alignment(
            value, rep_date, as_of_date=session_date_iso, as_of_cutoff_ns=resolved_cutoff_ns, split_events=events,
        )
    return value


def _window_day_cutoffs_ns(
    calendar_sessions: tuple[dict[str, Any], ...],
    window_dates: list[str],
    *,
    session_date_iso: str,
    cutoff_ns: int,
    timezone: str,
) -> list[int]:
    """Per-trading-day close cutoff timestamps (strictly capped at ``cutoff_ns``) for rolling PIT share alignment."""
    close_by_day = {str(s["date"]): s.get("close") for s in calendar_sessions if s.get("date")}
    zone = ZoneInfo(timezone)
    cutoffs: list[int] = []
    for d in window_dates:
        if d == session_date_iso:
            cutoffs.append(cutoff_ns)
            continue
        raw_close = close_by_day.get(d)
        day_ns: int | None = None
        if isinstance(raw_close, str) and raw_close.strip():
            try:
                day_ns = _parse_iso_ns_strict(raw_close, field_name="sessionClose")
            except DomainError:
                day_ns = None
        if day_ns is None:
            parsed_d = date.fromisoformat(d)
            moment = datetime(parsed_d.year, parsed_d.month, parsed_d.day, 15, 0, 0, tzinfo=zone)
            delta = moment.astimezone(UTC) - _EPOCH_UTC
            day_ns = (delta.days * 86_400 + delta.seconds) * _NS_PER_SEC
        cutoffs.append(min(day_ns, cutoff_ns))
    return cutoffs


def _resolve_shares_series_pit(
    rows: list[dict[str, Any]],
    *,
    window_dates: list[str],
    day_cutoffs_ns: list[int],
    cutoff_ns: int,
    kind: str,
    timezone: str,
    split_adjust: bool,
    split_events: list[tuple[str, float, float, int]],
) -> pd.Series:
    """Strictly causal daily share series aligned to ``window_dates`` (zero lookahead)."""
    import bisect

    records = _parse_pit_share_records(rows, cutoff_ns=cutoff_ns, kind=kind, timezone=timezone)
    if not records:
        return pd.Series(np.nan, index=window_dates, dtype=np.float64)
    known_arr = [item[0] for item in records]
    values = np.full(len(window_dates), np.nan, dtype=np.float64)
    for idx, (d, d_cutoff_ns) in enumerate(zip(window_dates, day_cutoffs_ns, strict=True)):
        pos = bisect.bisect_right(known_arr, d_cutoff_ns) - 1
        if pos < 0:
            continue
        _kn, rep_date, sh_val = records[pos]
        if split_adjust:
            sh_val = _apply_pit_split_alignment(
                sh_val, rep_date, as_of_date=d, as_of_cutoff_ns=d_cutoff_ns, split_events=split_events,
            )
        values[idx] = sh_val
    return pd.Series(values, index=window_dates, dtype=np.float64)


# ── Readiness Gate (G08) ───────────────────────────────────────────────────────────────────────────────────────────

def _check_market_downloads(downloads: tuple[dict[str, Any], ...], universe_ids: set[str],
                            market: str, session_date_iso: str) -> list[dict[str, Any]]:
    """Block if an active or partially failed Market download overlaps this market/universe and cannot be proven
    unrelated (v1 §5.2-2)."""
    issues: list[dict[str, Any]] = []
    for job in downloads:
        state = str(job.get("state") or "")
        job_market = job.get("market")
        if job_market and job_market != market:
            continue
        job_end = str(job.get("end") or "")[:10] if job.get("end") else None
        if job_end and job_end < session_date_iso and state not in {"running", "queued"}:
            continue
        if state in {"running", "queued"}:
            issues.append({
                "code": ReasonCode.MARKET_INCOMPLETE.value,
                "message": "行情下载任务仍在写入中，当前交易日数据未定稿",
                "evidence": {"jobId": job.get("jobId"), "state": state},
            })
            continue
        failures = job.get("failures") or []
        failure_counts = job.get("failureCounts") or {}
        total_failures = sum(int(v) for v in failure_counts.values()) if isinstance(failure_counts, dict) else 0
        if failures or total_failures > 0:
            # Only safe to ignore if EVERY failure explicitly names an instrumentId proven outside this universe
            # and failure_counts matches the listed failures.
            listed_ids = {f.get("instrumentId") for f in failures if isinstance(f, dict) and f.get("instrumentId")}
            proven_unrelated = (
                bool(failures)
                and len(listed_ids) == len(failures)
                and (total_failures == 0 or total_failures == len(failures))
                and listed_ids.isdisjoint(universe_ids)
            )
            if not proven_unrelated:
                affected = sorted(listed_ids & universe_ids)
                issues.append({
                    "code": ReasonCode.MARKET_INCOMPLETE.value,
                    "message": "关联行情采集任务存在部分失败且无法证明与当前股票池无关",
                    "evidence": {"jobId": job.get("jobId"), "state": state,
                                 "failureCount": max(len(failures), total_failures),
                                 "affectedInstruments": affected[:20]},
                })
    return issues


def _parse_finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _safe_nonneg_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _parse_and_validate_window_bars(
    bar_data: dict[str, Any], *, window_start_iso: str, day_iso: str,
) -> tuple[dict[str, tuple[float, float]], tuple[str, str, dict[str, Any]] | None]:
    """Validate every bar record in ``[window_start_iso, day_iso]`` while strictly ignoring future bars ``> day_iso``.

    Distinguishes absent trading dates (which stay absent in ``by_day``) from present-but-corrupt records (non-positive
    close, NaN/Inf, negative volume, or conflicting duplicate trading dates), which return an explicit invalid issue.
    """
    raw_dates = bar_data.get("dates")
    raw_closes = bar_data.get("close")
    raw_volumes = bar_data.get("volume")
    if not isinstance(raw_dates, (list, tuple)) or not isinstance(raw_closes, (list, tuple)) \
            or not isinstance(raw_volumes, (list, tuple)):
        return {}, ("invalid_bar_columns", "日线行情列缺失或结构非法", {})
    if not (len(raw_dates) == len(raw_closes) == len(raw_volumes)):
        return {}, (
            "invalid_bar_columns",
            "日线行情日期/收盘价/成交量列长度不一致",
            {"dates": len(raw_dates), "close": len(raw_closes), "volume": len(raw_volumes)},
        )

    by_day: dict[str, tuple[float, float]] = {}
    invalid_dates: list[str] = []
    conflicting_dups: list[dict[str, Any]] = []
    invalid_closes: list[dict[str, Any]] = []
    invalid_volumes: list[dict[str, Any]] = []

    for raw_d, raw_c, raw_v in zip(raw_dates, raw_closes, raw_volumes, strict=True):
        d = _parse_iso_date_strict(raw_d)
        if d is None:
            invalid_dates.append(str(raw_d))
            continue
        if d > day_iso or d < window_start_iso:
            continue
        c = _parse_finite_float(raw_c)
        v = _parse_finite_float(raw_v)
        if c is None or c <= 0:
            invalid_closes.append({"date": d, "close": None if c is None else c})
            continue
        if v is None or v < 0:
            invalid_volumes.append({"date": d, "volume": None if v is None else v})
            continue
        existing = by_day.get(d)
        if existing is not None:
            if existing != (c, v):
                conflicting_dups.append({
                    "date": d,
                    "first": {"close": existing[0], "volume": existing[1]},
                    "second": {"close": c, "volume": v},
                })
        else:
            by_day[d] = (c, v)

    if invalid_dates:
        return by_day, (
            "invalid_bar_date",
            "历史行情窗口包含非法交易日期",
            {"sample": invalid_dates[:10], "count": len(invalid_dates)},
        )
    if conflicting_dups:
        return by_day, (
            "duplicate_conflicting_bar_date",
            "历史行情窗口存在冲突重复交易日记录",
            {"sample": conflicting_dups[:10], "count": len(conflicting_dups)},
        )
    if invalid_closes:
        return by_day, (
            "invalid_historical_close",
            f"历史行情窗口存在 {len(invalid_closes)} 条非法收盘价（非正/NaN/Inf），禁止污染因子计算",  # i18n: ignore
            {"sample": invalid_closes[:10], "count": len(invalid_closes)},
        )
    if invalid_volumes:
        return by_day, (
            "invalid_historical_volume",
            f"历史行情窗口存在 {len(invalid_volumes)} 条非法成交量（负值/NaN/Inf）",  # i18n: ignore
            {"sample": invalid_volumes[:10], "count": len(invalid_volumes)},
        )
    return by_day, None


def _validate_factor_evidence_and_adjustment(
    fac_doc: dict[str, Any] | None,
    *,
    f_dates: list[str],
    f_raw_closes: np.ndarray,
    first_bar_date: str,
    day_iso: str,
    cutoff_ns: int,
    recipe: DailyWatchRecipe,
) -> tuple[np.ndarray | None, tuple[CoverageClass, str, str, dict[str, Any]] | None]:
    """Verify adjustment factor evidence completeness and point-in-time adjusted close validity."""
    if not isinstance(fac_doc, dict):
        return None, (
            CoverageClass.UNKNOWN_MISSING,
            "missing_adjustment_factors",
            "缺少必需的复权因子响应记录，无法确认无复权事件还是未采集",
            {"sessionDate": day_iso, "adjustment": recipe.adjustment},
        )
    if fac_doc.get("problem"):
        return None, (
            CoverageClass.UNKNOWN_MISSING,
            "factors_error",
            "复权因子读取返回异常或未采集",
            {"problem": fac_doc.get("problem"), "revision": fac_doc.get("revision")},
        )
    if fac_doc.get("truncated") or fac_doc.get("paginationError"):
        return None, (
            CoverageClass.UNKNOWN_MISSING,
            "factors_pagination_incomplete",
            "复权因子分页未完整读取",
            {"truncated": bool(fac_doc.get("truncated")), "paginationError": fac_doc.get("paginationError")},
        )
    rows = fac_doc.get("rows")
    if rows is None or not isinstance(rows, (list, tuple)):
        return None, (
            CoverageClass.INVALID,
            "invalid_factors_payload",
            "复权因子 rows 结构非法",
            {},
        )
    if "total" in fac_doc and fac_doc["total"] is not None:
        total = _safe_nonneg_int(fac_doc["total"])
        if total is None or len(rows) != total:
            return None, (
                CoverageClass.UNKNOWN_MISSING,
                "factors_total_mismatch",
                "复权因子返回行数与接口声明总量不一致",
                {"expectedTotal": fac_doc["total"], "receivedRows": len(rows)},
            )
    if fac_doc.get("metaPresent") is False:
        return None, (
            CoverageClass.UNKNOWN_MISSING,
            "factors_coverage_unknown",
            "复权因子响应缺少覆盖元数据，无法证明已采集",
            {"sessionDate": day_iso},
        )

    has_span_fields = ("start" in fac_doc) or ("end" in fac_doc)
    if has_span_fields:
        try:
            cov_start = _ns_to_local_date(fac_doc.get("start"), recipe.timezone)
            cov_end = _ns_to_local_date(fac_doc.get("end"), recipe.timezone)
        except DomainError as exc:
            return None, (
                CoverageClass.INVALID,
                "invalid_factors_coverage_date",
                "复权因子覆盖区间起止日期非法",
                {"start": fac_doc.get("start"), "end": fac_doc.get("end"), "reason": exc.code},
            )
        if cov_start is None or cov_end is None or cov_start > cov_end:
            return None, (
                CoverageClass.UNKNOWN_MISSING,
                "factors_coverage_unknown",
                "复权因子缺少有效覆盖区间（未采集或覆盖未知）",
                {"start": fac_doc.get("start"), "end": fac_doc.get("end"), "source": fac_doc.get("source")},
            )
        if fac_doc.get("metaPresent") is True and fac_doc.get("source") is None:
            return None, (
                CoverageClass.UNKNOWN_MISSING,
                "factors_source_unknown",
                "复权因子缺少可信数据源证据",
                {"start": cov_start, "end": cov_end},
            )
        if cov_end < day_iso or cov_start > first_bar_date:
            return None, (
                CoverageClass.UNKNOWN_MISSING,
                "factors_coverage_incomplete",
                f"复权因子覆盖区间 [{cov_start}, {cov_end}] 未覆盖因子窗口 [{first_bar_date}, {day_iso}]",  # i18n: ignore
                {"coverageStart": cov_start, "coverageEnd": cov_end,
                 "requiredStart": first_bar_date, "requiredEnd": day_iso},
            )
    else:
        rev = fac_doc.get("revision")
        if not rows and (rev is None or isinstance(rev, bool) or int(rev) <= 0) and not fac_doc.get("source"):
            return None, (
                CoverageClass.UNKNOWN_MISSING,
                "factors_unverified",
                "复权因子为空且缺少采集版本或数据源证据，无法区分无复权事件与未采集",
                {"revision": rev, "source": fac_doc.get("source")},
            )

    try:
        adjusted = adjust_close_pit(
            f_dates, f_raw_closes, list(rows),
            session_date_iso=day_iso, cutoff_ns=cutoff_ns, adjustment=recipe.adjustment,
        )
    except DomainError as exc:
        return None, (
            CoverageClass.INVALID,
            exc.code,
            exc.message,
            dict(exc.details or {}),
        )
    return adjusted, None


def _missing_field_for_code(code: str | None) -> str:
    text = str(code or "")
    if text in {"missing_bar_series", "missing_bar_on_session", "zero_volume_unconfirmed"} or text.startswith("bar_gap"):
        return "bars"
    if text in {"missing_adjustment_factors", "factors_error", "factors_pagination_incomplete",
                "factors_total_mismatch", "factors_coverage_unknown", "factors_source_unknown",
                "factors_coverage_incomplete", "factors_unverified", "invalid_factors_payload",
                "invalid_factors_coverage_date"}:
        return "actions"
    if text in {"missing_industry_classification", "classification_error", "invalid_classification_row"}:
        return "classification"
    if text in {"missing_outstanding_shares", "missing_float_shares", "shares_error",
                "invalid_shares_row"}:
        return "shares"
    if text in {"unmapped_constituent"}:
        return "identity"
    if text in {"st_excluded"}:
        return "st"
    if text.startswith("invalid_bar") or text.startswith("duplicate_conflicting") or text in {
            "invalid_bar_values", "invalid_instrument_date", "listed_after_session"}:
        return "bars"
    return text or "data"


def _minv_st_session_status(
    st_doc: dict[str, Any] | None,
    *,
    day_iso: str,
    cutoff_ns: int,
) -> dict[str, Any]:
    """Point-in-time ST evidence for one session without guessing missing history.

    A missing ST document (or a document without a row for ``day_iso``) never blocks and is reported as
    undocumented. Only a row dated ``day_iso`` with ``knownAt <= cutoff_ns`` and ``isST=True`` excludes the stock.
    """
    doc = st_doc if isinstance(st_doc, dict) else {}
    rows = doc.get("rows") if isinstance(doc.get("rows"), (list, tuple)) else []
    documented = bool(doc) and (
        doc.get("metaPresent") is True
        or (isinstance(doc.get("revision"), int) and not isinstance(doc.get("revision"), bool) and doc["revision"] > 0)
        or bool(rows)
    )
    known_st = False
    session_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("date") or "") != day_iso:
            continue
        session_rows += 1
        raw_known = row.get("knownAt")
        if raw_known is None:
            continue
        try:
            known_ns = _parse_iso_ns_strict(raw_known, field_name="knownAt")
        except DomainError:
            continue
        if known_ns > cutoff_ns:
            continue
        if bool(row.get("isST")):
            known_st = True
    return {
        "documented": documented,
        "knownSt": known_st,
        "sessionRows": session_rows,
        "revision": doc.get("revision"),
        "problem": doc.get("problem"),
    }


def evaluate_watch_readiness(
    bundle: WatchInputBundle,
    recipe: DailyWatchRecipe,
    *,
    trusted_suspension_sources: frozenset[str] = SUSPENSION_EVIDENCE_SOURCES,
    strict_fact_coverage: bool = True,
    allow_tentative: bool = False,
) -> ReadinessVerdict:
    """Strictly verify calendar, Market tasks, point-in-time constituents and per-instrument coverage (G08).

    Any unexplained missing constituent/price/fact blocks publication with explicit reason codes rather than silently
    dropping missing stocks or fabricating suspensions.
    """
    day_iso = bundle.session_date.isoformat()
    cutoff_ns = _parse_iso_ns_strict(bundle.data_cutoff_at, field_name="dataCutoffAt")
    minv_recipe = recipe.factor_kind == "min_variance_weights"
    st_stats: dict[str, int] = {
        "constituentCount": 0,
        "documentedCount": 0,
        "undocumentedCount": 0,
        "sessionRowCount": 0,
        "knownStExcludedCount": 0,
    }
    blocking: list[dict[str, Any]] = []
    records: list[InstrumentGateRecord] = []

    # 1. Exchange calendar verification
    sessions_up_to_d = sorted(
        (s for s in bundle.calendar_sessions if str(s.get("date") or "") <= day_iso),
        key=lambda s: str(s["date"]),
    )
    session_dates = [str(s["date"]) for s in sessions_up_to_d]
    if bundle.calendar_evidence != "verified" or not bundle.calendar_covered_until \
            or bundle.calendar_covered_until < day_iso:
        blocking.append({
            "code": ReasonCode.CALENDAR_UNKNOWN.value,
            "message": f"交易所日历 {bundle.calendar_id} 未覆盖或未证实观测日 {day_iso}",  # i18n: ignore
            "evidence": {"calendarId": bundle.calendar_id, "evidence": bundle.calendar_evidence,
                         "coveredUntil": bundle.calendar_covered_until},
        })
    elif day_iso not in session_dates:
        blocking.append({
            "code": ReasonCode.CALENDAR_UNKNOWN.value,
            "message": f"{day_iso} 非 {bundle.calendar_id} 交易所交易日（休市日不生成新截面）",  # i18n: ignore
            "evidence": {"calendarId": bundle.calendar_id, "sessionDate": day_iso},
        })

    required_bars = recipe.warmup_bars + 1
    if len(session_dates) < required_bars:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"交易所日历窗口不足 {required_bars} 个交易日（仅 {len(session_dates)} 日）",  # i18n: ignore
            "evidence": {"requiredBars": required_bars, "availableBars": len(session_dates)},
        })
    window_dates = tuple(session_dates)
    window_start_iso = window_dates[0] if window_dates else day_iso

    # 2. Point-in-time constituents & universe completeness verification
    members_meta = bundle.members_meta or {}
    members_problem = members_meta.get("problem")
    if members_problem:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "成分股历史数据返回异常，无法确认时点股票池",
            "evidence": {"membersProblem": members_problem},
        })
    if members_meta.get("truncated") or members_meta.get("paginationError"):
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "成分股分页查询未完整返回，无法证明股票池完整",
            "evidence": {"truncated": bool(members_meta.get("truncated")),
                         "paginationError": members_meta.get("paginationError")},
        })
    if members_meta.get("metaPresent") is False:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "成分股响应缺少覆盖元数据，无法验证股票池完整性",
            "evidence": {"membersMeta": members_meta},
        })
    members_rev = members_meta.get("revision")
    if members_rev is not None and (isinstance(members_rev, bool) or not isinstance(members_rev, int) or members_rev <= 0):
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "成分股历史文档版本非法或未采集（revision <= 0）",  # i18n: ignore
            "evidence": {"revision": members_rev},
        })
    try:
        meta_start = _ns_to_local_date(members_meta.get("start"), recipe.timezone) if members_meta.get("start") else None
    except DomainError as exc:
        meta_start = None
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "成分股元数据 start 日期非法",  # i18n: ignore
            "evidence": {"membersStart": members_meta.get("start"), "reason": exc.code},
        })
    if meta_start is not None and meta_start > day_iso:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"观测日 {day_iso} 早于指数成分股历史起点 {meta_start}",  # i18n: ignore
            "evidence": {"membersStart": meta_start, "sessionDate": day_iso},
        })

    declared_total: int | None = None
    if "total" in members_meta and members_meta["total"] is not None:
        declared_total = _safe_nonneg_int(members_meta["total"])
        if declared_total is None:
            blocking.append({
                "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
                "message": "成分股元数据 total 字段非法",  # i18n: ignore
                "evidence": {"total": members_meta["total"]},
            })
        elif len(bundle.members) != declared_total:
            blocking.append({
                "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
                "message": f"成分股返回条数（{len(bundle.members)}）与接口分页声明总量（{declared_total}）不一致，股票池不完整",  # i18n: ignore
                "evidence": {"declaredMemberTotal": declared_total, "receivedMembers": len(bundle.members)},
            })

    declared_expected: int | None = None
    if "expectedCount" in members_meta and members_meta["expectedCount"] is not None:
        declared_expected = _safe_nonneg_int(members_meta["expectedCount"])
        if declared_expected is None or declared_expected < 1:
            declared_expected = None
            blocking.append({
                "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
                "message": "成分股元数据 expectedCount 字段非法",  # i18n: ignore
                "evidence": {"expectedCount": members_meta["expectedCount"]},
            })

    active_members: list[dict[str, Any]] = []
    future_known_at_members: list[dict[str, Any]] = []
    invalid_window_members: list[dict[str, Any]] = []
    for row in bundle.members:
        try:
            start = _ns_to_local_date(row.get("start"), recipe.timezone) if row.get("start") is not None else None
            end = _ns_to_local_date(row.get("end"), recipe.timezone) if row.get("end") is not None else None
        except DomainError:
            invalid_window_members.append({
                "symbol": row.get("symbol") or row.get("code"),
                "start": row.get("start"),
                "end": row.get("end"),
            })
            continue
        if start is not None and end is not None and start > end:
            invalid_window_members.append({"symbol": row.get("symbol") or row.get("code"), "start": start, "end": end})
            continue
        if start is not None and day_iso < start:
            continue
        if end is not None and day_iso > end:
            continue
        raw_known = row.get("knownAt")
        if raw_known is None:
            invalid_window_members.append({
                "symbol": row.get("symbol") or row.get("code"),
                "knownAt": None,
                "reason": "missing_known_at",
            })
            continue
        try:
            known_ns = _parse_iso_ns_strict(raw_known, field_name="knownAt")
        except DomainError:
            invalid_window_members.append({"symbol": row.get("symbol") or row.get("code"), "knownAt": raw_known})
            continue
        if known_ns > cutoff_ns:
            future_known_at_members.append({
                "instrumentId": row.get("instrumentId"),
                "symbol": row.get("symbol") or row.get("code"),
                "knownAt": raw_known,
            })
            continue
        active_members.append(row)

    if invalid_window_members:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "成分股包含非法有效期或非法 knownAt 时间戳",  # i18n: ignore
            "evidence": {"count": len(invalid_window_members), "sample": invalid_window_members[:10]},
        })
    if future_known_at_members:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"存在 {len(future_known_at_members)} 条覆盖观测日但 knownAt 晚于数据截止时间的成分记录，无法证明时点股票池完整",  # i18n: ignore
            "evidence": {"futureKnownAtCount": len(future_known_at_members),
                         "activeConstituentCount": len(active_members),
                         "sample": future_known_at_members[:10]},
        })
    # Market's `total` is checked strictly for pagination/return-count integrity above and NEVER treated as
    # independent evidence of the index's expected constituent size (Market filters by knownAt before setting total).
    if recipe.expected_constituent_count is not None and declared_expected is not None \
            and recipe.expected_constituent_count != declared_expected:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"配方预期成分数（{recipe.expected_constituent_count}）与市场独立规模证明（{declared_expected}）冲突",  # i18n: ignore
            "evidence": {"recipeExpectedConstituentCount": recipe.expected_constituent_count,
                         "marketExpectedConstituentCount": declared_expected},
        })
    if declared_expected is not None and len(active_members) != declared_expected:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"时点有效成分数（{len(active_members)}）与市场预期成分数（{declared_expected}）不一致",  # i18n: ignore
            "evidence": {"expectedConstituentCount": declared_expected, "activeConstituentCount": len(active_members)},
        })
    if recipe.expected_constituent_count is not None and len(active_members) != recipe.expected_constituent_count:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"时点有效成分数（{len(active_members)}）与配方预期成分数（{recipe.expected_constituent_count}）不一致",  # i18n: ignore
            "evidence": {"recipeExpectedConstituentCount": recipe.expected_constituent_count,
                         "activeConstituentCount": len(active_members)},
        })

    expected_constituent_count: int | None = (
        recipe.expected_constituent_count
        if recipe.expected_constituent_count is not None
        else declared_expected
    )
    if recipe.universe_kind == "index" and expected_constituent_count is None:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "指数配方缺少独立预期成分规模配置或可信时点规模证明，禁止将过滤后的返回总数 total 当作预期规模",  # i18n: ignore
            "evidence": {"indexSymbol": recipe.index_symbol, "declaredMemberTotal": declared_total,
                         "receivedMemberCount": len(bundle.members),
                         "activeConstituentCount": len(active_members)},
        })

    if not active_members:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"观测日 {day_iso} 缺少有效的指数成分股历史记录",  # i18n: ignore
            "evidence": {"indexSymbol": recipe.index_symbol, "membersMeta": members_meta},
        })

    unmapped_meta = int(members_meta.get("unmapped") or 0)
    mapped_ids: set[str] = set()
    duplicate_ids: set[str] = set()
    unmapped_row_count = 0
    for row in active_members:
        iid = row.get("instrumentId")
        if not iid:
            unmapped_row_count += 1
            records.append(InstrumentGateRecord(
                instrument_id=None, symbol=str(row.get("symbol") or row.get("code") or "UNKNOWN"),
                name=row.get("name"), coverage_class=CoverageClass.UNKNOWN_MISSING,
                exclusion_code="unmapped_constituent",
                reason="指数成分股缺少稳定的 Market instrumentId 映射",
                evidence={"code": row.get("code"), "start": row.get("start"), "end": row.get("end")},
            ))
            continue
        if iid in mapped_ids:
            duplicate_ids.add(iid)
        mapped_ids.add(iid)

    if duplicate_ids:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": "时点成分股存在重复 instrumentId",  # i18n: ignore
            "evidence": {"duplicates": sorted(duplicate_ids)},
        })
    if unmapped_meta > 0 and unmapped_row_count == 0:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": f"成分股查询存在 {unmapped_meta} 条未映射标的",  # i18n: ignore
            "evidence": {"unmapped": unmapped_meta},
        })

    # 3. Market download receipts verification
    blocking.extend(_check_market_downloads(bundle.market_downloads, mapped_ids, recipe.market, day_iso))

    # 4. Per-instrument bar, listing, suspension, adjustment factor, classification, and shares gate
    day_index = len(window_dates) - 1
    date_to_idx = {d: idx for idx, d in enumerate(window_dates)}
    latest_bar_dates: list[str] = []
    stale_instruments: list[str] = []
    bar_covered_count = 0
    validated_window_bars: dict[str, tuple[tuple[str, float, float], ...]] = {}
    validated_adjusted_closes: dict[str, tuple[float, ...]] = {}

    for row in active_members:
        iid = row.get("instrumentId")
        if not iid:
            continue
        inst = bundle.instruments.get(iid) or {}
        symbol = str(inst.get("displaySymbol") or inst.get("symbol") or row.get("symbol") or iid)
        name = inst.get("name") or row.get("name")
        try:
            listed_date = _ns_to_local_date(inst.get("listedFrom"), recipe.timezone)
            delisted_date = _ns_to_local_date(inst.get("delistedAt") or inst.get("retiredAt"), recipe.timezone)
        except DomainError as exc:
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.INVALID,
                exclusion_code="invalid_instrument_date",
                reason="标的基础信息中的上市或退市日期非法",
                evidence={"listedFrom": inst.get("listedFrom"),
                          "delistedAt": inst.get("delistedAt") or inst.get("retiredAt"),
                          "reason": exc.code},
            ))
            continue

        if minv_recipe:
            st_stats["constituentCount"] += 1
            st_info = _minv_st_session_status(bundle.st.get(iid), day_iso=day_iso, cutoff_ns=cutoff_ns)
            if st_info["documented"]:
                st_stats["documentedCount"] += 1
            else:
                st_stats["undocumentedCount"] += 1
            if st_info["sessionRows"]:
                st_stats["sessionRowCount"] += 1
            if st_info["knownSt"]:
                st_stats["knownStExcludedCount"] += 1
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.NOT_APPLICABLE,
                    exclusion_code="st_excluded",
                    reason=f"观测日 {day_iso} 已知为 ST（isST=True 且 knownAt <= 数据截止时间），剔除",  # i18n: ignore
                    evidence={"sessionDate": day_iso, "stRevision": st_info.get("revision")},
                ))
                continue

        bar_data = bundle.bars.get(iid)
        if not bar_data:
            susp = bundle.suspension_evidence.get(iid)
            if _is_trusted_suspension(susp, trusted_suspension_sources) \
                    and _suspension_covers_day(susp, day_iso, recipe.timezone):
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.CONFIRMED_SUSPENDED,
                    exclusion_code="confirmed_suspended",
                    reason="已有受信任停牌证据确认当日停牌",
                    evidence={"suspension": susp["evidence"]},
                ))
            else:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.UNKNOWN_MISSING,
                    exclusion_code="missing_bar_series",
                    reason="缺少该成分股本地日线行情且无受信任停牌证据",
                    evidence={"sessionDate": day_iso},
                ))
            continue

        # Validate EVERY existing bar in the participating historical window [window_start_iso, day_iso];
        # strictly ignore future bars > day_iso so future corruption never blocks historical dates.
        by_day, bar_invalid = _parse_and_validate_window_bars(
            bar_data, window_start_iso=window_start_iso, day_iso=day_iso,
        )
        if bar_invalid is not None:
            inv_code, inv_reason, inv_evidence = bar_invalid
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.INVALID,
                exclusion_code=inv_code,
                reason=inv_reason,
                evidence=inv_evidence,
            ))
            continue

        last_day = max(by_day) if by_day else None
        if last_day:
            latest_bar_dates.append(last_day)

        # Check whether any not_fetched/unavailable gap hits a missing trading session in [effective_start, D]
        eff_start_iso = max(window_start_iso, listed_date) if listed_date else window_start_iso
        eff_start_idx = date_to_idx.get(eff_start_iso)
        if eff_start_idx is None:
            # Find first trading day >= eff_start_iso
            eff_start_idx = next((i for i, d in enumerate(window_dates) if d >= eff_start_iso), len(window_dates))
        raw_gaps = bar_data.get("gaps") or []
        gap_bounds = [
            (_gap_bounds_ns(g), str(g.get("reason") or ""))
            for g in raw_gaps
            if str(g.get("reason") or "") in {"not_fetched", "unavailable", "timeout"}
        ]
        hit_gap: dict[str, Any] | None = None
        if gap_bounds:
            for check_day in window_dates[eff_start_idx:]:
                if check_day in by_day:
                    continue
                s_ns = _local_midnight_ns(check_day, recipe.timezone)
                for (g_start, g_end), g_reason in gap_bounds:
                    if g_start is not None and g_end is not None and g_start <= s_ns < g_end:
                        hit_gap = {"sessionDate": check_day, "reason": g_reason}
                        break
                if hit_gap is not None:
                    break

        if hit_gap is not None:
            if hit_gap["sessionDate"] == day_iso and last_day and last_day < day_iso:
                stale_instruments.append(symbol)
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.UNKNOWN_MISSING,
                exclusion_code=f"bar_gap_{hit_gap['reason']}",
                reason=f"行情窗口存在未采齐/不可用缺口（{hit_gap['sessionDate']}: {hit_gap['reason']}）",
                evidence={"gap": hit_gap, "lastBarDate": last_day},
            ))
            continue

        # Check bar presence on day D
        if day_iso not in by_day:
            susp = bundle.suspension_evidence.get(iid)
            if _is_trusted_suspension(susp, trusted_suspension_sources) \
                    and _suspension_covers_day(susp, day_iso, recipe.timezone):
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.CONFIRMED_SUSPENDED,
                    exclusion_code="confirmed_suspended",
                    reason="已有受信任停牌证据确认当日停牌",
                    evidence={"suspension": susp["evidence"], "lastBarDate": last_day},
                ))
                continue
            if delisted_date is not None and delisted_date < day_iso:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.NOT_APPLICABLE,
                    exclusion_code="delisted_before_session",
                    reason=f"标的已于 {delisted_date} 退市，不适用当日截面",
                    evidence={"delistedAt": delisted_date, "lastBarDate": last_day},
                ))
                continue
            if listed_date is not None and listed_date > day_iso:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.INVALID,
                    exclusion_code="listed_after_session",
                    reason=f"上市日期 {listed_date} 晚于观测日 {day_iso}，却出现在当日成分中",
                    evidence={"listedFrom": listed_date},
                ))
                continue
            if last_day and last_day < day_iso:
                stale_instruments.append(symbol)
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.UNKNOWN_MISSING,
                exclusion_code="missing_bar_on_session",
                reason=f"观测日 {day_iso} 缺日线行情且无受信任停牌证据（最近本地数据 {last_day or '无'}）",
                evidence={"sessionDate": day_iso, "lastBarDate": last_day,
                          "trustedSuspensionSources": sorted(trusted_suspension_sources)},
            ))
            continue

        bar_covered_count += 1
        close_d, vol_d = by_day[day_iso]
        if not (math.isfinite(close_d) and close_d > 0 and math.isfinite(vol_d) and vol_d >= 0):
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.INVALID,
                exclusion_code="invalid_bar_values",
                reason="观测日收盘价或成交量非法（非有限或非正）",
                evidence={"close": close_d if math.isfinite(close_d) else None,
                          "volume": vol_d if math.isfinite(vol_d) else None},
            ))
            continue

        if recipe.leave_out_halted and vol_d <= 0:
            susp = bundle.suspension_evidence.get(iid)
            if _is_trusted_suspension(susp, trusted_suspension_sources) \
                    and _suspension_covers_day(susp, day_iso, recipe.timezone):
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.CONFIRMED_SUSPENDED,
                    exclusion_code="confirmed_suspended",
                    reason="当日成交量为 0 且已有受信任停牌证据确认停牌",
                    evidence={"volume": vol_d, "suspension": susp["evidence"]},
                ))
            else:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.UNKNOWN_MISSING,
                    exclusion_code="zero_volume_unconfirmed",
                    reason="观测日成交量为 0 但无受信任停牌证据，无法确认是否为停牌",
                    evidence={"volume": vol_d},
                ))
            continue

        # New listing (< 60 trading days) & warm-up (< 251 trading days) explainable exclusions
        priced_in_window = [d for d in window_dates if d in by_day]
        first_bar_idx = date_to_idx[priced_in_window[0]]
        listed_within_window = listed_date is not None and listed_date > window_start_iso
        trading_days_since_listing = (len(window_dates) - eff_start_idx) if listed_within_window else len(window_dates)
        if recipe.leave_out_new_listings and listed_within_window and len(priced_in_window) < recipe.new_listing_days:
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.INSUFFICIENT_HISTORY,
                exclusion_code="new_listing_under_60d",
                reason=f"上市未满 {recipe.new_listing_days} 个交易日（上市日 {listed_date}，有效交易日 {len(priced_in_window)} 日）",
                evidence={"listedFrom": listed_date, "pricedDays": len(priced_in_window),
                          "requiredNewListingDays": recipe.new_listing_days},
            ))
            continue

        if minv_recipe:
            # Daily rolling minimum-variance eligibility: >=127 valid closes (>=126 finite daily returns) in the
            # trailing lookback_window (252) trading sessions, JSON session close already validated above.
            trailing_dates = window_dates[-recipe.lookback_window:] if len(window_dates) > recipe.lookback_window \
                else window_dates
            valid_closes_in_window = sum(
                1 for d in trailing_dates
                if d in by_day and math.isfinite(by_day[d][0]) and by_day[d][0] > 0
            )
            if valid_closes_in_window < recipe.warmup_bars:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.INSUFFICIENT_HISTORY,
                    exclusion_code="insufficient_minv_history",
                    reason=(f"近 {recipe.lookback_window} 个交易日窗口内有效收盘价 {valid_closes_in_window} 根，"
                            f"少于所需的 {recipe.warmup_bars} 根（>=126 个有限日收益率）"),  # i18n: ignore
                    evidence={"validClosesInWindow": valid_closes_in_window, "requiredCloses": recipe.warmup_bars,
                              "lookbackWindow": recipe.lookback_window},
                ))
                continue
        elif day_index - first_bar_idx < recipe.warmup_bars:
            if listed_within_window or trading_days_since_listing < required_bars:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.INSUFFICIENT_HISTORY,
                    exclusion_code="insufficient_window_under_251d",
                    reason=f"上市历史不足 {required_bars} 个交易日回看窗口（上市日 {listed_date}，可用 {day_index - first_bar_idx + 1} 日）",
                    evidence={"listedFrom": listed_date, "availableWindowBars": day_index - first_bar_idx + 1,
                              "requiredBars": required_bars},
                ))
            else:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.UNKNOWN_MISSING,
                    exclusion_code="missing_historical_lookback",
                    reason=f"标的上市早于窗口起点但缺少足够历史日线（仅 {day_index - first_bar_idx + 1}/{required_bars} 日）",
                    evidence={"listedFrom": listed_date, "availableWindowBars": day_index - first_bar_idx + 1,
                              "requiredBars": required_bars},
                ))
            continue

        # Adjustment factor evidence & point-in-time adjusted price validation (when recipe requires adjustment)
        f_dates_win = sorted(by_day)
        f_raw_win = np.asarray([by_day[d][0] for d in f_dates_win], dtype=np.float64)
        adj_win: np.ndarray | None = None
        if recipe.adjustment != "raw" and inst.get("adjustmentEligible", True):
            adj_win, fac_issue = _validate_factor_evidence_and_adjustment(
                bundle.factors.get(iid),
                f_dates=f_dates_win,
                f_raw_closes=f_raw_win,
                first_bar_date=f_dates_win[0],
                day_iso=day_iso,
                cutoff_ns=cutoff_ns,
                recipe=recipe,
            )
            if fac_issue is not None:
                f_cls, f_code, f_reason, f_evidence = fac_issue
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=f_cls,
                    exclusion_code=f_code,
                    reason=f_reason,
                    evidence=f_evidence,
                ))
                continue

        # Point-in-time industry & shares check when required by neutralize
        if recipe.neutralize in {"industry", "industry+size"}:
            cls_doc = bundle.classifications.get(iid) or {}
            if cls_doc.get("problem"):
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.UNKNOWN_MISSING,
                    exclusion_code="classification_error",
                    reason="行业分类读取异常",
                    evidence={"problem": cls_doc["problem"]},
                ))
                continue
            try:
                ind = resolve_industry_pit(cls_doc.get("rows") or [], session_date_iso=day_iso,
                                           cutoff_ns=cutoff_ns, timezone=recipe.timezone)
            except DomainError as exc:
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.INVALID,
                    exclusion_code="invalid_classification_row",
                    reason=f"行业分类记录日期或时间戳非法: {exc.message}",  # i18n: ignore
                    evidence=dict(exc.details or {}),
                ))
                continue
            if ind is None:
                if inst.get("assetClass") and inst.get("assetClass") != "equity":
                    records.append(InstrumentGateRecord(
                        instrument_id=iid, symbol=symbol, name=name,
                        coverage_class=CoverageClass.NOT_APPLICABLE,
                        exclusion_code="non_equity_no_industry",
                        reason=f"非股票资产类别 {inst.get('assetClass')} 无行业分类",
                        evidence={"assetClass": inst.get("assetClass")},
                    ))
                elif strict_fact_coverage:
                    records.append(InstrumentGateRecord(
                        instrument_id=iid, symbol=symbol, name=name,
                        coverage_class=CoverageClass.UNKNOWN_MISSING,
                        exclusion_code="missing_industry_classification",
                        reason=f"观测日 {day_iso} 缺少时点行业分类（中性化必需输入）",
                        evidence={"sessionDate": day_iso},
                    ))
                else:
                    records.append(InstrumentGateRecord(
                        instrument_id=iid, symbol=symbol, name=name,
                        coverage_class=CoverageClass.NOT_APPLICABLE,
                        exclusion_code="no_industry_or_size",
                        reason="缺少行业分类，按原预处理规则排除",
                        evidence={"sessionDate": day_iso},
                    ))
                continue

        needs_turnover_shares = recipe.factor_kind in {"mean_turnover", "lowvol_lowturn_composite"}
        needs_outstanding_shares = (
            recipe.neutralize == "industry+size"
            or (needs_turnover_shares and recipe.shares_kind == "outstanding")
        )
        needs_float_shares = needs_turnover_shares and recipe.shares_kind == "float"

        if needs_outstanding_shares or needs_float_shares:
            sh_doc = bundle.shares.get(iid) or {}
            if sh_doc.get("problem"):
                records.append(InstrumentGateRecord(
                    instrument_id=iid, symbol=symbol, name=name,
                    coverage_class=CoverageClass.UNKNOWN_MISSING,
                    exclusion_code="shares_error",
                    reason="股本数据读取异常",
                    evidence={"problem": sh_doc["problem"]},
                ))
                continue
            sh_rows = sh_doc.get("rows") or []
            if needs_outstanding_shares:
                try:
                    sh = resolve_shares_pit(sh_rows, cutoff_ns=cutoff_ns, kind="outstanding")
                except DomainError as exc:
                    records.append(InstrumentGateRecord(
                        instrument_id=iid, symbol=symbol, name=name,
                        coverage_class=CoverageClass.INVALID,
                        exclusion_code="invalid_shares_row",
                        reason=f"股本记录时间戳非法: {exc.message}",  # i18n: ignore
                        evidence=dict(exc.details or {}),
                    ))
                    continue
                if sh is None:
                    if strict_fact_coverage:
                        records.append(InstrumentGateRecord(
                            instrument_id=iid, symbol=symbol, name=name,
                            coverage_class=CoverageClass.UNKNOWN_MISSING,
                            exclusion_code="missing_outstanding_shares",
                            reason=f"观测日 {day_iso} 缺少已披露总股本数据（市值中性化必需输入）",
                            evidence={"sessionDate": day_iso},
                        ))
                    else:
                        records.append(InstrumentGateRecord(
                            instrument_id=iid, symbol=symbol, name=name,
                            coverage_class=CoverageClass.NOT_APPLICABLE,
                            exclusion_code="no_industry_or_size",
                            reason="缺少总股本，按原预处理规则排除",
                            evidence={"sessionDate": day_iso},
                        ))
                    continue
            if needs_float_shares:
                try:
                    sh_flt = resolve_shares_pit(sh_rows, cutoff_ns=cutoff_ns, kind="float")
                except DomainError as exc:
                    records.append(InstrumentGateRecord(
                        instrument_id=iid, symbol=symbol, name=name,
                        coverage_class=CoverageClass.INVALID,
                        exclusion_code="invalid_shares_row",
                        reason=f"流通股本记录时间戳非法: {exc.message}",  # i18n: ignore
                        evidence=dict(exc.details or {}),
                    ))
                    continue
                if sh_flt is None:
                    if strict_fact_coverage:
                        records.append(InstrumentGateRecord(
                            instrument_id=iid, symbol=symbol, name=name,
                            coverage_class=CoverageClass.UNKNOWN_MISSING,
                            exclusion_code="missing_float_shares",
                            reason=f"观测日 {day_iso} 缺少已披露流通股本数据（流通换手率必需输入）",
                            evidence={"sessionDate": day_iso, "sharesKind": "float"},
                        ))
                    else:
                        records.append(InstrumentGateRecord(
                            instrument_id=iid, symbol=symbol, name=name,
                            coverage_class=CoverageClass.NOT_APPLICABLE,
                            exclusion_code="no_float_shares",
                            reason="缺少流通股本，按预处理规则排除",
                            evidence={"sessionDate": day_iso, "sharesKind": "float"},
                        ))
                    continue

        validated_window_bars[iid] = tuple((d, by_day[d][0], by_day[d][1]) for d in f_dates_win)
        if adj_win is not None:
            validated_adjusted_closes[iid] = tuple(float(v) for v in adj_win)
        records.append(InstrumentGateRecord(
            instrument_id=iid, symbol=symbol, name=name,
            coverage_class=CoverageClass.VALID,
            exclusion_code=None, reason=None,
            evidence={"lastBarDate": last_day, "pricedDaysInWindow": len(priced_in_window)},
        ))

    counts = Counter(r.coverage_class.value for r in records)
    summary = {cls.value: int(counts.get(cls.value, 0)) for cls in CoverageClass}
    unknown_count = summary[CoverageClass.UNKNOWN_MISSING.value]
    invalid_count = summary[CoverageClass.INVALID.value]
    structural_blocking = list(blocking)  # calendar, members identity, counts, etc.

    # Aggregate isolated per-stock gaps by stock identity (one stock missing several fields counts once).
    missing_by_stock: dict[str, dict[str, Any]] = {}
    for r in records:
        if r.coverage_class not in {CoverageClass.UNKNOWN_MISSING, CoverageClass.INVALID}:
            continue
        key = r.instrument_id or r.symbol
        item = missing_by_stock.get(key)
        field_name = _missing_field_for_code(r.exclusion_code)
        if item is None:
            item = {
                "instrumentId": r.instrument_id,
                "symbol": r.symbol,
                "name": r.name,
                "fields": [],
                "reasons": [],
                "coverageClass": r.coverage_class.value,
            }
            missing_by_stock[key] = item
            # A single stock can be short on several independent inputs; report all of them once for this stock.
            iid = r.instrument_id
            if iid:
                bar_doc = bundle.bars.get(iid)
                if not bar_doc:
                    item["fields"].append("bars")
                if recipe.adjustment != "raw":
                    fac_doc = bundle.factors.get(iid)
                    if not fac_doc or fac_doc.get("problem") or (
                            "rows" in fac_doc and not fac_doc.get("rows") and not fac_doc.get("revision")):
                        item["fields"].append("actions")
                if recipe.neutralize in {"industry", "industry+size"}:
                    cls_doc = bundle.classifications.get(iid)
                    if not cls_doc or cls_doc.get("problem") or not (cls_doc.get("rows") or []):
                        item["fields"].append("classification")
                if recipe.neutralize == "industry+size" or recipe.factor_kind in {"mean_turnover", "lowvol_lowturn_composite"}:
                    sh_doc = bundle.shares.get(iid)
                    if not sh_doc or sh_doc.get("problem") or not (sh_doc.get("rows") or []):
                        item["fields"].append("shares")
        if field_name not in item["fields"]:
            item["fields"].append(field_name)
        reason = {"code": r.exclusion_code, "field": field_name, "message": r.reason}
        if reason not in item["reasons"]:
            item["reasons"].append(reason)
    missing_stocks = sorted(missing_by_stock.values(), key=lambda x: (str(x.get("symbol") or ""), str(x.get("instrumentId") or "")))
    for item in missing_stocks:
        item["fields"] = sorted(set(item["fields"]))

    # M = actual confirmed constituent total (deduplicated by stock), missing cap = min(5, floor(M*1%)).
    confirmed_keys = {
        (row.get("instrumentId") or row.get("symbol") or row.get("code") or f"row-{idx}")
        for idx, row in enumerate(active_members)
    }
    missing_limit = min(5, (len(confirmed_keys) * 1) // 100)
    missing_count = len(missing_stocks)
    structural_ok = not structural_blocking
    tentative = bool(
        allow_tentative and structural_ok and 0 < missing_count <= missing_limit
    )

    if stale_instruments and not tentative:
        blocking.append({
            "code": ReasonCode.SIGNAL_STALE.value,
            "message": f"有 {len(stale_instruments)} 只成分股最新本地行情早于观测日 {day_iso}",  # i18n: ignore
            "evidence": {"staleCount": len(stale_instruments), "sample": sorted(stale_instruments)[:20]},
        })
    if (unknown_count > 0 or invalid_count > 0) and not tentative:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": (f"股票池存在未解释数据缺口或非法数据（unknown_missing={unknown_count}, "  # i18n: ignore
                        f"invalid={invalid_count}，按股票去重缺失 {missing_count} 只，允许上限 {missing_limit} 只），按 G08 规则阻断发布"),  # i18n: ignore
            "evidence": {"unknownMissing": unknown_count, "invalid": invalid_count,
                         "missingStockCount": missing_count, "missingLimit": missing_limit,
                         "missingStocks": missing_stocks[:50],
                         "sample": [{"instrumentId": r.instrument_id, "symbol": r.symbol,
                                     "class": r.coverage_class.value, "code": r.exclusion_code,
                                     "reason": r.reason}
                                    for r in records
                                    if r.coverage_class in {CoverageClass.UNKNOWN_MISSING, CoverageClass.INVALID}][:20]},
        })

    ready = not blocking
    blocking_codes = tuple(dict.fromkeys(item["code"] for item in blocking))
    data_through = bundle.data_through or (max(latest_bar_dates) if latest_bar_dates else None)
    explainable_count = (
        summary[CoverageClass.CONFIRMED_SUSPENDED.value]
        + summary[CoverageClass.INSUFFICIENT_HISTORY.value]
        + summary[CoverageClass.NOT_APPLICABLE.value]
    )
    status = "tentative" if tentative else ("passed" if ready else "blocked")
    evidence_status = "tentative" if tentative else ("verified" if ready else "blocked")
    complete_count = max(0, len(confirmed_keys) - missing_count)
    data_quality = {
        "status": status,
        "tentative": tentative,
        "expectedConstituentCount": expected_constituent_count,
        "declaredMemberTotal": declared_total,
        "receivedMemberCount": len(bundle.members),
        "activeConstituentCount": len(active_members),
        "mappedConstituentCount": len(mapped_ids),
        "unmappedConstituentCount": max(unmapped_meta, unmapped_row_count),
        "futureKnownAtMemberCount": len(future_known_at_members),
        "barCoveredCount": bar_covered_count,
        "universeCount": len(active_members),
        "validInputCount": summary[CoverageClass.VALID.value],
        "completeCount": complete_count,
        "missingStockCount": missing_count,
        "missingLimit": missing_limit,
        "missingStocks": missing_stocks,
        "explainableExcludedCount": explainable_count,
        "unknownMissingCount": unknown_count,
        "invalidCount": invalid_count,
        "coverageByClass": summary,
        "calendarId": bundle.calendar_id,
        "calendarEvidence": bundle.calendar_evidence,
        "windowStart": window_dates[0] if window_dates else None,
        "windowEnd": window_dates[-1] if window_dates else None,
        "windowTradingDays": len(window_dates),
        "blockingCodes": list(blocking_codes),
    }
    if minv_recipe:
        data_quality["stCoverage"] = dict(st_stats)
    return ReadinessVerdict(
        ready=ready,
        session_date=bundle.session_date,
        data_cutoff_at=bundle.data_cutoff_at,
        data_through=data_through,
        universe_count=len(active_members),
        eligible_count=summary[CoverageClass.VALID.value],
        excluded_explainable_count=explainable_count,
        unknown_missing_count=unknown_count,
        invalid_count=invalid_count,
        blocking_reasons=tuple(blocking),
        blocking_codes=blocking_codes,
        records=tuple(records),
        coverage_summary=summary,
        evidence_status=evidence_status,
        data_quality=data_quality,
        window_dates=window_dates,
        validated_window_bars=validated_window_bars,
        validated_adjusted_closes=validated_adjusted_closes,
        tentative=tentative,
        missing_stocks=tuple(missing_stocks),
        missing_limit=missing_limit,
        complete_count=complete_count,
    )


# ── Factor Calculation & Cross-Sectional Preprocessing (G06) ───────────────────────────────────────────────────────

def _mad_clip_1d(x: np.ndarray, *, mad_scale: float, k: float) -> np.ndarray:
    valid = np.isfinite(x)
    if not valid.any():
        return np.full_like(x, np.nan, dtype=np.float64)
    med = float(np.median(x[valid]))
    mad = float(np.median(np.abs(x[valid] - med))) * mad_scale
    low, high = med - k * mad, med + k * mad
    return np.where(valid, np.clip(x, low, high), np.nan)


def _pct_clip_1d(x: np.ndarray) -> np.ndarray:
    valid = np.isfinite(x)
    if not valid.any():
        return np.full_like(x, np.nan, dtype=np.float64)
    low, high = float(np.percentile(x[valid], 1)), float(np.percentile(x[valid], 99))
    return np.where(valid, np.clip(x, low, high), np.nan)


def _zscore_1d(x: np.ndarray, *, ddof: int) -> np.ndarray:
    valid = np.isfinite(x)
    if int(valid.sum()) <= ddof:
        return np.full_like(x, np.nan, dtype=np.float64)
    mean = float(np.mean(x[valid]))
    std = float(np.std(x[valid], ddof=ddof))
    if not math.isfinite(std) or std == 0.0:
        return np.full_like(x, np.nan, dtype=np.float64)
    return np.where(valid, (x - mean) / std, np.nan)


def _neutralize_1d(y: np.ndarray, industries: list[str | None] | None,
                   log_size: np.ndarray | None) -> np.ndarray:
    """Exact Frisch-Waugh cross-sectional residual on industry dummies + log(size) (matches Quant ``formula.neutralize``)."""
    ok = np.isfinite(y)
    if log_size is not None:
        ok = ok & np.isfinite(log_size)
    codes: np.ndarray | None = None
    if industries is not None:
        code_map: dict[str, int] = {}
        raw_codes = np.full(len(y), -1, dtype=np.int64)
        for idx, label in enumerate(industries):
            if label is not None:
                if label not in code_map:
                    code_map[label] = len(code_map)
                raw_codes[idx] = code_map[label]
        codes = raw_codes
        ok = ok & (codes >= 0)

    if not ok.any():
        return np.full_like(y, np.nan, dtype=np.float64)

    def demean(arr: np.ndarray) -> np.ndarray:
        out = np.zeros(len(arr), dtype=np.float64)
        if codes is not None:
            width = int(codes[ok].max()) + 1
            active_codes = np.where(ok, codes, 0)
            counts = np.bincount(active_codes, weights=ok.astype(np.float64), minlength=width)
            sums = np.bincount(active_codes, weights=np.where(ok, arr, 0.0), minlength=width)
            means = sums / np.maximum(counts, 1.0)
            out[ok] = arr[ok] - means[codes[ok]]
        else:
            mean = float(np.mean(arr[ok]))
            out[ok] = arr[ok] - mean
        return out

    res = demean(y)
    if log_size is not None:
        xd = demean(log_size)
        denom = float(np.sum(xd[ok] * xd[ok]))
        beta = float(np.sum(xd[ok] * res[ok]) / denom) if denom > 0.0 else 0.0
        if not math.isfinite(beta):
            beta = 0.0
        res[ok] = res[ok] - beta * xd[ok]
    res[~ok] = np.nan
    return res


def _compute_rolling_return_std(aligned_close: pd.Series, window: int) -> float:
    returns = aligned_close / aligned_close.shift(1) - 1.0
    rolled = returns.rolling(window, min_periods=1).std(ddof=1)
    value = float(rolled.iloc[-1])
    return value if math.isfinite(value) else float("nan")


def _compute_mean_turnover(
    aligned_volume: pd.Series,
    aligned_shares: pd.Series,
    *,
    window: int,
    min_periods: int,
    use_log: bool,
) -> float:
    valid_vol = aligned_volume.where(aligned_volume > 0)
    valid_sh = aligned_shares.where(aligned_shares > 0)
    daily_turn = valid_vol / valid_sh
    mean_turn = float(daily_turn.rolling(window, min_periods=min_periods).mean().iloc[-1])
    if not (math.isfinite(mean_turn) and mean_turn > 0):
        return float("nan")
    return math.log(mean_turn) if use_log else mean_turn


def _compute_raw_factor(
    aligned_close: pd.Series,
    recipe: DailyWatchRecipe,
    *,
    aligned_volume: pd.Series | None = None,
    aligned_shares: pd.Series | None = None,
) -> float:
    """Compute one instrument's raw factor value on the final day of ``aligned_close``."""
    if recipe.factor_kind == "rolling_return_std":
        return _compute_rolling_return_std(aligned_close, recipe.lookback_window)
    if recipe.factor_kind == "return_reversal":
        ref = aligned_close.shift(recipe.lookback_window)
        ratio = -(aligned_close / ref - 1.0)
        value = float(ratio.iloc[-1])
        return value if math.isfinite(value) else float("nan")
    if recipe.factor_kind == "momentum_skip":
        num = aligned_close.shift(recipe.factor_skip_bars)
        den = aligned_close.shift(recipe.lookback_window)
        v_num = float(num.iloc[-1])
        v_den = float(den.iloc[-1])
        if not (math.isfinite(v_num) and v_num > 0 and math.isfinite(v_den) and v_den > 0):
            return float("nan")
        value = v_num / v_den - 1.0
        return value if math.isfinite(value) else float("nan")
    if recipe.factor_kind == "mean_turnover":
        if aligned_volume is None or aligned_shares is None:
            return float("nan")
        tw = recipe.turnover_window if recipe.turnover_window is not None else recipe.lookback_window
        min_p = recipe.turnover_min_periods if recipe.turnover_min_periods is not None else max(1, tw // 2)
        return _compute_mean_turnover(
            aligned_volume, aligned_shares, window=tw, min_periods=min_p, use_log=recipe.turnover_log,
        )
    if recipe.factor_kind == "high_proximity":
        # Close(t) / Max(Close, lookback) - 1: distance below the 52-week high (0 = at the high). Same window /
        # min_periods conventions as the 2026-12-20 style study (scripts/style_study_panel.py::high_proximity). The
        # floor is capped at the window: custom strategies may set lookbackWindow down to 5, and pandas rejects
        # min_periods > window with ValueError.
        window = recipe.lookback_window
        min_periods = min(window, max(20, window // 2))
        roll_max = aligned_close.rolling(window, min_periods=min_periods).max()
        v_close = float(aligned_close.iloc[-1])
        v_max = float(roll_max.iloc[-1])
        if not (math.isfinite(v_close) and v_close > 0 and math.isfinite(v_max) and v_max > 0):
            return float("nan")
        value = v_close / v_max - 1.0
        return value if math.isfinite(value) else float("nan")
    if recipe.factor_kind == "return_skew":
        # Skew(daily return, lookback) over the trailing ``window`` returns: pandas ``Series.skew()`` (adjusted
        # Fisher-Pearson G1, the same definition as the study's robust two-pass panel) on the finite returns of the
        # last window. The running-sum ``rolling().skew()`` was dropped on purpose: over long series it can return
        # NaN for a complete window after a large outlier return (floating-point cancellation), which silently
        # shrank the universe in the first study run. At least 3 finite returns are required for a skewness.
        window = recipe.lookback_window
        min_periods = max(3, min(window, max(20, window // 2)))
        returns = aligned_close / aligned_close.shift(1) - 1.0
        tail = returns.iloc[-window:].to_numpy(dtype=np.float64)
        finite = tail[np.isfinite(tail)]
        if finite.size < min_periods:
            return float("nan")
        value = float(pd.Series(finite, dtype=np.float64).skew())
        return value if math.isfinite(value) else float("nan")
    raise DomainError(code="invalid_recipe", message="unsupported factor kind",
                      details={"factorKind": recipe.factor_kind})


def _apply_clip_and_scale(x: np.ndarray, recipe: DailyWatchRecipe) -> tuple[np.ndarray, np.ndarray]:
    clipped = x.copy()
    if recipe.extremes == "mad3":
        clipped = _mad_clip_1d(clipped, mad_scale=recipe.mad_scale, k=recipe.mad_k)
    elif recipe.extremes == "pct1":
        clipped = _pct_clip_1d(clipped)
    scaled = clipped.copy()
    if recipe.scale == "zscore":
        scaled = _zscore_1d(scaled, ddof=recipe.zscore_ddof)
    return clipped, scaled


_MINV_MIN_OBS = 126
_MINV_MIN_POOL = 20
_MINV_TARGET_WEIGHT = 0.95
_MINV_CASH_WEIGHT = 0.05
_MINV_CAP = 0.05
_MINV_WEIGHT_EPS = 1e-12


def _minv_fail(code: str, message: str, **details: Any) -> DomainError:
    return DomainError(code=code, message=message, details=details)


def _compute_minv_daily_watch(
    bundle: WatchInputBundle,
    recipe: DailyWatchRecipe,
    verdict: ReadinessVerdict,
) -> WatchComputation:
    """Daily rolling long-only minimum-variance target weights (QAC-1352-R5 v1.2.0 math, no fallback).

    Only point-in-time adjusted closes anchored at ``session_date`` are used, so perturbing any data after the
    session cannot change the weights, ranking or exclusions (G07). Failure to qualify >=20 names, >=126 common
    return rows, or a solver/weight validation failure always blocks instead of falling back to equal weight.
    """
    day_iso = bundle.session_date.isoformat()
    cutoff_ns = _parse_iso_ns_strict(bundle.data_cutoff_at, field_name="dataCutoffAt")
    window_dates = list(verdict.window_dates)
    exclusions: list[dict[str, Any]] = []
    for rec in verdict.records:
        if rec.coverage_class is not CoverageClass.VALID:
            exclusions.append({
                "instrumentId": rec.instrument_id,
                "symbol": rec.symbol,
                "name": rec.name,
                "coverageClass": rec.coverage_class.value,
                "exclusionCode": rec.exclusion_code,
                "reason": rec.reason,
                "evidence": rec.evidence,
            })

    candidates: list[dict[str, Any]] = []
    close_dates = window_dates[-(recipe.lookback_window + 1):] \
        if len(window_dates) > recipe.lookback_window + 1 else list(window_dates)
    for rec in verdict.records:
        if rec.coverage_class is not CoverageClass.VALID:
            continue
        iid = rec.instrument_id
        assert iid is not None
        cached_bars = verdict.validated_window_bars.get(iid)
        if cached_bars is not None:
            f_dates = [d for d, _c, _v in cached_bars]
            f_raw_closes = np.asarray([c for _d, c, _v in cached_bars], dtype=np.float64)
        else:
            by_day, bar_invalid = _parse_and_validate_window_bars(
                bundle.bars[iid], window_start_iso=window_dates[0] if window_dates else day_iso,
                day_iso=day_iso,
            )
            if bar_invalid is not None:
                inv_code, inv_reason, inv_evidence = bar_invalid
                raise DomainError(code=inv_code, message=inv_reason,
                                  details={"instrumentId": iid, **inv_evidence})
            f_dates = sorted(by_day)
            f_raw_closes = np.asarray([by_day[d][0] for d in f_dates], dtype=np.float64)
        if iid in verdict.validated_adjusted_closes:
            adj_closes = np.asarray(verdict.validated_adjusted_closes[iid], dtype=np.float64)
        else:
            factor_rows = (bundle.factors.get(iid) or {}).get("rows") or []
            adj_closes = adjust_close_pit(
                f_dates, f_raw_closes, factor_rows,
                session_date_iso=day_iso, cutoff_ns=cutoff_ns, adjustment=recipe.adjustment,
            )
        adjusted_by_day = {d: float(v) for d, v in zip(f_dates, adj_closes, strict=True)}
        raw_by_day = {d: float(v) for d, v in zip(f_dates, f_raw_closes, strict=True)}
        closes = np.asarray([adjusted_by_day.get(d, np.nan) for d in close_dates], dtype=np.float64)
        returns = np.full(max(0, len(closes) - 1), np.nan, dtype=np.float64)
        if len(closes) > 1:
            prev = closes[:-1]
            curr = closes[1:]
            ok = np.isfinite(prev) & np.isfinite(curr) & (prev > 0) & (curr > 0)
            returns[ok] = curr[ok] / prev[ok] - 1.0
        if len(returns) > recipe.lookback_window:
            returns = returns[-recipe.lookback_window:]
        if day_iso not in adjusted_by_day or float(adjusted_by_day[day_iso]) <= 0:
            exclusions.append({
                "instrumentId": iid, "symbol": rec.symbol, "name": rec.name,
                "coverageClass": CoverageClass.INVALID.value,
                "exclusionCode": "invalid_adjusted_close",
                "reason": "观测日复权收盘价非法，无法参与最小方差估计",
                "evidence": {"sessionDate": day_iso},
            })
            continue
        candidates.append({
            "instrumentId": iid,
            "symbol": rec.symbol,
            "name": rec.name,
            "rawClose": raw_by_day.get(day_iso),
            "adjustedClose": float(adjusted_by_day[day_iso]),
            "returns": returns,
        })

    if len(candidates) < _MINV_MIN_POOL:
        raise _minv_fail(
            "minv_insufficient_pool",
            f"中证800最小方差合格股数不足 {_MINV_MIN_POOL} 只（仅 {len(candidates)} 只），阻断发布",  # i18n: ignore
            qualifiedPoolCount=len(candidates), requiredPool=_MINV_MIN_POOL,
        )
    max_rows = max((len(c["returns"]) for c in candidates), default=0)
    if max_rows < _MINV_MIN_OBS:
        raise _minv_fail(
            "minv_insufficient_common_rows",
            f"中证800最小方差共同有效交易日不足 {_MINV_MIN_OBS} 日（仅 {max_rows} 日），阻断发布",  # i18n: ignore
            commonReturnDays=max_rows, requiredCommonDays=_MINV_MIN_OBS,
        )
    ret_matrix = np.column_stack([
        np.pad(c["returns"], (max_rows - len(c["returns"]), 0), constant_values=np.nan)
        for c in candidates
    ]).astype(np.float64, copy=False)
    finite_counts = np.isfinite(ret_matrix).sum(axis=0)
    for idx in np.flatnonzero(finite_counts < _MINV_MIN_OBS):
        cand = candidates[int(idx)]
        exclusions.append({
            "instrumentId": cand["instrumentId"], "symbol": cand["symbol"], "name": cand["name"],
            "coverageClass": CoverageClass.INSUFFICIENT_HISTORY.value,
            "exclusionCode": "insufficient_minv_history",
            "reason": f"近 {recipe.lookback_window} 交易日有效日收益率不足 {_MINV_MIN_OBS} 个（仅 {int(finite_counts[idx])} 个），未进入优化池",  # i18n: ignore
            "evidence": {"finiteReturnDays": int(finite_counts[idx]), "requiredReturnDays": _MINV_MIN_OBS},
        })
    cols = np.flatnonzero(finite_counts >= _MINV_MIN_OBS)
    if len(cols) < _MINV_MIN_POOL:
        raise _minv_fail(
            "minv_insufficient_pool",
            f"中证800最小方差有效收益率样本合格股数不足 {_MINV_MIN_POOL} 只（仅 {len(cols)} 只），阻断发布",  # i18n: ignore
            qualifiedPoolCount=int(len(cols)), requiredPool=_MINV_MIN_POOL,
        )
    while True:
        block = ret_matrix[:, cols]
        ok_rows = np.isfinite(block).all(axis=1)
        common_days = int(ok_rows.sum())
        if common_days >= _MINV_MIN_OBS or len(cols) <= 2:
            break
        drop_pos = int(np.argmin(np.isfinite(block).sum(axis=0)))
        dropped_idx = int(cols[drop_pos])
        cand = candidates[dropped_idx]
        exclusions.append({
            "instrumentId": cand["instrumentId"], "symbol": cand["symbol"], "name": cand["name"],
            "coverageClass": CoverageClass.INSUFFICIENT_HISTORY.value,
            "exclusionCode": "insufficient_minv_common_window",
            "reason": (f"因共同有效收益率交易日不足 {_MINV_MIN_OBS} 日，在共同窗口清洗阶段被预剔除，"
                       f"未进入最小方差优化池（剔除时共同有效交易日 {common_days} 日）"),  # i18n: ignore
            "evidence": {"finiteReturnDays": int(finite_counts[dropped_idx]),
                         "commonReturnDaysBeforeDrop": int(common_days),
                         "requiredCommonDays": _MINV_MIN_OBS},
        })
        cols = np.delete(cols, drop_pos)
    block = ret_matrix[:, cols]
    ok_rows = np.isfinite(block).all(axis=1)
    common_days = int(ok_rows.sum())
    if common_days < _MINV_MIN_OBS:
        raise _minv_fail(
            "minv_insufficient_common_rows",
            f"中证800最小方差共同有效交易日不足 {_MINV_MIN_OBS} 日（仅 {common_days} 日），阻断发布",  # i18n: ignore
            qualifiedPoolCount=int(len(cols)), commonReturnDays=common_days,
            requiredCommonDays=_MINV_MIN_OBS,
        )
    if len(cols) < _MINV_MIN_POOL:
        raise _minv_fail(
            "minv_insufficient_pool",
            f"中证800最小方差共同交易日清洗后合格股数不足 {_MINV_MIN_POOL} 只（仅 {len(cols)} 只），阻断发布",  # i18n: ignore
            qualifiedPoolCount=int(len(cols)), commonReturnDays=common_days,
            requiredPool=_MINV_MIN_POOL,
        )
    returns_common = block[ok_rows]
    try:
        from sklearn.covariance import LedoitWolf
        import cvxpy as cp
        sigma = LedoitWolf().fit(returns_common).covariance_
        weight_var = cp.Variable(len(cols))
        problem = cp.Problem(
            cp.Minimize(cp.quad_form(weight_var, cp.psd_wrap(sigma))),
            [cp.sum(weight_var) == _MINV_TARGET_WEIGHT, weight_var >= 0, weight_var <= _MINV_CAP],
        )
        problem.solve(solver=cp.OSQP, eps_abs=1e-9, eps_rel=1e-9, max_iter=200000)
        solver_status = str(problem.status or "")
        if weight_var.value is None or solver_status not in {"optimal", "optimal_inaccurate"}:
            raise RuntimeError(f"solver status {problem.status}")
        weights = np.asarray(weight_var.value, dtype=np.float64)
    except Exception as exc:  # noqa: BLE001
        raise _minv_fail(
            "minv_solver_failed",
            f"中证800最小方差 QP 求解失败：{type(exc).__name__}: {exc}",  # i18n: ignore
            qualifiedPoolCount=int(len(cols)), commonReturnDays=common_days,
            solverStatus="failed", error=type(exc).__name__,
        ) from exc
    raw_sum = float(np.sum(weights))
    if not np.all(np.isfinite(weights)):
        raise _minv_fail("minv_weight_validation_failed", "最小方差权重包含非有限值，阻断发布",
                         solverStatus=solver_status, rawSum=raw_sum)
    if float(np.min(weights)) < -1e-9:
        raise _minv_fail("minv_weight_validation_failed", "最小方差权重最小值低于 -1e-9，阻断发布",
                         solverStatus=solver_status, minWeight=float(np.min(weights)))
    if float(np.max(weights)) > _MINV_CAP + 1e-9:
        raise _minv_fail("minv_weight_validation_failed", "最小方差单股权重超过 5% 上限容差，阻断发布",
                         solverStatus=solver_status, maxWeight=float(np.max(weights)))
    if abs(raw_sum - _MINV_TARGET_WEIGHT) > 1e-6:
        raise _minv_fail("minv_weight_validation_failed", "最小方差权重合计偏离 95% 目标容差，阻断发布",
                         solverStatus=solver_status, rawSum=raw_sum)
    weights = np.clip(weights, 0.0, _MINV_CAP)
    clipped_sum = float(np.sum(weights))
    if not (math.isfinite(clipped_sum) and clipped_sum > 0):
        raise _minv_fail("minv_weight_validation_failed", "最小方差权重裁剪后合计非法，阻断发布",
                         solverStatus=solver_status, clippedSum=clipped_sum)
    weights = weights / clipped_sum * _MINV_TARGET_WEIGHT
    final_sum = float(np.sum(weights))
    if not np.all(np.isfinite(weights)) or abs(final_sum - _MINV_TARGET_WEIGHT) > 1e-6 \
            or float(np.min(weights)) < -1e-9 or float(np.max(weights)) > _MINV_CAP + 1e-9:
        raise _minv_fail("minv_weight_validation_failed", "最小方差权重归一化后校验失败，阻断发布",
                         solverStatus=solver_status, finalSum=final_sum)

    optimization_pool = {int(idx) for idx in cols}
    full_weights = np.zeros(len(candidates), dtype=np.float64)
    for pos, col_idx in enumerate(cols):
        full_weights[int(col_idx)] = float(weights[pos])
    nonzero = [idx for idx in sorted(optimization_pool) if full_weights[idx] > _MINV_WEIGHT_EPS]
    nonzero.sort(key=lambda idx: (
        -full_weights[idx], candidates[idx]["symbol"], candidates[idx]["instrumentId"],
    ))
    ranking: list[dict[str, Any]] = []
    for rank, idx in enumerate(nonzero, start=1):
        cand = candidates[idx]
        weight = float(full_weights[idx])
        ranking.append({
            "rank": rank,
            "instrumentId": cand["instrumentId"],
            "symbol": cand["symbol"],
            "name": cand["name"],
            "score": weight,
            "rawValue": weight,
            "weight": weight,
            "rawVolatility": None,
            "industry": None,
            "rawClose": cand["rawClose"],
            "adjustedClose": cand["adjustedClose"],
            "marketCap": None,
            "selected": rank <= recipe.top_n,
            "direction": None,
            "reasonCodes": [],
        })
    nonzero_set = set(nonzero)
    # Only stocks that actually entered the QP optimization pool can receive zero_minv_weight; stocks
    # pre-excluded for insufficient return history or common-window trimming keep their own category.
    for idx in sorted(optimization_pool):
        if idx in nonzero_set:
            continue
        cand = candidates[idx]
        exclusions.append({
            "instrumentId": cand["instrumentId"], "symbol": cand["symbol"], "name": cand["name"],
            "coverageClass": CoverageClass.NOT_APPLICABLE.value,
            "exclusionCode": "zero_minv_weight",
            "reason": "最小方差优化分配权重为 0，未入选组合",
            "evidence": {"weight": float(full_weights[idx])},
        })
    top_list = ranking[: recipe.top_n]
    preprocessing_stats: dict[str, Any] = {
        "targetWeightSum": _MINV_TARGET_WEIGHT,
        "cashWeight": _MINV_CASH_WEIGHT,
        "nonZeroCount": len(nonzero),
        "top20WeightSum": float(sum(row["weight"] for row in top_list)),
        "qualifiedPoolCount": int(len(cols)),
        "commonReturnDays": int(common_days),
        "solverStatus": solver_status,
        "candidatesBeforePreprocess": len(candidates),
        "validAfterPreprocess": len(ranking),
        "tiePairs": 0,
    }
    unique_exclusions: dict[Any, dict[str, Any]] = {}
    for pos, item in enumerate(exclusions):
        iid = item.get("instrumentId")
        key: Any = ("instrumentId", iid) if iid else ("row", pos)
        unique_exclusions[key] = item
    exclusions = sorted(unique_exclusions.values(),
                        key=lambda item: (item["symbol"], item["instrumentId"] or ""))
    if len(ranking) + len(exclusions) != verdict.universe_count:
        raise _minv_fail(
            "minv_exclusion_invariant_failed",
            f"最小方差观察榜排名数（{len(ranking)}）与剔除数（{len(exclusions)}）之和"
            f"不等于股票池数（{verdict.universe_count}），阻断发布",  # i18n: ignore
            rankedCount=len(ranking), excludedCount=len(exclusions), universeCount=verdict.universe_count,
        )
    return WatchComputation(
        readiness=verdict,
        outcome=Outcome.SELECTED,
        universe_count=verdict.universe_count,
        ranked_count=len(ranking),
        selected_count=len(top_list),
        excluded_count=len(exclusions),
        ranking=tuple(ranking),
        top_list=tuple(top_list),
        exclusions=tuple(exclusions),
        preprocessing_stats=preprocessing_stats,
    )


def compute_daily_watch(
    bundle: WatchInputBundle,
    recipe: DailyWatchRecipe,
    *,
    readiness: ReadinessVerdict | None = None,
    trusted_suspension_sources: frozenset[str] = SUSPENSION_EVIDENCE_SOURCES,
    strict_fact_coverage: bool = True,
    allow_tentative: bool = False,
) -> WatchComputation:
    """Run readiness gate + daily factor calculation + cross-sectional preprocessing + deterministic ranking.

    Refuses to compute if readiness is blocked (caller should handle blocked status without publishing a snapshot).
    """
    verdict = readiness or evaluate_watch_readiness(
        bundle, recipe,
        trusted_suspension_sources=trusted_suspension_sources,
        strict_fact_coverage=strict_fact_coverage,
        allow_tentative=allow_tentative,
    )
    if not verdict.ready:
        raise DomainError(
            code="readiness_blocked",
            message="data readiness gate blocked daily watch computation",
            details={"blockingCodes": list(verdict.blocking_codes),
                     "blockingReasons": list(verdict.blocking_reasons)},
        )
    if recipe.factor_kind == "min_variance_weights":
        return _compute_minv_daily_watch(bundle, recipe, verdict)

    day_iso = bundle.session_date.isoformat()
    cutoff_ns = _parse_iso_ns_strict(bundle.data_cutoff_at, field_name="dataCutoffAt")
    window_dates = list(verdict.window_dates)
    needs_turnover = recipe.factor_kind in {"mean_turnover", "lowvol_lowturn_composite"}
    day_cutoffs_ns = (
        _window_day_cutoffs_ns(
            bundle.calendar_sessions, window_dates,
            session_date_iso=day_iso, cutoff_ns=cutoff_ns, timezone=recipe.timezone,
        )
        if needs_turnover else []
    )
    exclusions: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []

    for rec in verdict.records:
        if rec.coverage_class is not CoverageClass.VALID:
            exclusions.append({
                "instrumentId": rec.instrument_id,
                "symbol": rec.symbol,
                "name": rec.name,
                "coverageClass": rec.coverage_class.value,
                "exclusionCode": rec.exclusion_code,
                "reason": rec.reason,
                "evidence": rec.evidence,
            })
            continue
        iid = rec.instrument_id
        assert iid is not None
        window_start_iso = window_dates[0] if window_dates else day_iso
        cached_bars = verdict.validated_window_bars.get(iid)
        if cached_bars is not None:
            f_dates = [d for d, _c, _v in cached_bars]
            f_raw_closes = np.asarray([c for _d, c, _v in cached_bars], dtype=np.float64)
            f_raw_volumes = np.asarray([v for _d, _c, v in cached_bars], dtype=np.float64)
        else:
            by_day, bar_invalid = _parse_and_validate_window_bars(
                bundle.bars[iid], window_start_iso=window_start_iso, day_iso=day_iso,
            )
            if bar_invalid is not None:
                inv_code, inv_reason, inv_evidence = bar_invalid
                raise DomainError(code=inv_code, message=inv_reason,
                                  details={"instrumentId": iid, **inv_evidence})
            f_dates = sorted(by_day)
            f_raw_closes = np.asarray([by_day[d][0] for d in f_dates], dtype=np.float64)
            f_raw_volumes = np.asarray([by_day[d][1] for d in f_dates], dtype=np.float64)

        inst = bundle.instruments.get(iid) or {}
        factor_rows = (bundle.factors.get(iid) or {}).get("rows") or []
        if recipe.adjustment == "raw" or not inst.get("adjustmentEligible", True):
            adj_closes = f_raw_closes.astype(np.float64, copy=True)
        elif iid in verdict.validated_adjusted_closes:
            adj_closes = np.asarray(verdict.validated_adjusted_closes[iid], dtype=np.float64)
        else:
            adj_closes = adjust_close_pit(
                f_dates, f_raw_closes, factor_rows,
                session_date_iso=day_iso, cutoff_ns=cutoff_ns, adjustment=recipe.adjustment,
            )
        close_series = pd.Series(adj_closes, index=f_dates, dtype=np.float64).reindex(window_dates)

        volume_series: pd.Series | None = None
        shares_series: pd.Series | None = None
        if needs_turnover:
            volume_series = pd.Series(f_raw_volumes, index=f_dates, dtype=np.float64).reindex(window_dates)
            split_events = (
                _extract_pit_factor_events_with_known(
                    list(factor_rows), session_date_iso=day_iso, cutoff_ns=cutoff_ns,
                )
                if recipe.split_adjust_shares and factor_rows else []
            )
            shares_series = _resolve_shares_series_pit(
                (bundle.shares.get(iid) or {}).get("rows") or [],
                window_dates=window_dates,
                day_cutoffs_ns=day_cutoffs_ns,
                cutoff_ns=cutoff_ns,
                kind=recipe.shares_kind,
                timezone=recipe.timezone,
                split_adjust=recipe.split_adjust_shares,
                split_events=split_events,
            )

        raw_vol: float | None = None
        raw_turn: float | None = None
        if recipe.factor_kind == "lowvol_lowturn_composite":
            raw_vol = _compute_rolling_return_std(close_series, recipe.lookback_window)
            tw = recipe.turnover_window if recipe.turnover_window is not None else 20
            min_p = recipe.turnover_min_periods if recipe.turnover_min_periods is not None else max(1, tw // 2)
            assert volume_series is not None and shares_series is not None
            raw_turn = _compute_mean_turnover(
                volume_series, shares_series, window=tw, min_periods=min_p, use_log=recipe.turnover_log,
            )
            if not math.isfinite(raw_vol):
                exclusions.append({
                    "instrumentId": iid, "symbol": rec.symbol, "name": rec.name,
                    "coverageClass": CoverageClass.INSUFFICIENT_HISTORY.value,
                    "exclusionCode": "insufficient_return_pairs",
                    "reason": "窗口内有效收益率样本不足，无法计算有限波动率",
                    "evidence": {"windowBars": len(window_dates)},
                })
                continue
            if not math.isfinite(raw_turn):
                exclusions.append({
                    "instrumentId": iid, "symbol": rec.symbol, "name": rec.name,
                    "coverageClass": CoverageClass.INSUFFICIENT_HISTORY.value,
                    "exclusionCode": "insufficient_turnover_observations",
                    "reason": "窗口内有效换手率交易日不足，无法计算有限换手率",
                    "evidence": {"turnoverWindow": tw, "minPeriods": min_p},
                })
                continue
            raw_value = float("nan")  # populated cross-sectionally from standardized components below
        else:
            raw_value = _compute_raw_factor(
                close_series, recipe, aligned_volume=volume_series, aligned_shares=shares_series,
            )
            if recipe.factor_kind == "mean_turnover" and math.isfinite(raw_value):
                raw_turn = raw_value
            if not math.isfinite(raw_value):
                excl_code = (
                    "insufficient_turnover_observations"
                    if recipe.factor_kind == "mean_turnover" else "insufficient_return_pairs"
                )
                excl_reason = (
                    "窗口内有效换手率交易日不足，无法计算有限换手率"
                    if recipe.factor_kind == "mean_turnover"
                    else "窗口内有效收益率样本不足，无法计算有限因子值"
                )
                exclusions.append({
                    "instrumentId": iid, "symbol": rec.symbol, "name": rec.name,
                    "coverageClass": CoverageClass.INSUFFICIENT_HISTORY.value,
                    "exclusionCode": excl_code,
                    "reason": excl_reason,
                    "evidence": {"windowBars": len(window_dates)},
                })
                continue

        raw_close_d = float(f_raw_closes[-1])
        industry = (
            resolve_industry_pit((bundle.classifications.get(iid) or {}).get("rows") or [],
                                 session_date_iso=day_iso, cutoff_ns=cutoff_ns, timezone=recipe.timezone)
            if recipe.neutralize in {"industry", "industry+size"} else None
        )
        shares_d = (
            resolve_shares_pit((bundle.shares.get(iid) or {}).get("rows") or [], cutoff_ns=cutoff_ns)
            if recipe.neutralize == "industry+size" else None
        )
        market_cap = (raw_close_d * shares_d) if (shares_d is not None and raw_close_d > 0) else None
        log_size = math.log(market_cap) if (market_cap is not None and market_cap > 0) else float("nan")
        candidates.append({
            "instrumentId": iid,
            "symbol": rec.symbol,
            "name": rec.name,
            "rawValue": raw_value,
            "rawVol": raw_vol,
            "rawTurn": raw_turn,
            "rawClose": raw_close_d,
            "adjustedClose": float(adj_closes[-1]),
            "industry": industry,
            "shares": shares_d,
            "marketCap": market_cap,
            "logSize": log_size,
        })

    # Empty proven watch list when all constituents had explainable exclusions
    if not candidates:
        return WatchComputation(
            readiness=verdict,
            outcome=Outcome.EMPTY,
            universe_count=verdict.universe_count,
            ranked_count=0,
            selected_count=0,
            excluded_count=len(exclusions),
            ranking=(),
            top_list=(),
            exclusions=tuple(sorted(exclusions, key=lambda e: (e["symbol"], e["instrumentId"] or ""))),
            preprocessing_stats={"candidatesBeforePreprocess": 0, "validAfterPreprocess": 0, "tiePairs": 0},
        )

    if recipe.factor_kind == "lowvol_lowturn_composite":
        vol_arr = np.asarray([c["rawVol"] for c in candidates], dtype=np.float64)
        turn_arr = np.asarray([c["rawTurn"] for c in candidates], dtype=np.float64)
        _, vol_z = _apply_clip_and_scale(vol_arr, recipe)
        _, turn_z = _apply_clip_and_scale(turn_arr, recipe)
        raw_arr = 0.5 * (-vol_z) + 0.5 * (-turn_z)
        for idx, cand in enumerate(candidates):
            cand["rawValue"] = float(raw_arr[idx]) if math.isfinite(raw_arr[idx]) else float("nan")
    else:
        raw_arr = np.asarray([c["rawValue"] for c in candidates], dtype=np.float64)

    clipped_arr, scaled_arr = _apply_clip_and_scale(raw_arr, recipe)
    x = scaled_arr.copy()

    if recipe.neutralize == "industry":
        x = _neutralize_1d(x, [c["industry"] for c in candidates], None)
    elif recipe.neutralize == "industry+size":
        log_sizes = np.asarray([c["logSize"] for c in candidates], dtype=np.float64)
        x = _neutralize_1d(x, [c["industry"] for c in candidates], log_sizes)

    ranked_rows: list[dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        score = float(x[idx])
        if not math.isfinite(score):
            if not math.isfinite(scaled_arr[idx]):
                code, reason = "lost_in_scaling", "截尾或标准化后截面方差为 0，无法计算有效分值"
            else:
                code, reason = "no_industry_or_size", "缺少行业或市值暴露，中性化后排除"
            ev_raw = cand["rawValue"] if math.isfinite(cand["rawValue"]) else None
            exclusions.append({
                "instrumentId": cand["instrumentId"], "symbol": cand["symbol"], "name": cand["name"],
                "coverageClass": CoverageClass.NOT_APPLICABLE.value,
                "exclusionCode": code, "reason": reason,
                "evidence": {"rawValue": ev_raw},
            })
            continue
        ranked_rows.append({
            "instrumentId": cand["instrumentId"],
            "symbol": cand["symbol"],
            "name": cand["name"],
            "score": score,
            "rawValue": cand["rawValue"],
            "rawVol": cand["rawVol"],
            "rawTurn": cand["rawTurn"],
            "clippedValue": float(clipped_arr[idx]),
            "scaledValue": float(scaled_arr[idx]),
            "industry": cand["industry"],
            "rawClose": cand["rawClose"],
            "adjustedClose": cand["adjustedClose"],
            "marketCap": cand["marketCap"],
        })

    if not ranked_rows:
        return WatchComputation(
            readiness=verdict,
            outcome=Outcome.EMPTY,
            universe_count=verdict.universe_count,
            ranked_count=0,
            selected_count=0,
            excluded_count=len(exclusions),
            ranking=(),
            top_list=(),
            exclusions=tuple(sorted(exclusions, key=lambda e: (e["symbol"], e["instrumentId"] or ""))),
            preprocessing_stats={"candidatesBeforePreprocess": len(candidates), "validAfterPreprocess": 0, "tiePairs": 0},
        )

    # Deterministic ranking: direction + (symbol ASC, instrumentId ASC) tie-break
    sign = 1.0 if recipe.rank_direction == "asc" else -1.0
    ranked_rows.sort(key=lambda r: (sign * r["score"], r["symbol"], r["instrumentId"]))

    tie_pairs = 0
    is_pure_vol = recipe.factor_kind == "rolling_return_std"
    full_ranking: list[dict[str, Any]] = []
    for pos, row in enumerate(ranked_rows, start=1):
        if pos > 1 and row["score"] == ranked_rows[pos - 2]["score"]:
            tie_pairs += 1
        entry: dict[str, Any] = {
            "rank": pos,
            "instrumentId": row["instrumentId"],
            "symbol": row["symbol"],
            "name": row["name"],
            "score": row["score"],
            "rawVolatility": (
                row["rawValue"] if is_pure_vol
                else (row["rawVol"] if row["rawVol"] is not None else None)
            ),
            "industry": row["industry"],
            "rawClose": row["rawClose"],
            "adjustedClose": row["adjustedClose"],
            "marketCap": row["marketCap"],
            "selected": pos <= recipe.top_n,
            "weight": None,
            "direction": None,
            "reasonCodes": [],
        }
        # Preserve exact schema & result_digest for rolling_return_std (e.g. LOWVOL_DAILY_V1); emit rawValue for
        # non-volatility / composite factors so UI and reports show the true raw factor value.
        if not is_pure_vol:
            entry["rawValue"] = row["rawValue"]
        if row.get("rawTurn") is not None:
            entry["rawTurn"] = row["rawTurn"]
            if recipe.turnover_log:
                entry["rawTurnover"] = math.exp(row["rawTurn"])
        full_ranking.append(entry)

    top_list = full_ranking[: recipe.top_n]
    exclusions.sort(key=lambda e: (e["symbol"], e["instrumentId"] or ""))
    return WatchComputation(
        readiness=verdict,
        outcome=Outcome.SELECTED,
        universe_count=verdict.universe_count,
        ranked_count=len(full_ranking),
        selected_count=len(top_list),
        excluded_count=len(exclusions),
        ranking=tuple(full_ranking),
        top_list=tuple(top_list),
        exclusions=tuple(exclusions),
        preprocessing_stats={
            "candidatesBeforePreprocess": len(candidates),
            "validAfterPreprocess": len(full_ranking),
            "tiePairs": tie_pairs,
            "scoreMin": full_ranking[0]["score"] if recipe.rank_direction == "asc" else full_ranking[-1]["score"],
            "scoreMax": full_ranking[-1]["score"] if recipe.rank_direction == "asc" else full_ranking[0]["score"],
        },
    )


# ── Inter-day Watch Comparison (G10 + v1 §6.2) ─────────────────────────────────────────────────────────────────────

def compare_watch_snapshots(
    previous: dict[str, Any] | None,
    current: dict[str, Any],
    *,
    gap_trading_days: list[str] | None = None,
) -> dict[str, Any]:
    """Compare one valid watch snapshot against the most recent earlier valid watch snapshot.

    Supports both ``replay`` (``validity="historical"``) and ``forward`` (``validity="current"``), while refusing
    mixed modes/validities/revisions/recipes or failed/expired bases. Uses full rankings when available so a stock
    moving from #25 to #18 reports ``previousRank=25, rankChange=+7`` rather than unknown.
    """
    mode = Mode(current["mode"])
    validity = Validity(current["validity"])
    outcome = Outcome(current["outcome"])
    expected_validity = Validity.CURRENT if mode is Mode.FORWARD else Validity.HISTORICAL
    if Channel(current["channel"]) is not Channel.WATCH:
        raise DomainError(code="not_comparable", message="watch comparison requires channel=watch")
    if validity is not expected_validity or outcome not in {Outcome.SELECTED, Outcome.EMPTY}:
        raise DomainError(code="not_comparable", message="current watch snapshot is not a valid comparison endpoint",
                          details={"mode": mode.value, "validity": validity.value, "outcome": outcome.value})

    if previous is None:
        return {
            "comparisonState": "first_observation",
            "first": True,
            "previousSnapshotId": None,
            "previousSessionDate": None,
            "historyGap": False,
            "gapTradingDays": [],
            "entered": [],
            "exited": [],
            "retained": [],
            "enteredCount": 0,
            "exitedCount": 0,
            "retainedCount": 0,
            "rankChanges": {},
            "topListDelta": [],
            "exitedDetails": [],
        }

    identity_keys = (*COMPARISON_IDENTITY_KEYS, "recipeDigest")
    prev_id = {k: previous.get(k) for k in identity_keys}
    curr_id = {k: current.get(k) for k in identity_keys}
    if prev_id != curr_id:
        raise DomainError(code="comparison_mismatch",
                          message="watch comparisons stay within one workspace, binding revision, channel, mode and recipe",
                          details={"previous": prev_id, "current": curr_id})
    prev_outcome = Outcome(previous["outcome"])
    prev_validity = Validity(previous["validity"])
    if prev_validity is not expected_validity or prev_outcome not in {Outcome.SELECTED, Outcome.EMPTY}:
        raise DomainError(code="not_comparable", message="previous watch snapshot is not a valid comparison base",
                          details={"outcome": prev_outcome.value, "validity": prev_validity.value})
    if previous.get("tentative"):
        raise DomainError(code="not_comparable", message="a tentative watch snapshot is never a formal comparison base")

    prev_top = {row["instrumentId"]: row for row in (previous.get("targets") or [])}
    curr_top = {row["instrumentId"]: row for row in (current.get("targets") or [])}
    prev_full = {row["instrumentId"]: row for row in (previous.get("ranking") or previous.get("targets") or [])}
    curr_full = {row["instrumentId"]: row for row in (current.get("ranking") or current.get("targets") or [])}
    curr_excl = {row["instrumentId"]: row for row in (current.get("exclusions") or []) if row.get("instrumentId")}
    current_tentative = bool(current.get("tentative"))
    missing_ids = {
        row.get("instrumentId") for row in (current.get("missingStocks") or [])
        if isinstance(row, dict) and row.get("instrumentId")
    }
    missing_symbols = {
        row.get("symbol") for row in (current.get("missingStocks") or [])
        if isinstance(row, dict) and row.get("symbol")
    }
    # A tentative list excludes isolated missing stocks from ranking only; it must never turn those gaps into false
    # exits or false entered signals.
    suppressed_exits = []
    if current_tentative:
        for iid in list(prev_top.keys() - curr_top.keys()):
            row = prev_top[iid]
            if iid in missing_ids or row.get("symbol") in missing_symbols:
                suppressed_exits.append(iid)
        for iid in list(curr_top.keys() - prev_top.keys()):
            row = curr_top[iid]
            if iid in missing_ids or row.get("symbol") in missing_symbols:
                # A missing stock cannot newly enter the list either.
                curr_top.pop(iid, None)
        for iid in suppressed_exits:
            curr_top.pop(iid, None)

    entered_ids = sorted(curr_top.keys() - prev_top.keys(), key=lambda iid: (curr_top[iid]["rank"], iid))
    suppressed_set = set(suppressed_exits)
    exited_ids = sorted((prev_top.keys() - curr_top.keys()) - suppressed_set,
                        key=lambda iid: (prev_top[iid]["rank"], iid))
    retained_ids = sorted(curr_top.keys() & prev_top.keys(), key=lambda iid: (curr_top[iid]["rank"], iid))

    rank_changes: dict[str, int | None] = {}
    top_delta: list[dict[str, Any]] = []
    for row in sorted(curr_top.values(), key=lambda r: r["rank"]):
        iid = row["instrumentId"]
        prev_row = prev_full.get(iid)
        prev_rank = prev_row["rank"] if prev_row is not None else None
        change = (prev_rank - row["rank"]) if prev_rank is not None else None
        rank_changes[iid] = change
        status = "retained" if iid in prev_top else "entered"
        top_delta.append({
            "instrumentId": iid,
            "symbol": row.get("symbol"),
            "name": row.get("name"),
            "status": status,
            "currentRank": row["rank"],
            "previousRank": prev_rank,
            "rankChange": change,
            "score": row["score"],
            "previousScore": prev_row["score"] if prev_row is not None else None,
        })

    exited_details: list[dict[str, Any]] = []
    for iid in exited_ids:
        prev_row = prev_top[iid]
        curr_row = curr_full.get(iid)
        excl = curr_excl.get(iid)
        curr_rank = curr_row["rank"] if curr_row is not None else None
        change = (prev_row["rank"] - curr_rank) if curr_rank is not None else None
        if curr_row is not None:
            exit_reason = "dropped_below_top_n"
        elif excl is not None:
            exit_reason = excl.get("exclusionCode") or "excluded"
        else:
            exit_reason = "left_universe"
        exited_details.append({
            "instrumentId": iid,
            "symbol": prev_row.get("symbol"),
            "name": prev_row.get("name"),
            "previousRank": prev_row["rank"],
            "currentRank": curr_rank,
            "rankChange": change,
            "previousScore": prev_row.get("score"),
            "currentScore": curr_row["score"] if curr_row is not None else None,
            "exitReason": exit_reason,
        })

    gaps = list(gap_trading_days or [])
    state = "empty_list" if outcome is Outcome.EMPTY else ("compared_across_gap" if gaps else "compared")
    return {
        "comparisonState": state,
        "first": False,
        "tentative": current_tentative,
        "suppressedMissingExits": suppressed_exits,
        "previousSnapshotId": previous.get("snapshotId"),
        "previousSessionDate": previous.get("sessionDate"),
        "historyGap": bool(gaps),
        "gapTradingDays": gaps,
        "entered": entered_ids,
        "exited": exited_ids,
        "retained": retained_ids,
        "enteredCount": len(entered_ids),
        "exitedCount": len(exited_ids),
        "retainedCount": len(retained_ids),
        "rankChanges": rank_changes,
        "topListDelta": top_delta,
        "exitedDetails": exited_details,
    }


def compute_match_scores(ranking: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[float | None]:
    """Unified 0-100 "match score" from one snapshot's full ranking order.

    N is the number of actually ranked stocks in this snapshot; r is the average 1-based rank of rows sharing the
    exact unrounded raw score. For N >= 2 the score is 100 * (N - r) / (N - 1), rounded to one decimal for display;
    N == 1 has no comparable spread (None); N == 0 returns an empty list. Ties keep the engine's deterministic order.
    """
    rows = list(ranking or [])
    n = len(rows)
    if n <= 1:
        return [None] * n
    by_score: dict[float, list[int]] = {}
    for idx, row in enumerate(rows):
        score = row.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
            continue
        by_score.setdefault(float(score), []).append(idx)
    average_rank: list[float] = [0.0] * n
    for indices in by_score.values():
        avg = sum(pos + 1 for pos in indices) / len(indices)
        for pos in indices:
            average_rank[pos] = avg
    out: list[float | None] = []
    for idx, row in enumerate(rows):
        score = row.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
            out.append(None)
            continue
        r = average_rank[idx]
        value = 100.0 * (n - r) / (n - 1)
        # Display uses one decimal; keep the rounded value stable across clients and snapshots.
        out.append(round(value, 1))
    return out


def selection_reason_text(recipe: DailyWatchRecipe, rank: int, top_n: int | None = None,
                          raw_score: float | None = None) -> str:
    limit = top_n if top_n is not None else recipe.top_n
    if getattr(recipe, "source_kind", "builtin") == "quant_signal":
        base = f"Quant 信号排名前 {limit}（第 {rank} 名）"
        if raw_score is not None and math.isfinite(float(raw_score)):
            return f"{base} · 原始分 {float(raw_score):.6g}"
        return base
    if recipe.factor_kind == "rolling_return_std":
        return f"行业与市值调整后波动相对较低，进入前 {limit}（第 {rank} 名）"
    if recipe.factor_kind == "mean_turnover":
        return f"行业与市值调整后换手相对较低，进入前 {limit}（第 {rank} 名）"
    if recipe.factor_kind == "momentum_skip":
        return f"行业与市值调整后 12–1 动量相对居前，进入前 {limit}（第 {rank} 名）"
    if recipe.factor_kind == "lowvol_lowturn_composite":
        return f"行业与市值调整后低波与低换手综合居前，进入前 {limit}（第 {rank} 名）"
    if recipe.factor_kind == "high_proximity":
        return f"行业与市值调整后距离 52 周新高最近，进入前 {limit}（第 {rank} 名）"
    if recipe.factor_kind == "return_skew":
        return f"行业与市值调整后收益偏度较低，进入前 {limit}（第 {rank} 名）"
    if recipe.factor_kind == "min_variance_weights":
        return f"最小方差优化目标权重居前，进入前 {limit}（第 {rank} 名）"
    return f"进入前 {limit}（第 {rank} 名）"


def compare_same_day_revisions(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any] | None:
    """Difference between two revisions of the same trading day's list (a data revision, not a cross-day move)."""
    if not previous:
        return None
    prev_top = {row["instrumentId"]: row for row in (previous.get("targets") or [])}
    curr_top = {row["instrumentId"]: row for row in (current.get("targets") or [])}
    prev_full = {row["instrumentId"]: row for row in (previous.get("ranking") or previous.get("targets") or [])}
    curr_full = {row["instrumentId"]: row for row in (current.get("ranking") or current.get("targets") or [])}
    added = sorted(curr_top.keys() - prev_top.keys(), key=lambda iid: curr_top[iid]["rank"])
    removed = sorted(prev_top.keys() - curr_top.keys(), key=lambda iid: prev_top[iid]["rank"])
    rank_moves = []
    for iid in sorted(curr_top.keys() & prev_top.keys(), key=lambda i: curr_top[i]["rank"]):
        before = prev_full.get(iid, {}).get("rank")
        after = curr_top[iid]["rank"]
        if before != after:
            rank_moves.append({"instrumentId": iid, "symbol": curr_top[iid].get("symbol"),
                               "previousRank": before, "currentRank": after,
                               "rankChange": (before - after) if before is not None else None})
    return {
        "kind": "data_revision",
        "previousSnapshotId": previous.get("snapshotId"),
        "previousRevisionNo": previous.get("revisionNo"),
        "added": added,
        "removed": removed,
        "addedCount": len(added),
        "removedCount": len(removed),
        "rankChanges": rank_moves,
        "changed": bool(added or removed or rank_moves),
        "previousRankedCount": len(prev_full),
        "currentRankedCount": len(curr_full),
    }


def build_watch_payload(
    *,
    workspace_id: str,
    binding_id: str,
    binding_revision: int,
    recipe: DailyWatchRecipe,
    computation: WatchComputation,
    comparison: dict[str, Any],
    mode: Mode,
    observed_at: str,
    input_manifest_id: str | None = None,
    next_backfill_at: str | None = None,
    revision_delta: dict[str, Any] | None = None,
    realtime: bool = True,
) -> dict[str, Any]:
    """Build a schemaVersion=2 ``channel=watch`` payload with zero invented weights/positions/returns."""
    validity = Validity.CURRENT if mode is Mode.FORWARD else Validity.HISTORICAL
    delta_by_id = {row["instrumentId"]: row for row in comparison.get("topListDelta") or []}
    ranking_rows = [dict(row) for row in computation.ranking]
    scores = compute_match_scores(ranking_rows)
    is_quant = getattr(recipe, "source_kind", "builtin") == "quant_signal"
    for row, match in zip(ranking_rows, scores, strict=True):
        row["matchScore"] = match
        row["matchReason"] = selection_reason_text(
            recipe, int(row.get("rank") or 1),
            raw_score=(row.get("rawValue") if is_quant else None),
        )
    match_by_id = {row["instrumentId"]: row["matchScore"] for row in ranking_rows}
    targets = []
    for row in computation.top_list:
        delta = delta_by_id.get(row["instrumentId"])
        target_row: dict[str, Any] = {
            "instrumentId": row["instrumentId"],
            "symbol": row["symbol"],
            "name": row["name"],
            "rank": row["rank"],
            "score": row["score"],
            "matchScore": match_by_id.get(row["instrumentId"]),
            "matchReason": selection_reason_text(
                recipe, int(row["rank"]),
                raw_score=(row.get("rawValue") if is_quant else None),
            ),
            "rawVolatility": row.get("rawVolatility"),
            "industry": row.get("industry"),
            "weight": row.get("weight"),
            "direction": row.get("direction"),
            "reasonCodes": [],
            "watchStatus": ("first_observation" if comparison["first"]
                            else (delta["status"] if delta else "selected")),
            "previousRank": delta["previousRank"] if delta else None,
            "rankChange": delta["rankChange"] if delta else None,
        }
        if "rawValue" in row:
            target_row["rawValue"] = row["rawValue"]
        if "rawTurn" in row:
            target_row["rawTurn"] = row["rawTurn"]
        if "rawTurnover" in row:
            target_row["rawTurnover"] = row["rawTurnover"]
        targets.append(target_row)
    readiness = computation.readiness
    tentative = bool(readiness.tentative)
    missing_stocks = list(readiness.missing_stocks) if tentative else []
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "workspaceId": workspace_id,
        "bindingId": binding_id,
        "bindingRevision": binding_revision,
        "market": recipe.market,
        "sessionDate": computation.readiness.session_date.isoformat(),
        "channel": Channel.WATCH.value,
        "mode": mode.value,
        "outcome": computation.outcome.value,
        "validity": validity.value,
        "publication": Publication.RESEARCH_ONLY.value,
        "strategyName": recipe.strategy_name,
        "recipeId": recipe.recipe_id,
        "recipeVersion": recipe.recipe_version,
        "recipeDigest": recipe.digest(),
        "derivedFrom": recipe.derived_from,
        "dataCutoffAt": computation.readiness.data_cutoff_at,
        "dataThrough": computation.readiness.data_through,
        "observedAt": observed_at,
        "inputManifestId": input_manifest_id,
        "decisionId": None,
        "decisionAt": None,
        "targetCashWeight": None,
        "positionsFabricated": False,
        "monthlyReturnsAttributed": False,
        "universeCount": computation.universe_count,
        "rankedCount": computation.ranked_count,
        "selectedCount": computation.selected_count,
        "excludedCount": computation.excluded_count,
        "comparisonSnapshotId": comparison.get("previousSnapshotId"),
        "historyGap": bool(comparison.get("historyGap")),
        "reasonCodes": [],
        "targets": targets,
        "ranking": ranking_rows,
        "exclusions": list(computation.exclusions),
        "diff": comparison,
        "dataQuality": computation.readiness.data_quality,
        "evidenceStatus": computation.readiness.evidence_status,
        "preprocessingStats": computation.preprocessing_stats,
        "events": [],
        "tentative": tentative,
        "completeCount": readiness.complete_count if tentative else computation.readiness.universe_count,
        "missingStocks": missing_stocks,
        "missingLimit": readiness.missing_limit,
        "realtime": bool(realtime),
    }
    if next_backfill_at:
        payload["nextBackfillAt"] = next_backfill_at
    if revision_delta is not None:
        payload["revisionDelta"] = revision_delta
        payload["revisionKind"] = "data_revision"
    return payload


def sealed_watch_input_fingerprint(bundle: WatchInputBundle, recipe: DailyWatchRecipe,
                                   verdict: ReadinessVerdict) -> dict[str, Any]:
    """Semantic input fingerprint for ``requestKey`` & ``input_manifest`` (excludes runtime clocks/paths)."""
    if getattr(recipe, "source_kind", "builtin") == "quant_signal":
        revisions = dict(bundle.input_revisions or {})
        return {
            "sessionDate": bundle.session_date.isoformat(),
            "dataCutoffAt": bundle.data_cutoff_at,
            "calendarId": bundle.calendar_id,
            "windowStart": bundle.session_date.isoformat(),
            "windowEnd": bundle.session_date.isoformat(),
            "windowTradingDays": 1,
            "quantInputDigest": revisions.get("quantInputDigest"),
            "quantProjectDigest": revisions.get("quantProjectDigest"),
            "quantVersion": revisions.get("quantVersion"),
            "quantSettingsDigest": revisions.get("quantSettingsDigest"),
            "quantObjectId": revisions.get("quantObjectId"),
            "quantMode": revisions.get("quantMode"),
            "revisionsAudit": {"quantInputDigest": revisions.get("quantInputDigest")},
        }
    bar_revs = {iid: int((bundle.bars.get(iid) or {}).get("revision") or 0)
                for iid in sorted(bundle.bars)}
    factor_revs = {iid: int((bundle.factors.get(iid) or {}).get("revision") or 0)
                   for iid in sorted(bundle.factors)}
    cls_revs = {iid: int((bundle.classifications.get(iid) or {}).get("revision") or 0)
                for iid in sorted(bundle.classifications)}
    sh_revs = {iid: int((bundle.shares.get(iid) or {}).get("revision") or 0)
               for iid in sorted(bundle.shares)}
    # Include exact point-in-time data hashes up to D so any revision or historical correction changes requestKey
    # while future perturbations after D leave the fingerprint bit-exact identical!
    day_iso = bundle.session_date.isoformat()
    cutoff_ns = _parse_iso_ns_strict(bundle.data_cutoff_at, field_name="dataCutoffAt")
    window_start_iso = verdict.window_dates[0] if verdict.window_dates else day_iso
    active_ids = sorted({
        r.instrument_id for r in verdict.records
        if r.instrument_id
    })
    valid_ids = sorted({
        r.instrument_id for r in verdict.records
        if r.coverage_class is CoverageClass.VALID and r.instrument_id
    })

    pit_bar_items: list[list[Any]] = []
    for iid in active_ids:
        cached = verdict.validated_window_bars.get(iid)
        if cached is not None:
            pit_bar_items.append([iid, [[d, c, v] for d, c, v in cached]])
        elif iid in bundle.bars:
            by_day, _ = _parse_and_validate_window_bars(
                bundle.bars[iid], window_start_iso=window_start_iso, day_iso=day_iso,
            )
            pit_bar_items.append([iid, [[d, by_day[d][0], by_day[d][1]] for d in sorted(by_day)]])
    pit_bar_digest = content_digest(pit_bar_items)

    pit_factor_items: list[list[Any]] = []
    if recipe.adjustment != "raw":
        for iid in valid_ids:
            inst = bundle.instruments.get(iid) or {}
            if not inst.get("adjustmentEligible", True):
                continue
            rows = (bundle.factors.get(iid) or {}).get("rows") or []
            events = _extract_pit_factor_events(list(rows), session_date_iso=day_iso, cutoff_ns=cutoff_ns)
            pit_factor_items.append([iid, [[ex, sp, dv] for ex, sp, dv in events]])
    pit_factor_digest = content_digest(pit_factor_items)

    pit_cls_digest = content_digest([
        [iid, resolve_industry_pit((bundle.classifications.get(iid) or {}).get("rows") or [],
                                   session_date_iso=day_iso, cutoff_ns=cutoff_ns, timezone=recipe.timezone)]
        for iid in valid_ids
    ] if recipe.neutralize in {"industry", "industry+size"} else [])
    needs_turnover_shares = recipe.factor_kind in {"mean_turnover", "lowvol_lowturn_composite"}
    if needs_turnover_shares:
        pit_shares_items = []
        for iid in valid_ids:
            sh_rows = (bundle.shares.get(iid) or {}).get("rows") or []
            out_val = (
                resolve_shares_pit(sh_rows, cutoff_ns=cutoff_ns, kind="outstanding")
                if recipe.neutralize == "industry+size" else None
            )
            turn_recs = _parse_pit_share_records(
                sh_rows, cutoff_ns=cutoff_ns, kind=recipe.shares_kind, timezone=recipe.timezone,
            )
            pit_shares_items.append([iid, out_val, [[kn, rd, val] for kn, rd, val in turn_recs]])
        pit_shares_digest = content_digest(pit_shares_items)
    else:
        pit_shares_digest = content_digest([
            [iid, resolve_shares_pit((bundle.shares.get(iid) or {}).get("rows") or [], cutoff_ns=cutoff_ns)]
            for iid in valid_ids
        ] if recipe.neutralize == "industry+size" else [])
    pit_members = sorted(
        (str(r.instrument_id or ""), str(r.symbol or ""), r.coverage_class.value, str(r.exclusion_code or ""))
        for r in verdict.records
    )
    extra: dict[str, Any] = {}
    if recipe.factor_kind == "min_variance_weights":
        pit_st_items: list[list[Any]] = []
        for iid in sorted(bundle.st or {}):
            rows = (bundle.st.get(iid) or {}).get("rows") or []
            kept: list[list[Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_date = str(row.get("date") or "")
                if not row_date or row_date > day_iso:
                    continue
                raw_known = row.get("knownAt")
                if raw_known is None:
                    continue
                try:
                    known_ns = _parse_iso_ns_strict(raw_known, field_name="knownAt")
                except DomainError:
                    continue
                if known_ns > cutoff_ns:
                    continue
                kept.append([row_date, bool(row.get("isST"))])
            pit_st_items.append([iid, sorted(kept)])
        extra["pitStDigest"] = content_digest(pit_st_items)
    return {
        "sessionDate": day_iso,
        "dataCutoffAt": bundle.data_cutoff_at,
        "calendarId": bundle.calendar_id,
        "windowStart": verdict.window_dates[0] if verdict.window_dates else None,
        "windowEnd": verdict.window_dates[-1] if verdict.window_dates else None,
        "windowTradingDays": len(verdict.window_dates),
        "membersDigest": content_digest(pit_members),
        "pitBarsDigest": pit_bar_digest,
        "pitFactorsDigest": pit_factor_digest,
        "pitClassificationDigest": pit_cls_digest,
        "pitSharesDigest": pit_shares_digest,
        **extra,
        # Note: store raw revisions separately in manifest audit metadata rather than requestKey so a future-only
        # bar appended on D+1 (which bumps Market's series revision without changing <= D rows!) doesn't create a
        # spurious revision for historical day D, whereas any revision to <= D bars/actions/facts changes the
        # point-in-time digests above!
        "revisionsAudit": {
            "members": bundle.members_meta.get("revision"),
            "barsDigest": content_digest(bar_revs),
            "factorsDigest": content_digest(factor_revs),
            "classificationDigest": content_digest(cls_revs),
            "sharesDigest": content_digest(sh_revs),
        },
    }
