#!/usr/bin/env python3
"""QAC-1214 Stage 2: pre-registered continuous Walk-Forward study for multi-factor signals.

Reproducible, read-only local-Market experiment implementing
``docs/quant-multifactor-preregistration.md`` with Quant native ``SignalPanel``,
``generate_multi_factor``, ``generate_tabular_ml``, ``ClockEngine`` and
``run_walk_forward`` (handoff="continuous_carry").

Usage (from repository root)::

    .venv/bin/python -m scripts.quant_multifactor_study
    .venv/bin/python -m scripts.quant_multifactor_study --out output/quant-multifactor-study-20261223

The script never downloads market data (all reads are direct read-only reads of
``data/store/modules/market/``), never pushes git, and never restarts services.
"""
from __future__ import annotations

import argparse
import copy
import gc
import json
import math
import os
import pickle
import sqlite3
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.quant.native.signal_engine import (  # noqa: E402
    SignalPanel,
    check_signal_lookahead,
    generate_multi_factor,
    generate_tabular_ml,
    preprocess_cross_section,
)
from modules.quant.native.strategy_engine.clock import ClockEngine  # noqa: E402
from modules.quant.native.strategy_engine.market_data import (  # noqa: E402
    build_market_data,
    compute_exact_multipliers,
)
from modules.quant.native.strategy_engine.sweep import run_walk_forward  # noqa: E402
from modules.quant.native.strategy_engine.types import (  # noqa: E402
    CorporateAction,
    EngineConfig,
    InstrumentSpec,
    OrderStatus,
)
from scripts import quant_multifactor_lib as LIB  # noqa: E402

MARKET_ROOT = ROOT / "data" / "store" / "modules" / "market"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PANEL_START = "2017-06-01"
OOS_START = "2021-01-04"
OOS_END = "2026-12-21"
DAY_MS = 86_400_000
NS_PER_MS = 1_000_000
OUT_DEFAULT = ROOT / "output" / "quant-multifactor-study-20261223"

INDEX_IDS = {
    "000300.SH": "vi2_0fbf04b7a3ad4440a6d60be8368749b2",
    "000905.SH": "vi2_828a3d73037b4568a6a94d035fbd9a20",
    "000906.SH": "vi2_a19351f2219e4b8a87263ddd01260fec",
    "ALL.SH": "vi2_a84a8edda5154fff9e10de929e22d9f9",
}
FIN_METRICS = frozenset({
    "em:PARENT_NETPROFIT_TTM", "em:PARENT_NETPROFIT", "em:MGJYXJJE_TTM",
    "em:BASIC_EPS_TTM", "em:BPS", "em:YOYNI", "em:WEIGHTAVG_ROE_TTM", "em:YOYOR",
})
SLIPPAGE_BPS = 5.0
COMMISSION_RATE = 0.0003
COMMISSION_MIN = 5.0


def _to_ms(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        number = int(value)
        return number // NS_PER_MS if number >= 10**14 else number
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            number = int(text)
            return number // NS_PER_MS if number >= 10**14 else number
    return None


def _ns_to_day(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1_000_000_000, tz=SHANGHAI).date().isoformat()


def _ms_to_day(ms: int) -> str:
    """Convert epoch milliseconds to the Asia/Shanghai calendar date (``YYYY-MM-DD``)."""
    return datetime.fromtimestamp(float(ms) / 1000.0, tz=SHANGHAI).date().isoformat()


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _aggregate_action_rows(
    rows: list[dict[str, Any]] | None,
    *,
    panel_start: str = PANEL_START,
    panel_end: str = OOS_END,
) -> list[dict[str, Any]]:
    """Aggregate raw local action rows by exDate with explicit-over-factor precedence.

    Local Baostock actions repeat each ex-date as explicit ``cash_dividend`` /
    ``stock_dividend`` / ``split`` rows plus a ``factor`` row carrying the same
    adjustment.  Folding both would square the split ratio.  Per ex-date:
    explicit rows win (cash sums, split/stock ratios multiply, dividend_factor=1);
    the ``factor`` row is used only for dates that have no explicit row (ratio as
    split_ratio and dividendFactor as dividend_factor).
    """
    by_day: dict[str, list[dict[str, Any]]] = {}
    for row in rows or []:
        kind = str(row.get("kind") or "")
        if kind not in ("cash_dividend", "split", "stock_dividend", "factor"):
            continue
        ex_ms = _to_ms(row.get("exDate"))
        if ex_ms is None:
            continue
        known_ms = _to_ms(row.get("knownAt")) or ex_ms
        by_day.setdefault(_ms_to_day(ex_ms), []).append({
            "kind": kind,
            "ex_ms": int(ex_ms),
            "known_ms": int(known_ms),
            "ratio": _float_or_none(row.get("ratio")),
            "amount": _float_or_none(row.get("amount")),
            "dividend_factor": _float_or_none(row.get("dividendFactor")),
        })
    out: list[dict[str, Any]] = []
    for ex_day in sorted(by_day):
        items = by_day[ex_day]
        explicit = [item for item in items if item["kind"] != "factor"]
        factors = [item for item in items if item["kind"] == "factor"]
        if explicit:
            split_ratio = 1.0
            cash_dividend = 0.0
            known_ms = max(int(item["known_ms"]) for item in explicit)
            for item in explicit:
                if item["kind"] in ("split", "stock_dividend"):
                    ratio = item["ratio"]
                    if ratio is not None and ratio > 0.0:
                        split_ratio *= ratio
                elif item["kind"] == "cash_dividend":
                    amount = item["amount"]
                    if amount is not None and amount > 0.0:
                        cash_dividend += amount
            dividend_factor = 1.0
            source_used = "explicit"
        elif factors:
            split_ratio = 1.0
            dividend_factor = 1.0
            known_ms = max(int(item["known_ms"]) for item in factors)
            for item in factors:
                ratio = item["ratio"]
                if ratio is not None and ratio > 0.0:
                    split_ratio *= ratio
                d_factor = item["dividend_factor"]
                if d_factor is not None and d_factor > 0.0:
                    dividend_factor *= d_factor
            cash_dividend = 0.0
            source_used = "factor"
        else:
            continue
        known_day = _ms_to_day(known_ms)
        eff_day = max(ex_day, known_day)
        if eff_day < panel_start or eff_day > panel_end:
            continue
        out.append({
            "exDate": ex_day,
            "known_ms": known_ms,
            "eff_day": eff_day,
            "split_ratio": float(split_ratio),
            "cash_dividend": float(cash_dividend),
            "dividend_factor": float(dividend_factor),
            "source_used": source_used,
        })
    return out


def _parse_corporate_actions(
    rows: list[dict[str, Any]] | None,
    *,
    session_ords: np.ndarray,
    open_times_ms: np.ndarray,
    panel_start: str = PANEL_START,
    panel_end: str = OOS_END,
    symbol_idx: int = 0,
) -> tuple[list[CorporateAction], list[tuple[str, int, float]]]:
    """Parse + session-align corporate actions (ms -> calendar day -> ex session)."""
    t_len = len(session_ords)
    actions: list[CorporateAction] = []
    split_events: list[tuple[str, int, float]] = []
    for item in _aggregate_action_rows(rows, panel_start=panel_start, panel_end=panel_end):
        eff_ord = date.fromisoformat(item["eff_day"]).toordinal()
        pos = int(np.searchsorted(session_ords, eff_ord, side="left"))
        while pos < t_len and int(item["known_ms"]) > int(open_times_ms[pos]):
            pos += 1
        if pos >= t_len:
            continue
        actions.append(CorporateAction(
            symbol_idx=symbol_idx,
            ex_date=item["exDate"],
            ex_session_id=int(session_ords[pos]),
            ex_time_ns=int(open_times_ms[pos]) * NS_PER_MS,
            split_ratio=float(item["split_ratio"]),
            cash_dividend=float(item["cash_dividend"]),
            dividend_factor=float(item["dividend_factor"]),
            source="action",
        ))
        if item["split_ratio"] != 1.0:
            split_events.append((item["exDate"], int(item["known_ms"]), float(item["split_ratio"])))
    return actions, split_events


def _read_series(iid: str, columns: list[str] | None = None) -> pd.DataFrame | None:
    sdir = MARKET_ROOT / "series" / iid / "ohlcv.last.regular.1d"
    ptr_path = sdir / "pointer.json"
    if not ptr_path.is_file():
        return None
    ptr = json.loads(ptr_path.read_text(encoding="utf-8"))
    frames = []
    for part in (ptr.get("parts") or {}).values():
        path = sdir / part
        if not path.is_file():
            continue
        schema_names = set(pq.read_schema(path).names)
        use_columns = [c for c in columns if c in schema_names] if columns else None
        frames.append(pq.read_table(path, columns=use_columns).to_pandas())
    if not frames:
        return None
    out = pd.concat(frames, ignore_index=True)
    out = out.sort_values("time").drop_duplicates("time", keep="last")
    return out


class MarketLoader:
    """Loads local Market documents read-only into Quant-native panel/engine matrices."""

    def __init__(self, panel_start: str = PANEL_START, panel_end: str = OOS_END):
        self.panel_start = panel_start
        self.panel_end = panel_end
        # Sessions come from the locally stored CSI 800 index daily series.
        idx = _read_series(INDEX_IDS["000906.SH"], ["time", "close"])
        if idx is None or idx.empty:
            raise RuntimeError("Local 000906.SH index series is missing.")
        idx["day"] = [_ns_to_day(int(t)) for t in idx["time"].to_numpy()]
        idx = idx[(idx["day"] >= panel_start) & (idx["day"] <= panel_end)]
        self.index_days: list[str] = idx["day"].tolist()
        self.index_close = {
            key: self._index_close(key) for key in ("000906.SH", "000300.SH", "000905.SH")
        }
        self.dates = pd.to_datetime(self.index_days).tz_localize("UTC")
        self.labels_ms = (self.dates.as_unit("ms").asi8).astype(np.int64)
        self.close_times_ms = self.labels_ms + 7 * 3_600_000  # 15:00 Asia/Shanghai
        self.open_times_ms = self.labels_ms + 1 * 3_600_000 + 30 * 60_000  # 09:30 Asia/Shanghai
        self.day_to_idx = {d: i for i, d in enumerate(self.index_days)}
        self.session_ords = np.array([date.fromisoformat(d).toordinal() for d in self.index_days], dtype=np.int32)
        self._load_identity()
        self._load_classifications()

    def _index_close(self, symbol: str) -> dict[str, float]:
        data = _read_series(INDEX_IDS[symbol], ["time", "close"])
        out: dict[str, float] = {}
        if data is None:
            return out
        for ts, close in zip(data["time"].to_numpy(), data["close"].to_numpy(dtype=np.float64), strict=True):
            day = _ns_to_day(int(ts))
            if self.panel_start <= day <= self.panel_end and math.isfinite(close) and close > 0:
                out[day] = float(close)
        return out

    def _load_identity(self) -> None:
        db_path = MARKET_ROOT / "identity.sqlite"
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute("SELECT id, code, start, end FROM codes WHERE market='CN'").fetchall()
            self.code_periods: dict[str, list[tuple[str, int, int | None]]] = {}
            self.id_codes: dict[str, list[tuple[str, int, int | None]]] = {}
            for iid, code, start, end in rows:
                self.code_periods.setdefault(code, []).append((iid, int(start), int(end) if end is not None else None))
                self.id_codes.setdefault(iid, []).append((code, int(start), int(end) if end is not None else None))
            self.meta: dict[str, dict[str, Any]] = {}
            for iid, code, name, asset_class, record_json in conn.execute(
                "SELECT id, code, name, asset_class, record FROM instruments WHERE market='CN'"
            ):
                rec = json.loads(record_json)
                self.meta[iid] = {
                    "instrumentId": iid,
                    "code": code,
                    "symbol": str(rec.get("displaySymbol") or rec.get("symbol") or code),
                    "name": name or rec.get("name") or code,
                    "assetClass": asset_class,
                    "securityType": rec.get("securityType"),
                    "listedFrom": rec.get("listedFrom"),
                    "delistedAt": rec.get("delistedAt") or rec.get("retiredAt"),
                    "calendarId": rec.get("calendarId") or "XSHG",
                    "currency": rec.get("currency") or "CNY",
                }
        finally:
            conn.close()

    def _load_classifications(self) -> None:
        snapshots: list[tuple[int, dict[str, str]]] = []
        for path in sorted((MARKET_ROOT / "research" / "classification").glob("market-CN-*.json")):
            doc = json.loads(path.read_text(encoding="utf-8"))
            rows = doc.get("rows") or []
            if not rows:
                continue
            known = min(int(r["knownAt"]) for r in rows)
            mapping = {str(r["stock"]): str(r["name"]) for r in rows if r.get("name")}
            if mapping:
                snapshots.append((known, mapping))
        snapshots.sort(key=lambda item: item[0])
        self.cls_known_ms = np.array([_to_ms(k) for k, _ in snapshots], dtype=np.int64)
        self.cls_maps = [m for _, m in snapshots]

    def _map_code_iid(self, code: str, start_ns: int, end_ns: int) -> str | None:
        for iid, cs, ce in self.code_periods.get(code, ()):
            c_end = ce if ce is not None else (1 << 62)
            if max(cs, start_ns) < min(c_end, end_ns):
                return iid
        cands = self.code_periods.get(code, ())
        return cands[-1][0] if cands else None

    def _code_at(self, iid: str, ns: int) -> str:
        for code, cs, ce in self.id_codes.get(iid, ()):
            if cs <= ns and (ce is None or ns < ce):
                return code
        return self.meta[iid]["code"]

    def load_universe(self, index_symbol: str) -> dict[str, Any]:
        """Load all stocks in the historical member document of one index (read-only)."""
        if index_symbol == "000906.SH":
            parts = [self.load_universe("000300.SH"), self.load_universe("000905.SH")]
            intervals: dict[str, list[tuple[int, int, int]]] = {}
            for part in parts:
                for iid, rows in part["intervals"].items():
                    intervals.setdefault(iid, []).extend(rows)
            return {"index": index_symbol, "intervals": intervals, "iids": sorted(intervals)}
        doc = json.loads((MARKET_ROOT / "research" / "members" / f"{INDEX_IDS[index_symbol]}.json").read_text(encoding="utf-8"))
        member_rows = doc.get("rows") or []
        intervals: dict[str, list[tuple[int, int, int]]] = {}
        end_ns = int((pd.Timestamp(OOS_END, tz="UTC").value // 1_000_000) * 1_000_000)
        start_ns = int((pd.Timestamp(PANEL_START, tz="UTC").value // 1_000_000) * 1_000_000)
        for row in member_rows:
            code = str(row["code"])
            r_from = int(row["from"])
            r_until = int(row["until"]) if row.get("until") is not None else (1 << 62)
            r_known = int(row.get("knownAt") or row["from"])
            iid = self._map_code_iid(code, max(r_from, start_ns), min(r_until, end_ns + 1))
            if iid is None:
                continue
            intervals.setdefault(iid, []).append((r_from, r_until, r_known))
        return {"index": index_symbol, "intervals": intervals, "iids": sorted(intervals)}

    def load_iids(self, iids: list[str], *, with_financials: bool = True) -> dict[str, Any]:
        """Load bars/actions/shares/industry/financials/ST for a list of instrument IDs."""
        T = len(self.index_days)
        N = len(iids)
        columns = [self.meta[iid]["symbol"] for iid in iids]
        raw_open = np.full((T, N), np.nan, dtype=np.float64)
        raw_high = np.full((T, N), np.nan, dtype=np.float64)
        raw_low = np.full((T, N), np.nan, dtype=np.float64)
        raw_close = np.full((T, N), np.nan, dtype=np.float64)
        raw_volume = np.full((T, N), np.nan, dtype=np.float64)
        raw_turnover = np.full((T, N), np.nan, dtype=np.float64)
        ca_by_sym: list[list[CorporateAction]] = [[] for _ in range(N)]
        shares_out = np.full((T, N), np.nan, dtype=np.float64)
        shares_flt = np.full((T, N), np.nan, dtype=np.float64)
        financials: dict[str, list[dict[str, Any]]] = {}
        st_rows: dict[str, list[dict[str, Any]]] = {}
        split_events_by_col: list[list[tuple[str, int, float]]] = [[] for _ in range(N)]
        ca_stats: dict[str, Any] = {"rawRows": 0}
        ca_anomalies: list[dict[str, Any]] = []
        listed_ms = []
        delisted_ms = []
        instruments = []
        for iid in iids:
            m = self.meta[iid]
            instruments.append({
                "instrumentId": iid, "column": m["symbol"], "symbol": m["symbol"],
                "displaySymbol": m["symbol"], "assetClass": m["assetClass"], "currency": m["currency"],
                "calendarId": m["calendarId"], "timezone": "Asia/Shanghai",
                "listedFrom": m.get("listedFrom"), "delistedAt": m.get("delistedAt"),
            })
            listed_ms.append(_to_ms(m.get("listedFrom")))
            delisted_ms.append(_to_ms(m.get("delistedAt")))

        print(f"[loader] reading bars/actions/shares for {N} instruments ...", flush=True)
        t0 = time.time()
        for col, iid in enumerate(iids):
            meta = self.meta[iid]
            data = _read_series(iid, ["time", "open", "high", "low", "close", "volume", "turnover"])
            if data is not None and not data.empty:
                times = data["time"].to_numpy(dtype=np.int64)
                day_idx = np.array([self.day_to_idx.get(_ns_to_day(int(t)), -1) for t in times], dtype=np.int64)
                keep = day_idx >= 0
                if keep.any():
                    rows = day_idx[keep]
                    raw_open[rows, col] = data["open"].to_numpy(dtype=np.float64)[keep]
                    raw_high[rows, col] = data["high"].to_numpy(dtype=np.float64)[keep]
                    raw_low[rows, col] = data["low"].to_numpy(dtype=np.float64)[keep]
                    raw_close[rows, col] = data["close"].to_numpy(dtype=np.float64)[keep]
                    raw_volume[rows, col] = data["volume"].to_numpy(dtype=np.float64)[keep]
                    if "turnover" in data.columns:
                        raw_turnover[rows, col] = data["turnover"].to_numpy(dtype=np.float64)[keep]
                    else:
                        raw_turnover[rows, col] = raw_close[rows, col] * raw_volume[rows, col]

            # Corporate actions -> native CorporateAction list (ms-day + session aligned).
            apath = MARKET_ROOT / "actions" / f"{iid}.json"
            if apath.is_file():
                adoc = json.loads(apath.read_text(encoding="utf-8"))
                raw_rows = adoc.get("rows") or []
                ca_stats["rawRows"] += len(raw_rows)
                acts, split_events = _parse_corporate_actions(
                    raw_rows,
                    session_ords=self.session_ords,
                    open_times_ms=self.open_times_ms,
                    symbol_idx=col,
                )
                # Explicitly guard anomalous cash dividends >= previous raw close (never silent).
                for act in acts:
                    if act.cash_dividend <= 0.0:
                        continue
                    pos = int(np.searchsorted(self.session_ords, int(act.ex_session_id), side="left"))
                    prev_close = 0.0
                    for k in range(pos - 1, -1, -1):
                        val = raw_close[k, col]
                        if math.isfinite(val) and val > 0.0:
                            prev_close = float(val)
                            break
                    if prev_close > 0.0 and act.cash_dividend >= prev_close:
                        ca_anomalies.append({
                            "iid": iid, "exDate": act.ex_date,
                            "cashDividend": float(act.cash_dividend), "prevClose": prev_close,
                        })
                        if len(ca_anomalies) <= 10:
                            print(
                                f"[loader][warn] {iid} {act.ex_date}: cash dividend {act.cash_dividend:.6g} "
                                f">= previous raw close {prev_close:.6g}; dropped cash leg, kept split={act.split_ratio:.6g}",
                                flush=True,
                            )
                        act.cash_dividend = 0.0
                ca_by_sym[col] = acts
                split_events_by_col[col] = split_events

            # Point-in-time shares (outstanding + float), split-aligned to current share basis.
            spath = MARKET_ROOT / "research" / "shares" / f"{iid}.json"
            if spath.is_file():
                sdoc = json.loads(spath.read_text(encoding="utf-8"))
                split_events = split_events_by_col[col]
                cum_split = np.ones(T, dtype=np.float64)
                for ex_day, known_ns, sp in sorted(split_events, key=lambda x: x[0]):
                    ti = self.day_to_idx.get(ex_day)
                    if ti is None:
                        ti = int(np.searchsorted(self.index_days, ex_day))
                    while ti < T and known_ns > self.close_times_ms[ti]:
                        ti += 1
                    if ti < T:
                        cum_split[ti:] *= sp
                for kind, target in (("outstanding", shares_out), ("float", shares_flt)):
                    rows_s = []
                    for r in sdoc.get("rows") or []:
                        if r.get("kind") != kind:
                            continue
                        try:
                            val = float(r["shares"])
                        except (TypeError, ValueError):
                            continue
                        known = _to_ms(r.get("knownAt"))
                        if known is None or not (math.isfinite(val) and val > 0):
                            continue
                        rep_day = _ms_to_day(_to_ms(r.get("date")) or known)
                        rows_s.append((known, rep_day, val))
                    if not rows_s:
                        continue
                    rows_s.sort(key=lambda x: x[0])
                    ka = np.array([x[0] for x in rows_s], dtype=np.int64)
                    pos = np.searchsorted(ka, self.close_times_ms, side="right") - 1
                    valid = pos >= 0
                    if not valid.any():
                        continue
                    vals = np.array([x[2] for x in rows_s], dtype=np.float64)
                    rep_idx = np.array([self.day_to_idx.get(x[1], 0) for x in rows_s], dtype=np.int64)
                    chosen_val = vals[pos[valid]]
                    chosen_rep = rep_idx[pos[valid]]
                    ti_valid = np.flatnonzero(valid)
                    adjusted = chosen_val * cum_split[ti_valid] / cum_split[chosen_rep]
                    target[ti_valid, col] = adjusted

            # Point-in-time financial rows.
            if with_financials:
                fpath = MARKET_ROOT / "research" / "financials" / f"{iid}.json"
                if fpath.is_file():
                    fdoc = json.loads(fpath.read_text(encoding="utf-8"))
                    rows_f = []
                    for r in fdoc.get("rows") or []:
                        metric = str(r.get("metric") or "")
                        if metric not in FIN_METRICS:
                            continue
                        known = _to_ms(r.get("knownAt"))
                        end = _to_ms(r.get("periodEnd"))
                        if known is None or end is None:
                            continue
                        try:
                            val = float(r["value"])
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(val):
                            continue
                        rows_f.append({
                            "metric": metric, "periodEnd": int(end),
                            "periodKind": str(r.get("periodKind") or ""),
                            "value": val, "knownAt": int(known),
                        })
                    if rows_f:
                        rows_f.sort(key=lambda x: (x["knownAt"], x["periodEnd"], x["metric"]))
                        financials[meta["symbol"]] = rows_f

            # Legacy cn-st file (named by stock code).
            st_path = MARKET_ROOT / "cn-st" / f"{meta['code']}.json"
            if not st_path.is_file():
                alt = [c for c, _s, _e in self.id_codes.get(iid, ()) if (MARKET_ROOT / "cn-st" / f"{c}.json").is_file()]
                if alt:
                    st_path = MARKET_ROOT / "cn-st" / f"{alt[0]}.json"
            if st_path.is_file():
                sdoc = json.loads(st_path.read_text(encoding="utf-8"))
                spans = sdoc.get("spans") or []
                st_intervals = sdoc.get("st") or []
                def _range_ords(items, key_from="from", key_until="until"):
                    out = []
                    for it in items:
                        a = date.fromisoformat(str(it.get(key_from))[:10]).toordinal()
                        b = it.get(key_until)
                        b_ord = date.fromisoformat(str(b)[:10]).toordinal() if b else 10**9
                        out.append((a, b_ord))
                    return out
                span_ranges = _range_ords(spans)
                st_ranges = _range_ords(st_intervals)
                if span_ranges:
                    known = np.zeros(T, dtype=bool)
                    flag = np.zeros(T, dtype=bool)
                    for a, b in span_ranges:
                        known |= (self.session_ords >= a) & (self.session_ords <= b)
                    for a, b in st_ranges:
                        flag |= (self.session_ords >= a) & (self.session_ords <= b)
                    entries = []
                    for ti in np.flatnonzero(known):
                        entries.append({
                            "date": int(self.labels_ms[ti]),
                            "isST": bool(flag[ti]),
                            "knownAt": int(self.labels_ms[ti]),
                        })
                    if entries:
                        st_rows[meta["symbol"]] = entries
            if col and col % 500 == 0:
                print(f"[loader]   {col}/{N} ({time.time() - t0:.1f}s)", flush=True)

        # Native exact mp/mv multipliers from corporate actions.
        valid = np.isfinite(raw_close) & (raw_close > 0) & np.isfinite(raw_open) & (raw_open > 0)
        session_ids = np.broadcast_to(self.session_ords[:, None], (T, N)).astype(np.int32)
        mp, mv = compute_exact_multipliers(
            self.open_times_ms * NS_PER_MS, raw_close, valid, ca_by_sym, session_ids=session_ids,
        )
        ca_stats.update({
            "instrumentsWithActions": int(sum(1 for acts in ca_by_sym if acts)),
            "actions": int(sum(len(acts) for acts in ca_by_sym)),
            "cashEvents": int(sum(1 for acts in ca_by_sym for a in acts if a.cash_dividend > 0.0)),
            "splitEvents": int(sum(1 for acts in ca_by_sym for a in acts if a.split_ratio != 1.0)),
            "mpNonOneCells": int(np.count_nonzero(mp != 1.0)),
            "mvNonOneCells": int(np.count_nonzero(mv != 1.0)),
            "cashAnomalies": len(ca_anomalies),
            "cashAnomalySamples": ca_anomalies[:5],
        })
        print(
            "[loader] corporate actions: "
            f"instruments={ca_stats['instrumentsWithActions']}/{N} actions={ca_stats['actions']} "
            f"cash={ca_stats['cashEvents']} split={ca_stats['splitEvents']} "
            f"mp!=1 cells={ca_stats['mpNonOneCells']} mv!=1 cells={ca_stats['mvNonOneCells']} "
            f"cashAnomalies={ca_stats['cashAnomalies']}",
            flush=True,
        )
        if ca_stats["instrumentsWithActions"] <= 3000:
            raise RuntimeError(f"Corporate action load regression: only {ca_stats['instrumentsWithActions']} instruments have actions.")
        if ca_stats["mpNonOneCells"] <= 0 or ca_stats["mvNonOneCells"] <= 0:
            raise RuntimeError(
                f"Corporate action multipliers not applied: mp!=1={ca_stats['mpNonOneCells']} mv!=1={ca_stats['mvNonOneCells']}"
            )

        # Industry snapshots mapped onto columns.
        print("[loader] building industry / ST frames ...", flush=True)
        S = len(self.cls_maps)
        snap_ind = np.full((S, N), None, dtype=object)
        for si, mapping in enumerate(self.cls_maps):
            known_ms = int(self.cls_known_ms[si])
            for col, iid in enumerate(iids):
                code = self._code_at(iid, known_ms * NS_PER_MS)
                label = mapping.get(code) or mapping.get(self.meta[iid]["code"])
                if label:
                    snap_ind[si, col] = label
        snap_pos = np.searchsorted(self.cls_known_ms, self.close_times_ms, side="right") - 1
        industry_arr = np.full((T, N), None, dtype=object)
        for ti in range(T):
            sp = int(snap_pos[ti])
            if sp >= 0:
                industry_arr[ti] = snap_ind[sp]
        industry = pd.DataFrame(industry_arr, index=self.dates, columns=columns)

        # Causal ST nullable boolean grid.
        st_grid = np.full((T, N), None, dtype=object)
        col_by_symbol = {c: j for j, c in enumerate(columns)}
        for symbol, entries in st_rows.items():
            j = col_by_symbol.get(symbol)
            if j is None:
                continue
            known_arr = np.array([e["knownAt"] for e in entries], dtype=np.int64)
            date_arr = np.array([e["date"] for e in entries], dtype=np.int64)
            flag_arr = np.array([e["isST"] for e in entries], dtype=bool)
            pos = np.searchsorted(known_arr, self.close_times_ms, side="right") - 1
            for ti in np.flatnonzero(pos >= 0):
                idx = int(pos[ti])
                if date_arr[idx] <= self.close_times_ms[ti]:
                    st_grid[ti, j] = bool(flag_arr[idx])
        st_df = pd.DataFrame(st_grid, index=self.dates, columns=columns).astype("boolean")

        print(f"[loader] loaded {N} instruments in {time.time() - t0:.1f}s", flush=True)
        return {
            "iids": iids, "columns": columns, "instruments": instruments,
            "labels_ms": self.labels_ms, "open_times_ms": self.open_times_ms,
            "close_times_ms": self.close_times_ms, "session_ords": self.session_ords,
            "raw_open": raw_open, "raw_high": raw_high, "raw_low": raw_low,
            "raw_close": raw_close, "raw_volume": raw_volume, "raw_turnover": raw_turnover,
            "mp": mp, "mv": mv, "ca_by_sym": ca_by_sym,
            "shares_out": shares_out, "shares_flt": shares_flt,
            "industry": industry, "financials": financials, "st": st_df,
            "listed_ms": listed_ms, "delisted_ms": delisted_ms,
            "ca_stats": ca_stats,
        }

    def member_mask(self, data: dict[str, Any], intervals: dict[str, list[tuple[int, int, int]]]) -> np.ndarray:
        T = len(data["labels_ms"])
        N = len(data["iids"])
        mask = np.zeros((T, N), dtype=bool)
        close_ns = data["close_times_ms"].astype(np.int64) * NS_PER_MS
        for col, iid in enumerate(data["iids"]):
            for r_from, r_until, r_known in intervals.get(iid, ()):
                # Market member "until" is the last included session's local midnight.
                until_ns = r_until + DAY_MS * NS_PER_MS if r_until < 10**20 else r_until
                active = (close_ns >= r_from) & (close_ns < until_ns) & (close_ns >= r_known)
                mask[:, col] |= active
        return mask


def build_signal_panel(
    loader: MarketLoader,
    data: dict[str, Any],
    col_indices: list[int],
    raw_member: np.ndarray,
    *,
    with_financials: bool = True,
    with_shares: bool = True,
) -> SignalPanel:
    idx = np.asarray(col_indices, dtype=np.int64)
    columns = [data["columns"][j] for j in col_indices]
    instruments = [copy.deepcopy(data["instruments"][j]) for j in col_indices]
    ro = data["raw_open"][:, idx]
    rh = data["raw_high"][:, idx]
    rl = data["raw_low"][:, idx]
    rc = data["raw_close"][:, idx]
    rv = data["raw_volume"][:, idx]
    rt = data["raw_turnover"][:, idx]
    mp = data["mp"][:, idx]
    mv = data["mv"][:, idx]
    fields = {
        "open": ro * mp, "high": rh * mp, "low": rl * mp, "close": rc * mp,
        "volume": np.where(mv > 0, rv / mv, rv),
        "raw_open": ro, "raw_high": rh, "raw_low": rl, "raw_close": rc, "raw_volume": rv,
        "turnover": rt, "mp": mp, "mv": mv,
    }
    dates = pd.to_datetime(loader.labels_ms, unit="ms", utc=True)
    info = {
        "timeframe": "1d", "annualization": 252,
        "instruments": instruments,
        "calendars": {"XSHG": {
            "timezone": "Asia/Shanghai", "dayStart": "00:00",
            "sessions": {day: [int(loader.open_times_ms[i]), int(loader.close_times_ms[i])]
                         for i, day in enumerate(loader.index_days)},
        }},
    }
    industry = data["industry"].iloc[:, idx].reset_index(drop=True)
    industry.index = dates
    st_df = data["st"].iloc[:, idx].reset_index(drop=True)
    st_df.index = dates
    shares = data["shares_out"][:, idx] if with_shares else None
    financials = None
    if with_financials:
        financials = {}
        for symbol in columns:
            rows = data["financials"].get(symbol)
            if rows:
                financials[symbol] = [dict(r) for r in rows]
    panel = SignalPanel(
        labels=loader.labels_ms,
        columns=columns,
        fields=fields,
        member=raw_member[:, idx],
        info=info,
        industry=industry,
        shares=shares,
        financials=financials,
        st=st_df,
        open_times=loader.open_times_ms,
        close_times=loader.close_times_ms,
        adjustment="raw",
        listed_ms=[data["listed_ms"][j] for j in col_indices],
        delisted_ms=[data["delisted_ms"][j] for j in col_indices],
    )
    panel.corporate_actions = {}
    return panel


# ── signal construction ─────────────────────────────────────────────────────────────────────────

def pool_eligibility(panel: SignalPanel, hard: dict[str, Any] | None) -> np.ndarray:
    elig, _reasons = panel.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)
    if hard is not None:
        elig = elig & np.asarray(hard["keep"], dtype=bool)
    return elig


def _market_cap(panel: SignalPanel) -> pd.DataFrame:
    raw_close = panel.fields["raw_close"]
    shares = panel.shares if panel.shares is not None else np.full(panel.shape, np.nan)
    with np.errstate(invalid="ignore"):
        cap = np.where((raw_close > 0) & (shares > 0), raw_close * shares, np.nan)
    return pd.DataFrame(cap, index=panel.dates, columns=panel.columns)


def neutralized_factors(panel: SignalPanel, factors: dict[str, pd.DataFrame], mode: str, member: np.ndarray) -> dict[str, pd.DataFrame]:
    """Apply pre-registered N1 (industry+size) or N2 (size + 0.25 industry tilt) to every factor."""
    cap = _market_cap(panel)
    strength = factors["F_IND_MOM"]
    out: dict[str, pd.DataFrame] = {}
    for name, raw in factors.items():
        if mode == "N1":
            out[name] = LIB.apply_neutralization(raw, "N1", industry=panel.industry, size=cap, member=member)
        elif mode == "N2":
            out[name] = LIB.apply_neutralization(
                raw, "N2", industry=panel.industry, size=cap, industry_strength=strength,
                tilt_weight=0.25, member=member,
            )
        else:
            raise ValueError(mode)
    return out


def neutralized_factors_no_size(panel: SignalPanel, factors: dict[str, pd.DataFrame], member: np.ndarray) -> dict[str, pd.DataFrame]:
    """C6 (ALL.SH, no shares): industry tilt 0.25 over pure cross-sectional z-scores."""
    strength = LIB.cs_z(factors["F_IND_MOM"], member=member)
    out: dict[str, pd.DataFrame] = {}
    for name, raw in factors.items():
        if name == "F_IND_MOM":
            out[name] = strength
        else:
            base = LIB.cs_z(raw, member=member)
            out[name] = 0.75 * base + 0.25 * strength
    return out


def generate_mf_signal(
    panel: SignalPanel,
    factors: dict[str, pd.DataFrame],
    eligible: np.ndarray,
    *,
    mode: str,
) -> dict[str, Any]:
    """C1/C2/C6 Quant native multi_factor with pre-registered rolling ICIR settings."""
    fwd, decisions, settlement = panel.forward_returns(holding=10, delay=1, return_clock="next_open_to_next_open")
    if mode == "N2":
        upstream = neutralized_factors(panel, factors, "N2", eligible)
        pre_scale = "none"
    elif mode == "N1":
        upstream = neutralized_factors(panel, factors, "N1", eligible)
        pre_scale = "zscore"
    elif mode == "NO_SIZE":
        upstream = neutralized_factors_no_size(panel, factors, eligible)
        pre_scale = "none"
    else:
        raise ValueError(mode)
    arrays = {name: df.to_numpy(dtype=np.float64) for name, df in upstream.items()}
    gen = generate_multi_factor(
        panel,
        arrays,
        fwd,
        eligible,
        delay=1,
        holding=10,
        return_clock="next_open_to_next_open",
        settlement_times=settlement,
        weighting="rolling_icir",
        window=120,
        min_valid_days=40,
        negative_ic="clip_zero",
        min_coverage=0.5,
        pre_extremes="none",
        pre_scale=pre_scale,
        pre_neutralize="none",
        post_scale="none",
    )
    return {
        "signal": gen["signal"], "forward": fwd, "decisions": decisions, "settlement": settlement,
        "generator": gen, "eligible": eligible, "upstream": arrays,
    }


def _rank_zscore_target(fwd: np.ndarray, eligible: np.ndarray) -> np.ndarray:
    """C4 target: cross-sectional rank z-score of forward returns over eligible names each bar."""
    out = np.full(fwd.shape, np.nan, dtype=np.float64)
    for t in range(fwd.shape[0]):
        row = fwd[t]
        mask = eligible[t] & np.isfinite(row)
        n = int(mask.sum())
        if n < 3:
            continue
        vals = row[mask]
        order = np.argsort(np.argsort(vals))
        ranks = order.astype(np.float64) / max(n - 1, 1)
        mu, sd = float(ranks.mean()), float(ranks.std(ddof=1))
        if sd <= 0:
            continue
        out[t, mask] = (ranks - mu) / sd
    return out


def generate_ml_signal(
    panel: SignalPanel,
    factors: dict[str, pd.DataFrame],
    eligible: np.ndarray,
    *,
    rank_target: bool,
) -> dict[str, Any]:
    fwd, decisions, settlement = panel.forward_returns(holding=10, delay=1, return_clock="next_open_to_next_open")
    target = _rank_zscore_target(fwd, eligible) if rank_target else fwd
    features = {name: df.to_numpy(dtype=np.float64) for name, df in factors.items()}
    hyperparams = {
        "max_depth": 3, "num_leaves": 7, "min_child_samples": 80,
        "colsample_bytree": 0.7, "subsample": 0.8, "reg_lambda": 5.0,
        "learning_rate": 0.03, "n_estimators": 100, "n_jobs": 4,
    }
    gen = generate_tabular_ml(
        panel, target, decisions, settlement, eligible,
        algorithm="lightgbm", feature_set="none", library_features=features,
        train_bars=500, val_bars=60, test_bars=60, expanding=False,
        hyperparams=hyperparams, seed=42,
    )
    return {
        "signal": gen["signal"], "ridge_signal": gen["baselineSignal"],
        "forward": fwd, "decisions": decisions, "settlement": settlement,
        "generator": gen, "eligible": eligible, "features": features,
    }


# ── strategy / engine ───────────────────────────────────────────────────────────────────────────

class BufferedSignalStrategy:
    """Pre-registered buffered Top-N strategy reading Quant native ctx.signals snapshots."""

    def __init__(self, *, top_n: int = 20, buffer: int = 30, rebalance_every: int = 10,
                 invest: float = 0.95, use_exposure: bool = False) -> None:
        self.top_n = int(top_n)
        self.buffer = int(buffer)
        self.rebalance_every = int(rebalance_every)
        self.invest = float(invest)
        self.use_exposure = bool(use_exposure)
        self._last_rebalance: int | None = None
        self._last_exposure: float | None = None
        self._chosen: list[str] = []

    def on_start(self, ctx) -> None:
        self._last_rebalance = None
        self._last_exposure = None
        self._chosen = []

    def _exposure(self, ctx) -> float:
        if not self.use_exposure:
            return self.invest
        exp = ctx.signals.cross_section("exposure")
        if not exp:
            return self.invest
        vals = [v for v in exp.values() if math.isfinite(v)]
        return float(vals[0]) if vals else self.invest

    def _apply(self, ctx, exposure: float) -> None:
        if not self._chosen:
            return
        weight = exposure / len(self._chosen)
        targets = {sym: weight for sym in self._chosen}
        ctx.broker.rebalance_weights(targets, tag="rebalance", close_missing=True)

    def on_bars(self, ctx, bars) -> None:
        if getattr(ctx._engine, "_warmup_mode", False):
            return
        t = int(ctx.bar_index)
        exposure = self._exposure(ctx)
        due = self._last_rebalance is None or (t - self._last_rebalance) >= self.rebalance_every
        if due:
            scores = ctx.signals.cross_section("signal")
            if not scores:
                return
            ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
            ranked_syms = [sym for sym, _ in ranked]
            held = {sym for sym in ctx.portfolio.positions() if ctx.portfolio.position_qty(sym) > 0.0} \
                if hasattr(ctx.portfolio, "positions") else {
                    sym for sym in ranked_syms if ctx.portfolio.position_qty(sym) > 0.0
                }
            # Fixed top_n slots: retain held names inside Top (top_n + buffer),
            # capped at top_n in current rank order, then fill empty slots in rank order.
            band = ranked_syms[: self.top_n + max(self.buffer, 0)]
            chosen: list[str] = []
            for sym in band:
                if sym in held:
                    chosen.append(sym)
                    if len(chosen) >= self.top_n:
                        break
            chosen_set = set(chosen)
            if len(chosen) < self.top_n:
                for sym in ranked_syms:
                    if sym in chosen_set:
                        continue
                    chosen.append(sym)
                    chosen_set.add(sym)
                    if len(chosen) >= self.top_n:
                        break
            if not chosen:
                return
            self._chosen = chosen
            self._last_rebalance = t
            self._last_exposure = exposure
            self._apply(ctx, exposure)
        elif self.use_exposure and self._last_exposure is not None and abs(exposure - self._last_exposure) > 1e-9:
            self._last_exposure = exposure
            self._apply(ctx, exposure)


def _limit_arrays(loader: MarketLoader, data: dict[str, Any], col_indices: list[int],
                  st_df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    idx = np.asarray(col_indices, dtype=np.int64)
    rc = data["raw_close"][:, idx]
    rh = data["raw_high"][:, idx]
    rl = data["raw_low"][:, idx]
    T, N = rc.shape
    prev = np.full_like(rc, np.nan)
    prev[1:] = rc[:-1]
    valid = np.isfinite(rc) & (rc > 0)
    prior_count = np.zeros_like(rc)
    prior_count[1:] = np.cumsum(valid, axis=0)[:-1]
    st_bool = st_df.fillna(False).to_numpy(dtype=bool)
    lower = np.full((T, N), np.nan, dtype=np.float64)
    upper = np.full((T, N), np.nan, dtype=np.float64)
    chi_next_20 = date(2020, 8, 24).toordinal()
    main_reg = date(2023, 4, 10).toordinal()
    st_10 = date(2026, 7, 6).toordinal()
    for j, orig_j in enumerate(col_indices):
        code = data["columns"][orig_j]
        number, _, exchange = code.upper().partition(".")
        pct = np.full(T, 0.10, dtype=np.float64)
        unlimited = np.zeros(T, dtype=bool)
        if exchange == "SH" and number.startswith(("688", "689")):
            pct[:] = 0.20
            unlimited |= prior_count[:, j] < 5
        elif exchange == "SZ" and number.startswith(("300", "301")):
            pct[loader.session_ords < chi_next_20] = np.where(
                st_bool[loader.session_ords < chi_next_20, j], 0.05, 0.10)
            pct[loader.session_ords >= chi_next_20] = 0.20
            unlimited |= (loader.session_ords >= chi_next_20) & (prior_count[:, j] < 5)
        else:
            st_eff = st_bool[:, j]
            pct[st_eff & (loader.session_ords < st_10)] = 0.05
            pct[st_eff & (loader.session_ords >= st_10)] = 0.10
            unlimited |= prior_count[:, j] == 0
            unlimited |= (loader.session_ords >= main_reg) & (prior_count[:, j] < 5)
        with np.errstate(invalid="ignore"):
            lo = np.floor(prev[:, j] * (1.0 - pct) * 100.0 + 0.5) / 100.0
            hi = np.floor(prev[:, j] * (1.0 + pct) * 100.0 + 0.5) / 100.0
        good = np.isfinite(prev[:, j]) & (prev[:, j] > 0) & ~unlimited
        bad_range = np.isfinite(rh[:, j]) & np.isfinite(rl[:, j]) & ((rh[:, j] > hi + 1e-9) | (rl[:, j] < lo - 1e-9))
        good &= ~bad_range
        lower[:, j] = np.where(good, lo, np.nan)
        upper[:, j] = np.where(good, hi, np.nan)
    return lower, upper


def build_md_for_panel(
    loader: MarketLoader, data: dict[str, Any], col_indices: list[int], panel: SignalPanel,
    signals: dict[str, np.ndarray] | None = None,
) -> tuple[Any, EngineConfig, list[InstrumentSpec], dict[int, str]]:
    idx = np.asarray(col_indices, dtype=np.int64)
    columns = [data["columns"][j] for j in col_indices]
    specs: list[InstrumentSpec] = []
    for k, orig_j in enumerate(col_indices):
        code = columns[k]
        number, _, exchange = code.upper().partition(".")
        is_star = exchange == "SH" and number.startswith(("688", "689"))
        delisted_ms = data["delisted_ms"][orig_j]
        specs.append(InstrumentSpec(
            symbol=code, instrument_id=data["iids"][orig_j], market="CN", asset_class="equity",
            currency="CNY", timezone="Asia/Shanghai", calendar_id="XSHG",
            min_qty=200.0 if is_star else 100.0, qty_step=1.0 if is_star else 100.0,
            odd_lot_sell_only=True, odd_lot_sell_all=True, price_tick=0.01,
            commission_rate=COMMISSION_RATE, commission_min=COMMISSION_MIN,
            slippage_bps=SLIPPAGE_BPS, half_spread_bps=0.0,
            stamp_duty_enabled=True, tax_currency="CNY",
            tax_schedule=(("2008-09-19", "2023-08-27", 0.0, 0.001), ("2023-08-28", None, 0.0, 0.0005)),
            delisted_at_ns=int(delisted_ms) * NS_PER_MS if delisted_ms is not None else None,
            sector=str(panel.industry.iloc[-1, k]) if panel.industry is not None else "Unknown",
        ))
    ca_by_sym: list[list[CorporateAction]] = []
    for new_j, orig_j in enumerate(col_indices):
        acts = []
        for a in data["ca_by_sym"][orig_j]:
            acts.append(CorporateAction(
                symbol_idx=new_j, ex_date=a.ex_date, ex_session_id=a.ex_session_id,
                ex_time_ns=a.ex_time_ns, split_ratio=a.split_ratio,
                cash_dividend=a.cash_dividend, dividend_factor=a.dividend_factor, source=a.source,
            ))
        ca_by_sym.append(acts)
    lower, upper = _limit_arrays(loader, data, col_indices, data["st"].iloc[:, idx])
    open_ns = loader.open_times_ms.astype(np.int64) * NS_PER_MS
    close_ns = loader.close_times_ms.astype(np.int64) * NS_PER_MS
    sig_dict: dict[str, dict[str, Any]] = {}
    for name, arr in (signals or {}).items():
        vals = np.asarray(arr, dtype=np.float64)
        if vals.ndim == 1:
            vals = np.broadcast_to(vals[:, None], (len(loader.labels_ms), len(col_indices))).copy()
        sig_dict[name] = {"times_ns": close_ns.copy(), "values": {"value": vals}}
    md = build_market_data(
        specs=specs, open_times_ns=open_ns, close_times_ns=close_ns,
        raw_open=data["raw_open"][:, idx], raw_high=data["raw_high"][:, idx],
        raw_low=data["raw_low"][:, idx], raw_close=data["raw_close"][:, idx],
        raw_volume=data["raw_volume"][:, idx], raw_turnover=data["raw_turnover"][:, idx],
        mp=data["mp"][:, idx], mv=data["mv"][:, idx],
        lower_limit=lower, upper_limit=upper, corporate_actions=ca_by_sym,
        session_calendar=[int(x) for x in loader.session_ords],
        signals=sig_dict,
    )
    md.known_times_ns = close_ns
    cfg = EngineConfig(
        initial_capital=1_000_000.0, currency="CNY", fill_mode="nextOpen", shorting="off",
        max_position=1.0, annualization=252, risk_free_per_day=0.0,
    )
    open_ms_to_day = {int(ms): day for ms, day in zip(loader.open_times_ms, loader.index_days, strict=True)}
    return md, cfg, specs, open_ms_to_day


# ── benchmarks / metrics ────────────────────────────────────────────────────────────────────────

def all_liquidity_eligibility(loader: MarketLoader, data: dict[str, Any], member: np.ndarray) -> np.ndarray:
    """Pre-registered ALL.SH liquidity-pool eligibility (no shares/financials dependency)."""
    T, N = member.shape
    rc = data["raw_close"]
    rv = data["raw_volume"]
    rt = data["raw_turnover"]
    mp = data["mp"]
    amount = np.where(np.isfinite(rt) & (rt > 0), rt, rc * rv)
    print("[loader] ALL.SH liquidity filter (20d median amount) ...", flush=True)
    med = pd.DataFrame(amount).rolling(20, min_periods=10).median().to_numpy(dtype=np.float64)
    valid_close = np.isfinite(rc) & (rc > 0)
    prior_count = np.zeros((T, N), dtype=np.int32)
    prior_count[1:] = np.cumsum(valid_close, axis=0)[:-1]
    base = member & valid_close & np.isfinite(rv) & (rv > 0) & (prior_count >= 120) & np.isfinite(med) & (med > 0)
    # Bottom 40% 20-day median amount each day.
    for t in range(T):
        cand = np.flatnonzero(base[t])
        if len(cand) > 20:
            cutoff = float(np.quantile(med[t, cand], 0.40))
            base[t, cand[med[t, cand] < cutoff]] = False
    # ST exclusion: cn-st when known, otherwise low-price (<2) + 5% limit proxy.
    st = data["st"]
    st_bool = st.fillna(False).to_numpy(dtype=bool)
    st_known = st.notna().to_numpy(dtype=bool)
    bwd = rc * mp
    ret = np.zeros((T, N), dtype=np.float64)
    ret[1:] = np.where((bwd[1:] > 0) & (bwd[:-1] > 0), bwd[1:] / bwd[:-1] - 1.0, 0.0)
    near5 = np.zeros((T, N), dtype=bool)
    near5[1:] = (np.abs(ret[1:]) >= 0.047) & (np.abs(ret[1:]) <= 0.053)
    cs = np.cumsum(near5, axis=0)
    win = cs.copy()
    win[20:] = cs[20:] - cs[:-20]
    proxy5 = win >= 3
    low_price = valid_close & (rc < 2.0)
    proxy = low_price | proxy5
    st_exclude = np.where(st_known, st_bool, proxy)
    base &= ~st_exclude
    return base


def benchmark_daily_returns(
    loader: MarketLoader, data: dict[str, Any], panel: SignalPanel, pool_mask: np.ndarray,
    index_symbol: str = "000906.SH",
) -> tuple[pd.Series, pd.Series]:
    """Same-pool equal-weight daily returns (gross) and the requested index's daily returns."""
    # Use the panel's adjusted close (total-return coordinates) for pool returns.
    close = panel.fields["close"]
    ret = np.full(panel.shape, np.nan, dtype=np.float64)
    ret[1:] = np.where((close[1:] > 0) & (close[:-1] > 0), close[1:] / close[:-1] - 1.0, np.nan)
    pool = np.asarray(pool_mask, dtype=bool) & np.isfinite(ret)
    counts = pool.sum(axis=1)
    sums = np.where(pool, ret, 0.0).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        ew = np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)
    days = loader.index_days
    ew_series = pd.Series(ew, index=days, dtype=np.float64)
    idx_series = index_daily_series(loader, index_symbol)
    return ew_series, idx_series


def index_daily_series(loader: MarketLoader, symbol: str) -> pd.Series:
    days = loader.index_days
    close = np.array([loader.index_close[symbol].get(d, np.nan) for d in days], dtype=np.float64)
    ret = np.full(len(days), np.nan, dtype=np.float64)
    ret[1:] = np.where((close[1:] > 0) & (close[:-1] > 0), close[1:] / close[:-1] - 1.0, np.nan)
    return pd.Series(ret, index=days, dtype=np.float64)


def run_daily_series(res: Any, open_ms_to_day: dict[int, str]) -> tuple[list[str], np.ndarray]:
    times = np.asarray(res.daily_times_ns, dtype=np.int64) // NS_PER_MS
    days = [open_ms_to_day[int(t)] for t in times]
    eq = np.asarray(res.daily_equity, dtype=np.float64)
    rets = np.where(eq[:-1] > 0, eq[1:] / eq[:-1] - 1.0, 0.0)
    return days, rets


def _max_drawdown(rets: np.ndarray) -> float:
    eq = np.cumprod(1.0 + np.asarray(rets, dtype=np.float64))
    peak = np.maximum.accumulate(np.concatenate(([1.0], eq)))
    dd = np.concatenate(([1.0], eq)) / peak - 1.0
    return float(dd.min()) if len(dd) else 0.0


def perf_metrics(rets: np.ndarray, *, risk_free: float = 0.0) -> dict[str, float]:
    rets = np.asarray(rets, dtype=np.float64)
    n = len(rets)
    if n == 0:
        return {}
    eq = np.cumprod(1.0 + rets)
    years = n / 252.0
    cagr = float(eq[-1] ** (1.0 / years) - 1.0) if eq[-1] > 0 else -1.0
    sd = float(np.std(rets, ddof=1)) if n > 1 else 0.0
    vol = sd * math.sqrt(252.0)
    mean = float(np.mean(rets))
    sharpe = (mean - risk_free / 252.0) / sd * math.sqrt(252.0) if sd > 1e-12 else 0.0
    excess = rets - risk_free / 252.0
    downside = excess[excess < 0]
    dsd = float(np.sqrt(np.mean(downside ** 2))) if len(downside) else 0.0
    sortino = float(np.mean(excess) / dsd * math.sqrt(252.0)) if dsd > 1e-12 else 0.0
    mdd = _max_drawdown(rets)
    calmar = float(cagr / abs(mdd)) if mdd < -1e-12 else 0.0
    return {
        "cagr": cagr, "volatility": vol, "sharpe0": float(sharpe), "sortino": sortino,
        "maxDrawdown": mdd, "calmar": calmar,
        "sharpe2": perf_metrics_sharpe(rets, 0.02),
    }


def perf_metrics_sharpe(rets: np.ndarray, rf: float) -> float:
    rets = np.asarray(rets, dtype=np.float64)
    sd = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    if sd <= 1e-12:
        return 0.0
    return float((np.mean(rets) - rf / 252.0) / sd * math.sqrt(252.0))


def evaluate_result(
    loader: MarketLoader, res: Any, open_ms_to_day: dict[int, str],
    ew_series: pd.Series, idx_series: pd.Series, symbols: list[str], *, oos_start: str = OOS_START,
) -> dict[str, Any]:
    days, rets = run_daily_series(res, open_ms_to_day)
    oos_mask = np.array([d >= oos_start for d in days])
    days = [d for d, keep in zip(days, oos_mask, strict=True) if keep]
    rets = rets[oos_mask]
    base = perf_metrics(rets, risk_free=0.0)
    ew = ew_series.reindex(days).fillna(0.0).to_numpy(dtype=np.float64)
    idx = idx_series.reindex(days).fillna(0.0).to_numpy(dtype=np.float64)
    ew_m = perf_metrics(ew, risk_free=0.0)
    idx_m = perf_metrics(idx, risk_free=0.0)
    n = len(rets)
    years = n / 252.0
    initial = float(res.initial_capital)
    final = float(res.final_equity)
    total_costs = float((res.costs or {}).get("total") or 0.0)
    gross_final = final + total_costs
    gross_cagr = float((gross_final / initial) ** (1.0 / years) - 1.0) if gross_final > 0 and years > 0 else -1.0
    orders = list(getattr(res, "orders", []) or [])
    limit_rejects = [o for o in orders if o.status == OrderStatus.REJECTED and o.reason in ("limit_up", "limit_down")]
    limit_up = sum(1 for o in limit_rejects if o.reason == "limit_up")
    limit_down = sum(1 for o in limit_rejects if o.reason == "limit_down")
    stats = dict(getattr(res, "stats", {}) or {})
    gross_exp = getattr(res, "gross_exposure", None)
    mean_gross = float(np.nanmean(np.asarray(gross_exp, dtype=np.float64))) if gross_exp is not None and len(gross_exp) else None
    holdings = getattr(res, "holdings_daily", None)
    avg_holdings = float(np.mean((np.asarray(holdings) > 1e-9).sum(axis=1))) if holdings is not None and len(holdings) else 0.0
    metrics = {
        **base,
        "grossCagr": gross_cagr,
        "meanGrossExposure": mean_gross,
        "avgHoldings": avg_holdings,
        "excessEw": float(base["cagr"] - ew_m["cagr"]),
        "excessIdx": float(base["cagr"] - idx_m["cagr"]),
        "ewCagr": float(ew_m["cagr"]),
        "idxCagr": float(idx_m["cagr"]),
        "turnover": float(stats.get("turnover") or 0.0),
        "costsTotal": total_costs,
        "costsAYear": float(stats.get("costsAYear") or 0.0),
        "trades": int(stats.get("trades") or 0),
        "orders": len(orders),
        "limitRejects": len(limit_rejects),
        "limitRejectRatio": (len(limit_rejects) / len(orders)) if orders else 0.0,
        "limitUpRejects": limit_up,
        "limitDownRejects": limit_down,
        "bankrupt": bool(getattr(res, "bankrupt", False)),
        "finalEquity": final,
        "initialCapital": initial,
        "days": n,
    }
    # yearly breakdown
    years_out: dict[str, Any] = {}
    for year in range(2021, 2027):
        y = str(year)
        mask = np.array([d.startswith(y) for d in days])
        if not mask.any():
            continue
        r_y = rets[mask]
        ew_y = ew[mask]
        idx_y = idx[mask]
        sr = float(np.prod(1.0 + r_y) - 1.0)
        er = float(np.prod(1.0 + ew_y) - 1.0)
        ir = float(np.prod(1.0 + idx_y) - 1.0)
        years_out[y] = {
            "strategyNet": sr, "poolEw": er, "index": ir,
            "excessEw": sr - er, "excessIdx": sr - ir,
            "maxDrawdown": _max_drawdown(r_y),
        }
    metrics["yearly"] = years_out
    metrics["yearsBeatEw"] = sum(1 for v in years_out.values() if v["excessEw"] > 0)
    metrics["yearsBeatIdx"] = sum(1 for v in years_out.values() if v["excessIdx"] > 0)
    metrics["yearsBeatBoth"] = sum(1 for v in years_out.values() if v["excessEw"] > 0 and v["excessIdx"] > 0)
    metrics["dailyReturns"] = {d: float(r) for d, r in zip(days, rets, strict=True)}
    metrics["dailyEw"] = {d: float(r) for d, r in zip(days, ew, strict=True)}
    metrics["dailyIdx"] = {d: float(r) for d, r in zip(days, idx, strict=True)}
    metrics["monthlyHoldings"] = monthly_holdings(res, open_ms_to_day, symbols, oos_start)
    return metrics


def monthly_holdings(res: Any, open_ms_to_day: dict[int, str], symbols: list[str], oos_start: str) -> dict[str, list[str]]:
    holdings = getattr(res, "holdings_daily", None)
    if holdings is None:
        return {}
    holdings = np.asarray(holdings, dtype=np.float64)
    times = np.asarray(res.daily_times_ns, dtype=np.int64) // NS_PER_MS
    days = [open_ms_to_day[int(t)] for t in times]
    if not symbols:
        return {}
    out: dict[str, list[str]] = {}
    for i, day in enumerate(days):
        if day < oos_start:
            continue
        out[day] = [symbols[j] for j in np.flatnonzero(holdings[i] > 1e-9)]
    # keep last trading day of each month
    last_by_month: dict[str, str] = {}
    for day in out:
        last_by_month[day[:7]] = day
    return {day: sorted(out[day]) for day in last_by_month.values()}


def baseline_score(panel: SignalPanel, kind: str, member: np.ndarray, shares_flt: np.ndarray) -> np.ndarray:
    close = panel.fields["close"]
    if kind == "lowvol":
        ret = np.full_like(close, np.nan)
        ret[1:] = np.where((close[1:] > 0) & (close[:-1] > 0), close[1:] / close[:-1] - 1.0, np.nan)
        raw = pd.DataFrame(ret, index=panel.dates, columns=panel.columns).rolling(250, min_periods=250).std(ddof=1)
        direction = -1.0
    elif kind == "turnover":
        raw_vol = panel.fields["raw_volume"]
        active = np.where((raw_vol > 0) & (panel.fields["raw_close"] > 0) & (shares_flt > 0), raw_vol, np.nan)
        with np.errstate(divide="ignore", invalid="ignore"):
            turn = active / shares_flt
        mean_turn = pd.DataFrame(turn, index=panel.dates, columns=panel.columns).rolling(20, min_periods=10).mean()
        with np.errstate(divide="ignore", invalid="ignore"):
            raw = pd.DataFrame(np.where(mean_turn.to_numpy() > 0, np.log(mean_turn.to_numpy()), np.nan),
                               index=panel.dates, columns=panel.columns)
        direction = -1.0
    elif kind == "high":
        mx = pd.DataFrame(close, index=panel.dates, columns=panel.columns).rolling(250, min_periods=250).max().to_numpy()
        with np.errstate(divide="ignore", invalid="ignore"):
            raw = pd.DataFrame(np.where(mx > 0, close / mx - 1.0, np.nan), index=panel.dates, columns=panel.columns)
        direction = 1.0
    else:
        raise ValueError(kind)
    arr = preprocess_cross_section(
        raw.to_numpy(dtype=np.float64), member, extremes="mad3", scale="zscore",
        neutralize_mode="none", panel=panel,
    )
    frame = pd.DataFrame(arr, index=panel.dates, columns=panel.columns)
    cap = _market_cap(panel)
    resid = LIB.neutralize_n1(frame, panel.industry, cap, member=member)
    out = resid.to_numpy(dtype=np.float64) * direction
    out[~member] = np.nan
    return out


def risk_control_exposure(loader: MarketLoader, panel: SignalPanel, pool_mask: np.ndarray) -> np.ndarray:
    """C5 pre-registered two-regime exposure from 000906.SH SMA and pool breadth."""
    idx = np.array([loader.index_close["000906.SH"].get(d, np.nan) for d in loader.index_days], dtype=np.float64)
    sma60 = pd.Series(idx).rolling(60, min_periods=60).mean().to_numpy()
    sma120 = pd.Series(idx).rolling(120, min_periods=120).mean().to_numpy()
    close = panel.fields["close"]
    sma60_stock = pd.DataFrame(close, index=panel.dates, columns=panel.columns).rolling(60, min_periods=60).mean().to_numpy()
    above = (close > sma60_stock) & np.asarray(pool_mask, dtype=bool) & np.isfinite(close) & np.isfinite(sma60_stock)
    valid = np.asarray(pool_mask, dtype=bool) & np.isfinite(close) & np.isfinite(sma60_stock)
    counts = valid.sum(axis=1)
    breadth = np.where(counts > 0, above.sum(axis=1) / np.maximum(counts, 1), np.nan)
    exposure = np.full(len(loader.index_days), 0.95, dtype=np.float64)
    state = 0.95
    for t in range(len(loader.index_days)):
        if not (math.isfinite(idx[t]) and math.isfinite(sma120[t]) and math.isfinite(sma60[t]) and math.isfinite(breadth[t])):
            exposure[t] = state
            continue
        if idx[t] < sma120[t] and breadth[t] < 0.35:
            state = 0.40
        elif idx[t] > sma60[t] or breadth[t] > 0.50:
            state = 0.95
        exposure[t] = state
    return exposure


def attach_signals(md: Any, close_ns: np.ndarray, signals: dict[str, np.ndarray]) -> None:
    tables: dict[str, dict[str, Any]] = {}
    for name, arr in signals.items():
        vals = np.asarray(arr, dtype=np.float64)
        if vals.ndim == 1:
            vals = np.broadcast_to(vals[:, None], (md.n_bars, md.n_symbols)).copy()
        tables[name] = {"times_ns": np.asarray(close_ns, dtype=np.int64).copy(), "values": {"value": vals}}
    for table in tables.values():
        table["available"] = {
            key: np.where(np.isfinite(values), table["times_ns"][:, None], 0)
            for key, values in table["values"].items()
        }
    md.signals = tables


def _strip_metrics(m: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in m.items() if k not in ("dailyReturns", "dailyEw", "dailyIdx", "monthlyHoldings")}


def _overlap_matrix(metrics_by_name: dict[str, dict[str, Any]]) -> dict[str, dict[str, float]]:
    names = list(metrics_by_name)
    out = {a: {} for a in names}
    for a in names:
        ma = metrics_by_name[a].get("monthlyHoldings") or {}
        for b in names:
            mb = metrics_by_name[b].get("monthlyHoldings") or {}
            common = sorted(set(ma) & set(mb))
            if not common:
                out[a][b] = 0.0
                continue
            vals = []
            for month in common:
                sa, sb = set(ma[month]), set(mb[month])
                denom = max(len(sa), len(sb), 1)
                vals.append(len(sa & sb) / denom)
            out[a][b] = float(np.mean(vals)) if vals else 0.0
    return out


def _corr_matrix(metrics_by_name: dict[str, dict[str, Any]]) -> dict[str, dict[str, float]]:
    names = list(metrics_by_name)
    excess = {}
    for name, m in metrics_by_name.items():
        ret = m.get("dailyReturns") or {}
        ew = m.get("dailyEw") or {}
        excess[name] = pd.Series({d: ret[d] - ew.get(d, 0.0) for d in ret}, dtype=np.float64)
    out = {a: {} for a in names}
    for a in names:
        for b in names:
            df = pd.concat([excess[a], excess[b]], axis=1, join="inner").dropna()
            if len(df) < 10 or df.iloc[:, 0].std() == 0 or df.iloc[:, 1].std() == 0:
                out[a][b] = 0.0
            else:
                out[a][b] = float(df.iloc[:, 0].corr(df.iloc[:, 1]))
    return out


def _yearly_table(yearly: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"year": y, **yearly[y]} for y in sorted(yearly)]


def _top20_latest(
    loader: MarketLoader, data: dict[str, Any], panel: SignalPanel, signal: np.ndarray,
    eligible: np.ndarray, col_indices: list[int],
) -> list[dict[str, Any]]:
    row = np.asarray(signal[-1], dtype=np.float64)
    ok = np.asarray(eligible[-1], dtype=bool) & np.isfinite(row)
    idx = np.flatnonzero(ok)
    if len(idx) == 0:
        return []
    order = idx[np.lexsort((np.array([data["columns"][col_indices[j]] for j in idx]), -row[idx]))]
    out = []
    for rank, j in enumerate(order[:20], start=1):
        orig_j = col_indices[int(j)]
        iid = data["iids"][orig_j]
        meta = loader.meta[iid]
        out.append({
            "rank": rank, "symbol": meta["symbol"], "instrumentId": iid,
            "name": meta["name"], "score": float(row[int(j)]),
            "industry": str(panel.industry.iloc[-1, int(j)]) if panel.industry is not None else None,
        })
    return out


def _cache_dir(out_dir: Path) -> Path:
    path = out_dir / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_pickle(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            return pickle.load(fh)
    except Exception as exc:  # noqa: BLE001
        print(f"[cache] ignoring unreadable cache {path.name}: {exc}", flush=True)
        return None


def _save_pickle(path: Path, value: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as fh:
        pickle.dump(value, fh, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, path)


PHASES = ("all", "main", "wf", "g07", "ridge", "assemble")
_WF_ALIASES = {
    "#8": "BASE8", "8": "BASE8", "LOWVOL": "BASE8", "BASE8": "BASE8",
    "S3": "BASE_S3", "BASE_S3": "BASE_S3",
    "S7": "BASE_S7", "BASE_S7": "BASE_S7",
}
_WF_ORDER = ("C1", "C2", "C3", "C4", "C5", "C6", "BASE8", "BASE_S3", "BASE_S7")
_LOOKAHEAD_NAMES = ("C1", "C2", "C3", "C4", "C5", "C6")


def _resolve_wf_only(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper().replace("-", "_")
    resolved = _WF_ALIASES.get(text, text)
    if resolved not in _WF_ORDER:
        raise ValueError(f"Unknown --wf-only strategy {value!r}; expected one of {', '.join(_WF_ORDER)}.")
    return resolved


def _lookahead_code(name: str) -> str:
    """Full candidate pipeline code for check_signal_lookahead (same functions as the study)."""
    if name in ("C1", "C2", "C5"):
        mode = "N1" if name == "C2" else "N2"
        base = f'''def compute(data):
    import math
    import numpy as np
    import pandas as pd
    from scripts import quant_multifactor_lib as LIB
    from scripts.quant_multifactor_study import generate_mf_signal, pool_eligibility
    panel = data._panel
    bundle = LIB.compute_factor_bundle(panel)
    elig = pool_eligibility(panel, bundle["hardFilter"])
    signal = generate_mf_signal(panel, bundle["factors"], elig, mode="{mode}")["signal"]
'''
        if name != "C5":
            return base + "    return signal\n"
        return base + '''    from scripts.quant_multifactor_study import MarketLoader
    loader = MarketLoader()
    days = [str(d.date()) for d in panel.dates]
    idx = np.array([loader.index_close["000906.SH"].get(d, np.nan) for d in days], dtype=np.float64)
    sma60 = pd.Series(idx).rolling(60, min_periods=60).mean().to_numpy()
    sma120 = pd.Series(idx).rolling(120, min_periods=120).mean().to_numpy()
    close = panel.fields["close"]
    sma60_stock = pd.DataFrame(close, index=panel.dates, columns=panel.columns).rolling(60, min_periods=60).mean().to_numpy()
    pool_mask = panel.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)[0]
    above = (close > sma60_stock) & pool_mask & np.isfinite(close) & np.isfinite(sma60_stock)
    valid = pool_mask & np.isfinite(close) & np.isfinite(sma60_stock)
    counts = valid.sum(axis=1)
    breadth = np.where(counts > 0, above.sum(axis=1) / np.maximum(counts, 1), np.nan)
    exposure = np.full(len(days), 0.95, dtype=np.float64)
    state = 0.95
    for t in range(len(days)):
        if not (math.isfinite(idx[t]) and math.isfinite(sma120[t]) and math.isfinite(sma60[t]) and math.isfinite(breadth[t])):
            exposure[t] = state
            continue
        if idx[t] < sma120[t] and breadth[t] < 0.35:
            state = 0.40
        elif idx[t] > sma60[t] or breadth[t] > 0.50:
            state = 0.95
        exposure[t] = state
    return signal * exposure[:, None]
'''
    if name == "C6":
        return '''def compute(data):
    from scripts import quant_multifactor_lib as LIB
    from scripts.quant_multifactor_study import generate_mf_signal
    panel = data._panel
    bundle = LIB.compute_factor_bundle(
        panel,
        factor_names=("F_OVN_INTRA", "F_IVOL", "F_VP_CORR", "F_HIGH52", "F_ABNORM_TURN", "F_SKEW", "F_IND_MOM"),
        include_hard_filter=False,
    )
    elig = panel.filter_mask(filter_halted=True, new_listing_days=120, illiquid_percentile=0.4)[0]
    return generate_mf_signal(panel, bundle["factors"], elig, mode="NO_SIZE")["signal"]
'''
    if name in ("C3", "C4"):
        rank = "True" if name == "C4" else "False"
        return f'''def compute(data):
    from scripts import quant_multifactor_lib as LIB
    from scripts.quant_multifactor_study import generate_ml_signal, pool_eligibility
    panel = data._panel
    bundle = LIB.compute_factor_bundle(panel)
    elig = pool_eligibility(panel, bundle["hardFilter"])
    return generate_ml_signal(panel, bundle["factors"], elig, rank_target={rank})["signal"]
'''
    raise ValueError(f"Unknown lookahead candidate {name!r}")


def run_study(
    out_dir: Path,
    *,
    skip_wf: bool = False,
    skip_ml: bool = False,
    use_cache: bool = True,
    phase: str = "all",
    wf_only: str | None = None,
    g07_only: str | None = None,
) -> dict[str, Any]:
    t_start = time.time()
    if phase not in PHASES:
        raise ValueError(f"Unknown --phase {phase!r}; expected one of {', '.join(PHASES)}.")
    wf_only_name = _resolve_wf_only(wf_only)
    if wf_only_name is not None and phase != "wf":
        raise ValueError("--wf-only is only supported together with --phase wf.")
    g07_key = None if g07_only is None else str(g07_only).strip().upper()
    if g07_key == "PERTURB":
        g07_key = "perturb"
    if g07_key is not None and (phase != "g07" or g07_key not in (*_LOOKAHEAD_NAMES, "perturb")):
        raise ValueError(f"--g07-only must be one of perturb, {', '.join(_LOOKAHEAD_NAMES)} with --phase g07.")
    out_dir.mkdir(parents=True, exist_ok=True)
    cache = _cache_dir(out_dir)
    loader = MarketLoader()
    oos_start_idx = int(np.searchsorted(loader.labels_ms, int(pd.Timestamp(OOS_START, tz="UTC").value // 10**6)))
    wf_start_day = "2019-01-02"
    wf_start_idx = next(i for i, d in enumerate(loader.index_days) if d >= wf_start_day)
    print(f"[study] sessions={len(loader.index_days)} oosStartIdx={oos_start_idx} ({loader.index_days[oos_start_idx]}) wfStartIdx={wf_start_idx} ({loader.index_days[wf_start_idx]})", flush=True)

    # Load all local CN stocks once; every pool is a column subset of this read-only snapshot.
    u_all = loader.load_universe("ALL.SH")
    u_800 = loader.load_universe("000906.SH")
    u_500 = loader.load_universe("000905.SH")
    u_300 = loader.load_universe("000300.SH")
    data_cache = cache / "market.pkl"
    data_all = _load_pickle(data_cache) if use_cache else None
    if data_all is None:
        data_all = loader.load_iids(u_all["iids"], with_financials=True)
        if use_cache:
            print("[cache] saving market snapshot ...", flush=True)
            _save_pickle(data_cache, data_all)
    else:
        print("[cache] reused market snapshot", flush=True)
    iid_to_col = {iid: j for j, iid in enumerate(data_all["iids"])}
    ca_stats = data_all.get("ca_stats")
    print(f"[study] loaded all-market snapshot in {time.time() - t_start:.1f}s", flush=True)

    member_all_full = loader.member_mask(data_all, u_all["intervals"])
    member_800_full = loader.member_mask(data_all, u_800["intervals"])
    member_500_full = loader.member_mask(data_all, u_500["intervals"])
    member_300_full = loader.member_mask(data_all, u_300["intervals"])

    # ── CSI 800 main panel ─────────────────────────────────────────────────────────────────────
    cols_800 = sorted(iid_to_col[iid] for iid in u_800["iids"] if iid in iid_to_col)
    panel_800 = build_signal_panel(loader, data_all, cols_800, member_800_full, with_financials=True)
    pool_base_800 = panel_800.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)[0]
    csi_cache = _load_pickle(cache / "csi_signals.pkl") if use_cache else None
    if csi_cache is not None and (not skip_ml or not csi_cache.get("has_ml", False)):
        print(f"[cache] reused CSI800 signals (t={time.time() - t_start:.1f}s)", flush=True)
        elig_800 = csi_cache["elig_800"]
        exposure_800 = csi_cache["exposure_800"]
        hf_diag = csi_cache["hf_diag"]
        signals_800 = csi_cache["signals_800"]
        c1_diag = csi_cache["c1_diag"]
        c2_diag = csi_cache["c2_diag"]
        c3_diag = csi_cache.get("c3_diag")
        c4_diag = csi_cache.get("c4_diag")
        ml_windows = csi_cache.get("ml_windows", {})
    else:
        print(f"[study] CSI800 panel {panel_800.shape}; computing factor bundle ...", flush=True)
        t0 = time.time()
        bundle = LIB.compute_factor_bundle(panel_800)
        factors = bundle["factors"]
        hard = bundle["hardFilter"]
        elig_800 = pool_base_800 & np.asarray(hard["keep"], dtype=bool)
        oos_rows = slice(oos_start_idx, None)
        hf_diag = {"wholePanel": hard["coverage"]}
        st_known_arr = panel_800.st.notna().to_numpy(dtype=bool) if panel_800.st is not None else np.zeros(panel_800.shape, dtype=bool)
        oos_member = panel_800.member[oos_rows]
        oos_pool_base = pool_base_800[oos_rows]
        reasons = hard["reasons"]
        hf_diag.update({
            "oosMemberCells": int(oos_member.size),
            "oosMemberTrueCells": int(oos_member.sum()),
            "oosPoolBaseCells": int(oos_pool_base.sum()),
            "oosStKnownCells": int((st_known_arr[oos_rows] & oos_member).sum()),
            "oosExcludedCells": int((np.asarray(hard["exclude"])[oos_rows] & oos_member).sum()),
            "oosConditionRejects": {
                "st": int((reasons["st"][oos_rows] & oos_member).sum()),
                "consecutiveLoss": int((reasons["consecutiveLoss"][oos_rows] & oos_member).sum()),
                "cashFlowDeterioration": int((reasons["cashFlowDeterioration"][oos_rows] & oos_member).sum()),
            },
            "oosConditionRejectsWithinPoolBase": {
                "st": int((reasons["st"][oos_rows] & oos_pool_base).sum()),
                "consecutiveLoss": int((reasons["consecutiveLoss"][oos_rows] & oos_pool_base).sum()),
                "cashFlowDeterioration": int((reasons["cashFlowDeterioration"][oos_rows] & oos_pool_base).sum()),
            },
        })
        print(f"[study] CSI800 factors {time.time() - t0:.1f}s; HARD_FILTER diag: {json.dumps(hf_diag['oosConditionRejects'], ensure_ascii=False)}", flush=True)
        t0 = time.time()
        c1 = generate_mf_signal(panel_800, factors, elig_800, mode="N2")
        print(f"[study] C1 signal {time.time() - t0:.1f}s", flush=True)
        t0 = time.time()
        c2 = generate_mf_signal(panel_800, factors, elig_800, mode="N1")
        print(f"[study] C2 signal {time.time() - t0:.1f}s", flush=True)
        if skip_ml:
            c3 = c4 = None
        else:
            t0 = time.time()
            c3 = generate_ml_signal(panel_800, factors, elig_800, rank_target=False)
            print(f"[study] C3 signal {time.time() - t0:.1f}s", flush=True)
            t0 = time.time()
            c4 = generate_ml_signal(panel_800, factors, elig_800, rank_target=True)
            print(f"[study] C4 signal {time.time() - t0:.1f}s", flush=True)
        exposure_800 = risk_control_exposure(loader, panel_800, pool_base_800)
        signals_800 = {
            "C1": {"signal": np.where(elig_800, c1["signal"], np.nan), "use_exposure": False},
            "C2": {"signal": np.where(elig_800, c2["signal"], np.nan), "use_exposure": False},
            "C5": {"signal": np.where(elig_800, c1["signal"], np.nan), "use_exposure": True, "exposure": exposure_800},
        }
        if c3 is not None:
            signals_800["C3"] = {"signal": np.where(elig_800, c3["signal"], np.nan), "use_exposure": False}
            signals_800["C4"] = {"signal": np.where(elig_800, c4["signal"], np.nan), "use_exposure": False}
        c1_diag = {"factorNames": c1["generator"].get("factorNames"), "correlationMatrix": c1["generator"].get("correlationMatrix"),
                   "weightsLast": np.asarray(c1["generator"]["weights"][-1], dtype=float).tolist()}
        c2_diag = {"factorNames": c2["generator"].get("factorNames"), "correlationMatrix": c2["generator"].get("correlationMatrix"),
                   "weightsLast": np.asarray(c2["generator"]["weights"][-1], dtype=float).tolist()}
        c3_diag = {"featureImportance": c3["generator"].get("featureImportance")} if c3 is not None else None
        c4_diag = {"featureImportance": c4["generator"].get("featureImportance")} if c4 is not None else None
        ml_windows = {"C3": len(c3["generator"].get("windows", [])) if c3 else None,
                      "C4": len(c4["generator"].get("windows", [])) if c4 else None}
        if use_cache:
            _save_pickle(cache / "csi_signals.pkl", {
                "elig_800": elig_800, "exposure_800": exposure_800, "hf_diag": hf_diag,
                "signals_800": signals_800, "c1_diag": c1_diag, "c2_diag": c2_diag,
                "c3_diag": c3_diag, "c4_diag": c4_diag, "ml_windows": ml_windows,
                "has_ml": c3 is not None,
            })

    # ── ALL.SH liquidity panel for C6 ──────────────────────────────────────────────────────────
    all_cache = _load_pickle(cache / "all_signals.pkl") if use_cache else None
    if all_cache is not None:
        print(f"[cache] reused ALL.SH signals (t={time.time() - t_start:.1f}s)", flush=True)
        cols_all = all_cache["cols_all"]
        elig_all = all_cache["elig_all"]
        panel_all = build_signal_panel(loader, data_all, cols_all, member_all_full, with_financials=False, with_shares=False)
        signals_all = all_cache["signals_all"]
        c6_diag = all_cache["c6_diag"]
    else:
        print("[study] ALL.SH liquidity eligibility ...", flush=True)
        t0 = time.time()
        elig_all_full = all_liquidity_eligibility(loader, data_all, member_all_full)
        print(f"[study] ALL.SH liquidity eligibility {time.time() - t0:.1f}s", flush=True)
        oos_any = elig_all_full[oos_start_idx:].any(axis=0)
        cols_all = [j for j in np.flatnonzero(oos_any).tolist()]
        print(f"[study] ALL.SH liquid columns in OOS: {len(cols_all)}", flush=True)
        panel_all = build_signal_panel(
            loader, data_all, cols_all, member_all_full, with_financials=False, with_shares=False,
        )
        elig_all = elig_all_full[:, cols_all]
        t0 = time.time()
        v_all = LIB._view(panel_all)
        factors_all = {
            "F_OVN_INTRA": LIB.f_ovn_intra(panel_all, _view_obj=v_all),
            "F_IVOL": LIB.f_ivol(panel_all, _view_obj=v_all),
            "F_VP_CORR": LIB.f_vp_corr(panel_all, _view_obj=v_all),
            "F_HIGH52": LIB.f_high52(panel_all, _view_obj=v_all),
            "F_ABNORM_TURN": LIB.f_abnorm_turn(panel_all, _view_obj=v_all),
            "F_SKEW": LIB.f_skew(panel_all, _view_obj=v_all),
            "F_IND_MOM": LIB.f_ind_mom(panel_all, _view_obj=v_all),
        }
        print(f"[study] ALL.SH A+B factors {time.time() - t0:.1f}s", flush=True)
        t0 = time.time()
        c6 = generate_mf_signal(panel_all, factors_all, elig_all, mode="NO_SIZE")
        print(f"[study] C6 signal {time.time() - t0:.1f}s", flush=True)
        signals_all = {"C6": {"signal": np.where(elig_all, c6["signal"], np.nan), "use_exposure": False}}
        c6_diag = {"factorNames": c6["generator"].get("factorNames"), "correlationMatrix": c6["generator"].get("correlationMatrix"),
                   "weightsLast": np.asarray(c6["generator"]["weights"][-1], dtype=float).tolist()}
        if use_cache:
            _save_pickle(cache / "all_signals.pkl", {
                "cols_all": cols_all, "elig_all": elig_all, "signals_all": signals_all, "c6_diag": c6_diag,
            })
    csi_cache = None
    all_cache = None

    # ── baselines on their own pools ──────────────────────────────────────────────────────────
    cols_500 = sorted(iid_to_col[iid] for iid in u_500["iids"] if iid in iid_to_col)
    cols_300 = sorted(iid_to_col[iid] for iid in u_300["iids"] if iid in iid_to_col)
    panel_500 = build_signal_panel(loader, data_all, cols_500, member_500_full, with_financials=False, with_shares=True)
    panel_300 = build_signal_panel(loader, data_all, cols_300, member_300_full, with_financials=False, with_shares=True)
    pool_base_500 = panel_500.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)[0]
    pool_base_300 = panel_300.filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)[0]
    shares_flt_500 = data_all["shares_flt"][:, cols_500]
    shares_flt_300 = data_all["shares_flt"][:, cols_300]
    base_signals = {
        "BASE8": {"panel": panel_500, "cols": cols_500, "elig": pool_base_500,
                  "signal": baseline_score(panel_500, "lowvol", pool_base_500, shares_flt_500), "idx": "000905.SH", "label": "#8 lowvol-daily-v1"},
        "BASE_S3": {"panel": panel_300, "cols": cols_300, "elig": pool_base_300,
                    "signal": baseline_score(panel_300, "turnover", pool_base_300, shares_flt_300), "idx": "000300.SH", "label": "S3 csi300-low-turnover-v1"},
        "BASE_S7": {"panel": panel_500, "cols": cols_500, "elig": pool_base_500,
                    "signal": baseline_score(panel_500, "high", pool_base_500, shares_flt_500), "idx": "000905.SH", "label": "S7 csi500-high-250-v1"},
    }

    # ── phase planning ───────────────────────────────────────────────────────────────────────
    do_main = phase in ("all", "main")
    do_wf = phase in ("all", "wf") and not skip_wf
    do_g07 = phase in ("all", "g07")
    do_ridge = phase == "ridge"
    do_assemble = phase in ("all", "assemble")
    expected_main = [n for n in ("C1", "C2", "C3", "C4", "C5") if n in signals_800] + ["C6"] + list(base_signals)
    wf_names_all = expected_main
    if do_wf and wf_only_name is not None:
        if wf_only_name not in wf_names_all:
            raise ValueError(
                f"--wf-only {wf_only_name!r} is not available in this cache (available: {', '.join(wf_names_all)})."
            )
        wf_selected = [wf_only_name]
    else:
        wf_selected = list(wf_names_all)
    need_md_800 = do_main or do_ridge or (do_wf and any(n in wf_selected for n in ("C1", "C2", "C3", "C4", "C5")))
    need_md_all = do_main or (do_wf and "C6" in wf_selected)
    need_md_500 = do_main or (do_wf and any(n in wf_selected for n in ("BASE8", "BASE_S7")))
    need_md_300 = do_main or (do_wf and "BASE_S3" in wf_selected)

    # ── market data / engine runs (main test) ─────────────────────────────────────────────────
    # Capture the tiny symbol lookup needed by the latest cross-section, then free the
    # multi-GB raw market snapshot before the walk-forward / G07 work runs.
    top20_lookup = {"columns": data_all["columns"], "iids": data_all["iids"]}
    openmap = {int(ms): day for ms, day in zip(loader.open_times_ms, loader.index_days, strict=True)}
    close_ns = loader.close_times_ms.astype(np.int64) * NS_PER_MS
    if need_md_800:
        md_800, cfg_800, specs_800, _ = build_md_for_panel(loader, data_all, cols_800, panel_800)
    else:
        md_800 = cfg_800 = specs_800 = None
    if need_md_all:
        md_all, cfg_all, specs_all, _ = build_md_for_panel(loader, data_all, cols_all, panel_all)
    else:
        md_all = cfg_all = specs_all = None
    if need_md_500:
        md_500, cfg_500, specs_500, _ = build_md_for_panel(loader, data_all, cols_500, panel_500)
    else:
        md_500 = cfg_500 = specs_500 = None
    if need_md_300:
        md_300, cfg_300, specs_300, _ = build_md_for_panel(loader, data_all, cols_300, panel_300)
    else:
        md_300 = cfg_300 = specs_300 = None
    if do_main or do_wf or do_ridge:
        ew_800, idx_906 = benchmark_daily_returns(loader, data_all, panel_800, pool_base_800, "000906.SH")
        ew_all, _ = benchmark_daily_returns(loader, data_all, panel_all, elig_all, "000906.SH")
        ew_500, idx_905 = benchmark_daily_returns(loader, data_all, panel_500, pool_base_500, "000905.SH")
        ew_300, idx_300 = benchmark_daily_returns(loader, data_all, panel_300, pool_base_300, "000300.SH")
        idx_series_map = {"000906.SH": idx_906, "000905.SH": idx_905, "000300.SH": idx_300}
    else:
        ew_800 = ew_all = ew_500 = ew_300 = idx_906 = idx_905 = idx_300 = None
        idx_series_map = {}
    del data_all
    gc.collect()
    print(f"[study] phase={phase} md prepared in {time.time() - t_start:.1f}s (raw market snapshot released)", flush=True)

    results: dict[str, dict[str, Any]] = {}
    wf_results: dict[str, dict[str, Any]] = {}

    def _run_main(name: str, md: Any, cfg: EngineConfig, specs: list[InstrumentSpec],
                  signal: np.ndarray, use_exposure: bool, exposure: np.ndarray | None,
                  ew_series: pd.Series, idx_series: pd.Series) -> dict[str, Any]:
        sig = {"signal": signal}
        if use_exposure and exposure is not None:
            sig["exposure"] = exposure
        attach_signals(md, close_ns, sig)
        run_cfg = copy.copy(cfg)
        run_cfg.trade_from_bar = oos_start_idx
        strat = BufferedSignalStrategy(top_n=20, buffer=30, rebalance_every=10, invest=0.95, use_exposure=use_exposure)
        t0 = time.time()
        res = ClockEngine(md, strat, run_cfg).run()
        m = evaluate_result(loader, res, openmap, ew_series, idx_series, [sp.symbol for sp in specs])
        print(f"[study] main {name}: cagr={m['cagr']:.4f} sharpe={m['sharpe0']:.3f} mdd={m['maxDrawdown']:.3f} turnover={m['turnover']:.2f} rejects={m['limitRejects']}/{m['orders']} ({time.time() - t0:.1f}s)", flush=True)
        return m

    if do_ridge:
        print("[study] Ridge baseline ablation (C3/C4 feature set) ...", flush=True)
        t0 = time.time()
        ridge_bundle = LIB.compute_factor_bundle(panel_800)
        ridge_factors = ridge_bundle["factors"]
        ridge_out: dict[str, Any] = {}
        for key, rank_target in (("RIDGE_C3", False), ("RIDGE_C4", True)):
            ml = generate_ml_signal(panel_800, ridge_factors, elig_800, rank_target=rank_target)
            ridge_signal = np.where(elig_800, ml["ridge_signal"], np.nan)
            m = _run_main(key, md_800, cfg_800, specs_800, ridge_signal, False, None, ew_800, idx_906)
            m.pop("dailyReturns", None)
            m.pop("dailyEw", None)
            m.pop("dailyIdx", None)
            m.pop("monthlyHoldings", None)
            ridge_out[key] = m
        payload = {
            "generatedAt": datetime.now(UTC).isoformat(),
            "featureSet": list(ridge_factors.keys()),
            "note": "Built-in Ridge baseline from generate_tabular_ml (alpha=100) on the identical leak-free trainBars=500/valBars=60/testBars=60 splits as C3 (raw forward return target) and C4 (rank-zscore target); main buffered test top_n=20/buffer=30/rebalance_every=10/invest=0.95.",
            "metrics": ridge_out,
        }
        (out_dir / "ridge_baseline.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")
        print(f"[study] phase ridge done in {time.time() - t_start:.1f}s ({time.time() - t0:.1f}s ridge)", flush=True)
        return {"phase": "ridge", "metrics": {k: {"cagr": v["cagr"], "sharpe0": v["sharpe0"]} for k, v in ridge_out.items()}}

    if do_main:
        for name in ("C1", "C2", "C3", "C4", "C5"):
            if name not in signals_800:
                continue
            cached_main = _load_pickle(cache / f"main_{name}.pkl") if use_cache else None
            if cached_main is not None:
                print(f"[cache] reused main {name}", flush=True)
                results[name] = cached_main
                continue
            item = signals_800[name]
            results[name] = _run_main(name, md_800, cfg_800, specs_800, item["signal"], item["use_exposure"],
                                      item.get("exposure"), ew_800, idx_906)
            if use_cache:
                _save_pickle(cache / f"main_{name}.pkl", results[name])
        cached_main = _load_pickle(cache / "main_C6.pkl") if use_cache else None
        if cached_main is not None:
            print("[cache] reused main C6", flush=True)
            results["C6"] = cached_main
        else:
            results["C6"] = _run_main("C6", md_all, cfg_all, specs_all, signals_all["C6"]["signal"], False, None, ew_all, idx_906)
            if use_cache:
                _save_pickle(cache / "main_C6.pkl", results["C6"])
        for bname, item in base_signals.items():
            cached_main = _load_pickle(cache / f"main_{bname}.pkl") if use_cache else None
            if cached_main is not None:
                print(f"[cache] reused main {bname}", flush=True)
                results[bname] = cached_main
                continue
            md_b = md_500 if item["panel"] is panel_500 else md_300
            cfg_b = cfg_500 if item["panel"] is panel_500 else cfg_300
            specs_b = specs_500 if item["panel"] is panel_500 else specs_300
            ew_b = ew_500 if item["panel"] is panel_500 else ew_300
            results[bname] = _run_main(bname, md_b, cfg_b, specs_b, item["signal"], False, None, ew_b, idx_series_map[item["idx"]])
            if use_cache:
                _save_pickle(cache / f"main_{bname}.pkl", results[bname])
        if phase == "main":
            print(f"[study] phase main done in {time.time() - t_start:.1f}s: {sorted(results)}", flush=True)
            return {"phase": "main", "cached": sorted(results)}
    elif phase == "assemble":
        for name in expected_main:
            cached_main = _load_pickle(cache / f"main_{name}.pkl") if use_cache else None
            if cached_main is None:
                raise RuntimeError(f"--phase assemble requires cache/main_{name}.pkl (run --phase main first).")
            results[name] = cached_main
        for name in expected_main:
            cached_wf = _load_pickle(cache / f"wf_{name}.pkl") if use_cache else None
            if cached_wf is None:
                raise RuntimeError(f"--phase assemble requires cache/wf_{name}.pkl (run --phase wf first).")
            wf_results[name] = cached_wf
        print(f"[cache] loaded main results: {sorted(results)}; wf results: {sorted(wf_results)}", flush=True)

    # ── Walk-forward selected-parameter comparison ────────────────────────────────────────────
    if do_wf:
        wf_axes = [{"name": "top_n", "values": [15, 20]}, {"name": "buffer", "values": [20, 30]}]
        wf_jobs: list[tuple[str, Any, EngineConfig, list[InstrumentSpec], np.ndarray, bool, np.ndarray | None, pd.Series, pd.Series]] = []
        for name in ("C1", "C2", "C3", "C4", "C5"):
            if name not in signals_800 or name not in wf_selected:
                continue
            item = signals_800[name]
            wf_jobs.append((name, md_800, cfg_800, specs_800, item["signal"], item["use_exposure"], item.get("exposure"), ew_800, idx_906))
        if "C6" in wf_selected:
            wf_jobs.append(("C6", md_all, cfg_all, specs_all, signals_all["C6"]["signal"], False, None, ew_all, idx_906))
        for bname, item in base_signals.items():
            if bname not in wf_selected:
                continue
            md_b = md_500 if item["panel"] is panel_500 else md_300
            cfg_b = cfg_500 if item["panel"] is panel_500 else cfg_300
            specs_b = specs_500 if item["panel"] is panel_500 else specs_300
            ew_b = ew_500 if item["panel"] is panel_500 else ew_300
            wf_jobs.append((bname, md_b, cfg_b, specs_b, item["signal"], False, None, ew_b, idx_series_map[item["idx"]]))
        print(f"[study] wf jobs: {[job[0] for job in wf_jobs]} (elapsed {time.time() - t_start:.1f}s)", flush=True)
        for name, md, cfg, specs, signal, use_exposure, exposure, ew_series, idx_series in wf_jobs:
            cached_wf = _load_pickle(cache / f"wf_{name}.pkl") if use_cache else None
            if cached_wf is not None:
                print(f"[cache] reused wf {name}", flush=True)
                wf_results[name] = cached_wf
                continue
            sig = {"signal": signal}
            if use_exposure and exposure is not None:
                sig["exposure"] = exposure
            attach_signals(md, close_ns, sig)
            md_wf = _slice_md_for_wf(md, wf_start_idx)
            run_cfg = copy.copy(cfg)
            run_cfg.trade_from_bar = 0
            t0 = time.time()
            wf = run_walk_forward(
                md_wf, wf_axes, run_cfg,
                strategy_factory=lambda p, ue=use_exposure: BufferedSignalStrategy(
                    top_n=int(p["top_n"]), buffer=int(p["buffer"]), rebalance_every=10,
                    invest=0.95, use_exposure=ue),
                window_type="rolling", train_months=24, test_months=6, unit="month",
                pick_by="sharpe", include_run_result=True,
            )
            oos_res = wf.pop("runResult")
            m = evaluate_result(loader, oos_res, openmap, ew_series, idx_series, [sp.symbol for sp in specs])
            windows = [
                {k: w.get(k) for k in ("window", "trainFrom", "trainTo", "testFrom", "testTo", "pickedParams", "pickedValue", "sharpeTraded", "oosReturn", "oosMaxDrawdown", "trades", "trainFailedCount")}
                for w in wf.get("windows", [])
            ]
            wf_results[name] = {
                "metrics": m, "windows": windows, "efficiency": wf.get("efficiency"),
                "handoff": wf.get("handoff"), "totalHandoffCloseCost": wf.get("totalHandoffCloseCost"),
                "trainMonths": wf.get("trainMonths"), "testMonths": wf.get("testMonths"),
            }
            print(f"[study] wf {name}: cagr={m['cagr']:.4f} sharpe={m['sharpe0']:.3f} windows={len(windows)} ({time.time() - t0:.1f}s)", flush=True)
            if use_cache:
                _save_pickle(cache / f"wf_{name}.pkl", wf_results[name])
        if phase == "wf":
            print(f"[study] phase wf done in {time.time() - t_start:.1f}s: {sorted(wf_results)}", flush=True)
            return {"phase": "wf", "walkForward": sorted(wf_results)}

    # Free the engine market-data objects before the memory-heavy G07 perturbation checks.
    if phase == "all":
        md_800 = md_all = md_500 = md_300 = None
        cfg_800 = cfg_all = cfg_500 = cfg_300 = None
        specs_800 = specs_all = specs_500 = specs_300 = None
        gc.collect()

    # ── G07 / lookahead ───────────────────────────────────────────────────────────────────────
    if phase == "assemble":
        g07_look_cache = _load_pickle(cache / "g07_lookahead.pkl") if use_cache else None
        if g07_look_cache is None:
            raise RuntimeError("--phase assemble requires cache/g07_lookahead.pkl (run --phase g07 first).")
        print("[cache] loaded G07 / lookahead", flush=True)
        g07_csi = g07_look_cache["g07_csi"]
        g07_all = g07_look_cache["g07_all"]
        lookahead = g07_look_cache["lookahead"]
        missing = [n for n in _LOOKAHEAD_NAMES if n not in lookahead]
        if missing:
            raise RuntimeError(f"--phase assemble requires full lookahead coverage; missing {missing}.")
    elif not do_g07:
        g07_csi = g07_all = None
        lookahead = {}
    else:
        if phase == "g07":
            # Only the two panels are needed from here; release unrelated cache-heavy objects first.
            del panel_500, panel_300, base_signals, signals_800, signals_all
            gc.collect()
        g07_look_cache = _load_pickle(cache / "g07_lookahead.pkl") if use_cache else None
        g07_csi = g07_all = None
        lookahead = {}
        if g07_look_cache is not None:
            print("[cache] reused G07 / lookahead base", flush=True)
            g07_csi = g07_look_cache.get("g07_csi")
            g07_all = g07_look_cache.get("g07_all")
            lookahead = dict(g07_look_cache.get("lookahead") or {})
        if g07_csi is None or g07_all is None:
            print("[study] G07 perturbation checks ...", flush=True)
            t0 = time.time()
            g07_csi = LIB.g07_perturbation_check(panel_800, cutoff_date="2024-06-28")
            print(f"[study] G07 CSI800 {time.time() - t0:.1f}s passed={g07_csi['passed']}", flush=True)
            t0 = time.time()
            g07_all = LIB.g07_perturbation_check(
                panel_all, cutoff_date="2024-06-28",
                factor_names=("F_OVN_INTRA", "F_IVOL", "F_VP_CORR", "F_HIGH52", "F_ABNORM_TURN", "F_SKEW", "F_IND_MOM"),
                include_hard_filter=False,
            )
            print(f"[study] G07 ALL {time.time() - t0:.1f}s passed={g07_all['passed']}", flush=True)
            if use_cache:
                _save_pickle(cache / "g07_lookahead.pkl", {"g07_csi": g07_csi, "g07_all": g07_all, "lookahead": lookahead})
        if g07_key in _LOOKAHEAD_NAMES:
            targets = [g07_key]
        elif g07_key == "perturb":
            targets = []
        else:
            targets = [n for n in _LOOKAHEAD_NAMES if not (use_cache and n in lookahead)]
        for name in targets:
            t0 = time.time()
            panel_use = panel_all if name == "C6" else panel_800
            print(f"[study] lookahead {name}: full-chain check starting ...", flush=True)
            # C6 runs the full ALL.SH 5k-column chain; one cutoff keeps the single step well under 10 min.
            fractions = (0.5,) if name == "C6" else (0.5, 0.75)
            la = check_signal_lookahead(_lookahead_code(name), panel_use, cutoff_fractions=fractions)
            lookahead[name] = {
                "status": la.get("status"), "leaked": la.get("leaked"), "maxDiff": la.get("maxDiff"),
                "checkedCutoffs": la.get("checkedCutoffs"), "scopeNote": la.get("scopeNote"),
                "scope": "full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator)",
                "cutoffFractions": list(fractions),
            }
            print(f"[study] lookahead {name}: {la.get('status')} ({time.time() - t0:.1f}s)", flush=True)
            if use_cache:
                _save_pickle(cache / "g07_lookahead.pkl", {"g07_csi": g07_csi, "g07_all": g07_all, "lookahead": lookahead})
        print(f"[study] G07 CSI800={g07_csi['passed']} ALL={g07_all['passed']} lookahead={ {k: v.get('status') for k, v in lookahead.items()} }", flush=True)

        if phase == "g07":
            print(f"[study] phase g07 done in {time.time() - t_start:.1f}s", flush=True)
            return {"phase": "g07", "g07Passed": {"csi800": g07_csi["passed"], "all": g07_all["passed"]},
                    "lookahead": {k: v.get("status") for k, v in lookahead.items()}}

    if do_assemble:
        # ── cross matrices / gates / latest cross-section ────────────────────────────────────────
        overlap = _overlap_matrix(results)
        corr = _corr_matrix(results)
        baseline_names = ["BASE8", "BASE_S3", "BASE_S7"]
        max_base_sharpe = max(results[b]["sharpe0"] for b in baseline_names if b in results)
        gates: dict[str, dict[str, Any]] = {}
        for name in ("C1", "C2", "C3", "C4", "C5", "C6"):
            if name not in results:
                continue
            m = results[name]
            g07_ok = bool((g07_all if name == "C6" else g07_csi)["passed"])
            la_ok = lookahead.get(name, {}).get("status") == "clean"
            g1 = m["excessEw"] >= 0.06 and m["excessIdx"] >= 0.06
            g2 = m["sharpe0"] >= 0.90 and m["sharpe0"] > max_base_sharpe
            dd_floor = -0.20 if name == "C5" else -0.30
            g3 = m["maxDrawdown"] >= dd_floor
            g4 = m["yearsBeatEw"] >= 5 and m["yearsBeatIdx"] >= 5
            overlaps = [overlap[name][b] for b in baseline_names if b in overlap[name]]
            corrs = [corr[name][b] for b in baseline_names if b in corr[name]]
            g5 = (max(overlaps) <= 0.25 if overlaps else False) and (max(corrs) <= 0.50 if corrs else False)
            g6 = g07_ok and la_ok
            degenerate = bool(m["bankrupt"]) or m["avgHoldings"] < 5 or (m["meanGrossExposure"] is not None and m["meanGrossExposure"] < 0.20)
            g7 = m["turnover"] <= 12.0 and not degenerate
            passed = all([g1, g2, g3, g4, g5, g6, g7])
            gates[name] = {
                "G1": bool(g1), "G2": bool(g2), "G3": bool(g3), "G4": bool(g4),
                "G5": bool(g5), "G6": bool(g6), "G7": bool(g7),
                "passAll": bool(passed),
                "maxOverlapWithBase": max(overlaps) if overlaps else None,
                "maxCorrWithBase": max(corrs) if corrs else None,
                "g07Passed": g07_ok, "lookaheadStatus": lookahead.get(name, {}).get("status"),
            }
        passing = sorted([n for n, g in gates.items() if g["passAll"]], key=lambda n: -results[n]["sharpe0"])[:2]
        gates["G8"] = {"selected": passing, "count": len(passing)}

        latest = {}
        latest["C1"] = _top20_latest(loader, top20_lookup, panel_800, signals_800["C1"]["signal"], elig_800, cols_800)
        latest["C2"] = _top20_latest(loader, top20_lookup, panel_800, signals_800["C2"]["signal"], elig_800, cols_800)
        if "C3" in signals_800:
            latest["C3"] = _top20_latest(loader, top20_lookup, panel_800, signals_800["C3"]["signal"], elig_800, cols_800)
            latest["C4"] = _top20_latest(loader, top20_lookup, panel_800, signals_800["C4"]["signal"], elig_800, cols_800)
        latest["C5"] = _top20_latest(loader, top20_lookup, panel_800, signals_800["C5"]["signal"], elig_800, cols_800)
        latest["C6"] = _top20_latest(loader, top20_lookup, panel_all, signals_all["C6"]["signal"], elig_all, cols_all)
        for bname, item in base_signals.items():
            latest[bname] = _top20_latest(loader, top20_lookup, item["panel"], item["signal"], item["elig"], item["cols"])

        # ── persist artifacts ─────────────────────────────────────────────────────────────────────
        summary = {
            "generatedAt": datetime.now(UTC).isoformat(),
            "oosStart": OOS_START, "oosEnd": OOS_END,
            "sessions": len(loader.index_days),
            "metrics": {name: _strip_metrics(m) for name, m in results.items()},
            "walkForward": {name: {**{k: v for k, v in wf.items() if k != "metrics"}, "metrics": _strip_metrics(wf["metrics"])}
                            for name, wf in wf_results.items()},
            "gates": gates,
            "g07": {"csi800": g07_csi, "all": g07_all},
            "lookahead": lookahead,
            "corporateActions": ca_stats,
            "hardFilterDiagnostics": hf_diag,
            "overlapMatrix": overlap,
            "excessCorrMatrix": corr,
            "latestTop20": latest,
            "signalDiagnostics": {"C1": c1_diag, "C2": c2_diag, "C6": c6_diag},
            "mlDiagnostics": {"C3": c3_diag, "C4": c4_diag, "windows": ml_windows} if c3_diag is not None else {},
            "elapsedSeconds": time.time() - t_start,
        }
        (out_dir / "results.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")
        # daily returns CSV
        rows_daily = []
        for name, m in results.items():
            for day, r in (m.get("dailyReturns") or {}).items():
                rows_daily.append({"strategy": name, "date": day, "ret": r,
                                   "ew": (m.get("dailyEw") or {}).get(day), "idx": (m.get("dailyIdx") or {}).get(day)})
        pd.DataFrame(rows_daily).to_csv(out_dir / "daily_returns.csv", index=False)
        # yearly CSV
        rows_yearly = []
        for name, m in results.items():
            for y, row in (m.get("yearly") or {}).items():
                rows_yearly.append({"strategy": name, "year": y, **row})
        pd.DataFrame(rows_yearly).to_csv(out_dir / "yearly.csv", index=False)
        # monthly picks JSON
        (out_dir / "monthly_holdings.json").write_text(
            json.dumps({name: m.get("monthlyHoldings") or {} for name, m in results.items()}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (out_dir / "latest_top20.json").write_text(json.dumps(latest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[study] done in {time.time() - t_start:.1f}s -> {out_dir}", flush=True)
        return summary


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    raise TypeError(type(obj))


def _slice_md_for_wf(md: Any, start_idx: int) -> Any:
    from modules.quant.native.strategy_engine.sweep import slice_market_data
    return slice_market_data(md, start_idx, md.n_bars)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT_DEFAULT)
    parser.add_argument("--skip-wf", action="store_true")
    parser.add_argument("--skip-ml", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--phase", choices=PHASES, default="all",
                        help="Run one resumable phase: all (default one-shot), main, wf, g07 or assemble.")
    parser.add_argument("--wf-only", default=None, metavar="NAME",
                        help="With --phase wf, run walk-forward only for one strategy (C1..C6, BASE8, BASE_S3, BASE_S7).")
    parser.add_argument("--g07-only", default=None, metavar="NAME",
                        help="With --phase g07, run only G07 perturbation (perturb) or one candidate lookahead (C1..C6).")
    args = parser.parse_args(argv)
    try:
        run_study(
            args.out.resolve(), skip_wf=args.skip_wf, skip_ml=args.skip_ml,
            use_cache=not args.no_cache, phase=args.phase, wf_only=args.wf_only, g07_only=args.g07_only,
        )
    except ValueError as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
