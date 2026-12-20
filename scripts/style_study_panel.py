#!/usr/bin/env python3
"""Read-only, point-in-time Market panel + monthly Top-N simulator shared by the style studies.

Reads ONLY local Market store files under ``data/store/modules/market/`` (zero network calls, zero database
writes, zero modifications to business code or production stores).

The panel and the simulator were lifted verbatim from the validated 2026-12-14 candidate study
(``output/recommendation-study/evaluate_candidates.py``) and extended with:

* a point-in-time trailing-twelve-month cash-dividend panel (knownAt-gated, split-aligned per current share);
* extra factor kinds: ``dividend_yield_ttm``, ``log_market_cap``, ``high_proximity``, ``volume_ratio``,
  ``return_skew``, ``amihud_illiq``;
* a per-spec ``neutralize`` switch (``industry+size`` by default, ``industry`` only for the size style).

Cross-sectional preprocessing (MAD3 clipping, Z-Score ddof=1, Frisch-Waugh industry+size neutralization) reuses the
exact primitives from ``modules/recommendation/backend/watch_engine.py`` so study scores stay comparable with
production snapshots.
"""

from __future__ import annotations

import bisect
import json
import math
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy import stats

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modules.market.backend import calendars  # noqa: E402
from modules.recommendation.backend.watch_engine import (  # noqa: E402
    _mad_clip_1d,
    _neutralize_1d,
    _zscore_1d,
    adjust_close_pit,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKET_ROOT = REPO_ROOT / "data/store/modules/market"
REC_DB = REPO_ROOT / "data/store/modules/recommendation/recommendation.sqlite3"

INDEX_IDS = {
    "000905.SH": "vi2_828a3d73037b4568a6a94d035fbd9a20",
    "000300.SH": "vi2_0fbf04b7a3ad4440a6d60be8368749b2",
}

NEW_LISTING_DAYS = 60
MAD_SCALE = 1.4826
MAD_K = 3.0
ZSCORE_DDOF = 1
TRADING_DAYS_PER_YEAR = 242.0
TTM_TRADING_DAYS = 242
# Route B (fundamentals): a listed company's latest report period end is never older than this many days behind the
# observation date (FY by 04-30 → 120 days, 9M by 10-31 → 31 days); anything older means the company stopped reporting.
FINANCIAL_STALENESS_DAYS = 270
FINANCIAL_METRICS: dict[str, str] = {
    "np_ttm": "em:PARENT_NETPROFIT_TTM",
    "eps_ttm": "em:BASIC_EPS_TTM",
    "roe_ttm": "em:WEIGHTAVG_ROE_TTM",
    "cfo_ttm": "em:MGJYXJJE_TTM",
    "bps": "em:BPS",
    "yoyni": "em:YOYNI",
}
# Composite factor kinds: (component panel index, sign) pairs; every component is MAD3 → Z-Score before averaging.
COMPOSITE_KINDS: dict[str, tuple[tuple[int, float], ...]] = {
    "lowvol_lowturn_composite": ((0, -1.0), (1, -1.0)),
    "high_lowturn_composite": ((0, 1.0), (1, -1.0)),
    "value_composite": ((0, 1.0), (1, 1.0)),
    "quality_composite": ((0, 1.0), (1, 1.0)),
    "garp_composite": ((0, 1.0), (1, 1.0)),
}
FUNDAMENTAL_KINDS = frozenset(
    {"value_composite", "quality_composite", "garp_composite", "earnings_growth"}
)

# Realistic A-share transaction cost model (commission + slippage + date-aware stamp duty)
COMMISSION_RATE = 0.0003  # 3 bps each side
SLIPPAGE_RATE = 0.0005  # 5 bps each side
STAMP_DUTY_PRE = 0.0010  # 10 bps sell before 2023-08-28
STAMP_DUTY_POST = 0.0005  # 5 bps sell from 2023-08-28
STAMP_DUTY_CUTOFF = "2023-08-28"


def ns_to_sh_date(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1_000_000_000, tz=SHANGHAI).date().isoformat()


def sh_close_ns(day_iso: str) -> int:
    dt = datetime.fromisoformat(f"{day_iso}T15:00:00+08:00")
    delta = dt.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000


def sh_midnight_ns(day_iso: str) -> int:
    dt = datetime.fromisoformat(f"{day_iso}T00:00:00+08:00")
    delta = dt.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000


@dataclass(frozen=True)
class CandidateSpec:
    candidate_id: str
    name: str
    index_symbol: str
    factor_kind: str
    rank_direction: str  # "asc" or "desc"
    top_n: int
    warmup_bars: int
    style_tag: str
    formula_desc: str
    params: dict[str, Any]
    group: str = "main"  # "baseline" | "main" | "refined" | "supplementary"
    neutralize: str = "industry+size"  # "industry+size" | "industry"
    alt_pool: str | None = None  # labelled sensitivity pool (never used for promotion)
    category: str | None = None  # fundamental style family (value / quality / growth / garp)


def _rolling_skew_robust(
    arr: np.ndarray, window: int, *, min_periods: int, chunk: int = 96
) -> np.ndarray:
    """Row-wise rolling sample skewness (G1) over the leading axis, NaN-aware, computed with fresh two-pass moments.

    Equivalent to ``pd.DataFrame(arr).rolling(window, min_periods=min_periods).skew()`` but numerically robust: each
    window is centred on its own mean instead of being tracked by running sums.
    """
    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    padded = np.vstack((np.full((window - 1, N), np.nan, dtype=np.float64), arr))
    for c0 in range(0, N, chunk):
        c1 = min(N, c0 + chunk)
        view = np.lib.stride_tricks.sliding_window_view(
            padded[:, c0:c1], window, axis=0
        )  # (T, n, window)
        view = np.ascontiguousarray(np.moveaxis(view, -1, 0))  # (window, T, n)
        valid = np.isfinite(view)
        cnt = valid.sum(axis=0)
        masked = np.where(valid, view, 0.0)
        n = cnt.astype(np.float64)
        mean = masked.sum(axis=0) / np.maximum(n, 1.0)
        dev = np.where(valid, view - mean[None], 0.0)
        # population central moments (divide by n) → g1 = m3 / m2^1.5; G1 = g1 · √(n(n-1)) / (n-2) (pandas/scipy bias=False)
        m2 = np.einsum("ijk,ijk->jk", dev, dev) / np.maximum(n, 1.0)
        m3 = np.einsum("ijk,ijk->jk", dev * dev, dev) / np.maximum(n, 1.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            g1 = np.where(
                cnt >= min_periods,
                m3 / np.maximum(m2, 1e-300) ** 1.5 * np.sqrt(n * (n - 1.0)) / (n - 2.0),
                np.nan,
            )
        out[:, c0:c1] = np.where((cnt >= min_periods) & (m2 > 0) & np.isfinite(g1), g1, np.nan)
    return out


class ReadOnlyMarketPanel:
    """Point-in-time read-only panel for one CN index universe built strictly from local Market store."""

    def __init__(
        self,
        index_symbol: str,
        *,
        panel_start: str = "2017-06-01",
        panel_end: str | None = None,
        perturb_after: str | None = None,
    ) -> None:
        self.index_symbol = index_symbol
        self.index_id = INDEX_IDS[index_symbol]
        self.panel_start = panel_start
        if panel_end is None:
            # Auto-detect the last session that actually has stored bars for this universe's index price series,
            # so the exchange calendar never pads the panel with empty future sessions.
            sdir = MARKET_ROOT / "series" / self.index_id / "ohlcv.last.regular.1d"
            ptr = json.loads((sdir / "pointer.json").read_text(encoding="utf-8"))
            part_files = sorted(ptr["parts"].values())
            last_ns = 0
            for part_file in reversed(part_files[-3:]):
                tcol = pq.read_table(sdir / part_file, columns=["time"])["time"].to_numpy()
                if len(tcol):
                    last_ns = int(tcol.max())
                    break
            if last_ns <= 0:
                raise RuntimeError(f"cannot detect panel end: no bars under {sdir}")
            panel_end = ns_to_sh_date(last_ns)
        self.panel_end = panel_end
        self.perturb_after = perturb_after

        all_midnights = calendars._session_midnights("XSHG")
        all_dates = [ns_to_sh_date(int(ns)) for ns in all_midnights]
        self.dates: list[str] = [d for d in all_dates if panel_start <= d <= panel_end]
        self.date_to_idx: dict[str, int] = {d: i for i, d in enumerate(self.dates)}
        self.close_ns: np.ndarray = np.array([sh_close_ns(d) for d in self.dates], dtype=np.int64)
        self.midnight_ns: np.ndarray = np.array(
            [sh_midnight_ns(d) for d in self.dates], dtype=np.int64
        )
        T = len(self.dates)

        # Strictly read-only SQLite URI
        db_path = MARKET_ROOT / "identity.sqlite"
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            code_rows = conn.execute(
                "SELECT id, code, start, end FROM codes WHERE market='CN'"
            ).fetchall()
            code_periods: dict[str, list[tuple[str, int, int | None]]] = {}
            id_code_periods: dict[str, list[tuple[str, int, int | None]]] = {}
            for iid, code, start, end in code_rows:
                code_periods.setdefault(code, []).append(
                    (iid, int(start), int(end) if end is not None else None)
                )
                id_code_periods.setdefault(iid, []).append(
                    (code, int(start), int(end) if end is not None else None)
                )

            inst_meta: dict[str, dict[str, Any]] = {}
            for iid, code, name, asset_class, record_json in conn.execute(
                "SELECT id, code, name, asset_class, record FROM instruments WHERE market='CN'"
            ):
                rec = json.loads(record_json)
                inst_meta[iid] = {
                    "instrumentId": iid,
                    "symbol": str(rec.get("displaySymbol") or rec.get("symbol") or code),
                    "code": code,
                    "name": name or rec.get("name") or code,
                    "assetClass": asset_class,
                    "listedFrom": rec.get("listedFrom"),
                    "delistedAt": rec.get("delistedAt") or rec.get("retiredAt"),
                    "adjustmentEligible": rec.get("adjustmentEligible", True),
                }
        finally:
            conn.close()

        members_doc = json.loads(
            (MARKET_ROOT / "research/members" / f"{self.index_id}.json").read_text(encoding="utf-8")
        )
        member_rows = members_doc["rows"]

        def map_code_window(code: str, start_ns: int, end_ns: int) -> str | None:
            for iid, cs, ce in code_periods.get(code, ()):
                c_end = ce if ce is not None else (1 << 62)
                if max(cs, start_ns) < min(c_end, end_ns):
                    return iid
            cands = code_periods.get(code, ())
            return cands[-1][0] if cands else None

        panel_start_ns = self.midnight_ns[0]
        panel_end_ns = self.close_ns[-1]

        relevant_periods: list[tuple[str, int, int, int]] = []
        active_iids_set: set[str] = set()
        for row in member_rows:
            r_from = int(row["from"])
            r_until = int(row["until"]) if row["until"] is not None else (1 << 62)
            r_known = int(row.get("knownAt") or row["from"])
            w_start = max(r_from, panel_start_ns)
            w_end = min(r_until, panel_end_ns + 1)
            if w_start >= w_end:
                continue
            iid = map_code_window(row["code"], w_start, w_end)
            if iid is None:
                continue
            relevant_periods.append((iid, r_from, r_until, r_known))
            active_iids_set.add(iid)

        self.iids: list[str] = sorted(
            active_iids_set, key=lambda iid: (inst_meta[iid]["symbol"], iid)
        )
        self.iid_to_col: dict[str, int] = {iid: idx for idx, iid in enumerate(self.iids)}
        self.symbols: list[str] = [inst_meta[iid]["symbol"] for iid in self.iids]
        self.names: list[str] = [inst_meta[iid]["name"] for iid in self.iids]
        self.inst_meta: dict[str, dict[str, Any]] = {iid: inst_meta[iid] for iid in self.iids}
        N = len(self.iids)

        self.is_member = np.zeros((T, N), dtype=bool)
        for iid, r_from, r_until, r_known in relevant_periods:
            col = self.iid_to_col[iid]
            mask = (
                (self.close_ns >= r_from) & (self.close_ns < r_until) & (self.close_ns >= r_known)
            )
            self.is_member[:, col] |= mask

        # Official index price series
        self.index_close = np.full(T, np.nan, dtype=np.float64)
        idx_sdir = MARKET_ROOT / "series" / self.index_id / "ohlcv.last.regular.1d"
        if (idx_sdir / "pointer.json").exists():
            ptr = json.loads((idx_sdir / "pointer.json").read_text(encoding="utf-8"))
            for part_file in ptr["parts"].values():
                tbl = pq.read_table(idx_sdir / part_file, columns=["time", "close"])
                for ts, c in zip(
                    tbl["time"].to_numpy(), tbl["close"].to_numpy().astype(np.float64), strict=True
                ):
                    ti = self.date_to_idx.get(ns_to_sh_date(int(ts)))
                    if ti is not None and math.isfinite(c) and c > 0:
                        self.index_close[ti] = c

        self.raw_open = np.full((T, N), np.nan, dtype=np.float64)
        self.raw_close = np.full((T, N), np.nan, dtype=np.float64)
        self.raw_volume = np.full((T, N), np.nan, dtype=np.float64)
        self.tr_open = np.full((T, N), np.nan, dtype=np.float64)
        self.tr_close = np.full((T, N), np.nan, dtype=np.float64)
        self.shares_out_pit = np.full((T, N), np.nan, dtype=np.float64)
        self.shares_out_eff = np.full((T, N), np.nan, dtype=np.float64)
        self.shares_flt_eff = np.full((T, N), np.nan, dtype=np.float64)
        self.priced_days_cum = np.zeros((T, N), dtype=np.int32)
        self.listed_dates: list[str | None] = [None] * N
        self._factor_events_by_iid: dict[str, list[dict[str, Any]]] = {}

        rng = np.random.default_rng(42) if perturb_after is not None else None
        perturb_idx = self.date_to_idx.get(perturb_after) if perturb_after is not None else None

        for col, iid in enumerate(self.iids):
            meta = inst_meta[iid]
            if meta.get("listedFrom") is not None:
                self.listed_dates[col] = ns_to_sh_date(int(meta["listedFrom"]))

            pdir = MARKET_ROOT / "series" / iid / "ohlcv.last.regular.1d"
            raw_close_by_day: dict[str, float] = {}
            pre_panel_priced = 0
            if (pdir / "pointer.json").exists():
                ptr = json.loads((pdir / "pointer.json").read_text(encoding="utf-8"))
                for part_file in ptr["parts"].values():
                    tbl = pq.read_table(
                        pdir / part_file, columns=["time", "open", "close", "volume"]
                    )
                    t_arr = tbl["time"].to_numpy()
                    o_arr = tbl["open"].to_numpy().astype(np.float64)
                    c_arr = tbl["close"].to_numpy().astype(np.float64)
                    v_arr = tbl["volume"].to_numpy().astype(np.float64)
                    for ts, op, cl, vo in zip(t_arr, o_arr, c_arr, v_arr, strict=True):
                        d = ns_to_sh_date(int(ts))
                        if d > panel_end:
                            continue
                        if math.isfinite(cl) and cl > 0:
                            raw_close_by_day[d] = cl
                            if d < panel_start:
                                pre_panel_priced += 1
                            else:
                                ti = self.date_to_idx.get(d)
                                if ti is not None:
                                    self.raw_open[ti, col] = (
                                        op if (math.isfinite(op) and op > 0) else cl
                                    )
                                    self.raw_close[ti, col] = cl
                                    self.raw_volume[ti, col] = (
                                        vo if (math.isfinite(vo) and vo >= 0) else np.nan
                                    )

            if perturb_idx is not None and rng is not None:
                fut = slice(perturb_idx + 1, T)
                mult = rng.uniform(0.5, 1.8, size=T - perturb_idx - 1)
                self.raw_close[fut, col] *= mult
                self.raw_open[fut, col] *= mult
                self.raw_volume[fut, col] *= rng.uniform(0.2, 5.0, size=T - perturb_idx - 1)

            has_price = np.isfinite(self.raw_close[:, col]) & (self.raw_close[:, col] > 0)
            self.priced_days_cum[:, col] = pre_panel_priced + np.cumsum(has_price, dtype=np.int32)

            # Corporate actions -> point-in-time adjustment factors
            ap = MARKET_ROOT / "actions" / f"{iid}.json"
            factor_rows: list[dict[str, Any]] = []
            if ap.exists():
                adoc = json.loads(ap.read_text(encoding="utf-8"))
                arows = adoc.get("rows") or []
                given = {int(r["exDate"]) for r in arows if r.get("kind") == "factor"}
                cash_by_ex: dict[int, float] = {}
                cash_known: dict[int, int] = {}
                for r in arows:
                    ex_ns = int(r["exDate"])
                    k = r.get("kind")
                    if ex_ns in given and k != "factor":
                        continue
                    if k == "cash_dividend" and float(r.get("amount") or 0.0) > 0:
                        cash_by_ex[ex_ns] = cash_by_ex.get(ex_ns, 0.0) + float(r["amount"])
                        ka = int(r.get("knownAt") or ex_ns)
                        cash_known[ex_ns] = max(cash_known.get(ex_ns, ka), ka)

                emitted_cash: set[int] = set()
                sorted_raw_days = sorted(raw_close_by_day)
                for r in arows:
                    ex_ns = int(r["exDate"])
                    k = r.get("kind")
                    if ex_ns in given and k != "factor":
                        continue
                    ex_d = ns_to_sh_date(ex_ns)
                    if ex_d > panel_end:
                        continue
                    ka_ns = int(r.get("knownAt") or ex_ns)
                    ka_iso = datetime.fromtimestamp(ka_ns / 1_000_000_000, tz=SHANGHAI).isoformat()
                    if k == "factor":
                        sp = float(r.get("ratio") or 1.0)
                        dv = float(r.get("dividendFactor") or 1.0)
                        if sp > 0 and dv > 0:
                            factor_rows.append(
                                {
                                    "exDate": ex_d,
                                    "splitFactor": sp,
                                    "dividendFactor": dv,
                                    "knownAt": ka_iso,
                                    "knownAtNs": ka_ns,
                                }
                            )
                    elif k in ("split", "stock_dividend"):
                        sp = float(r.get("ratio") or 1.0)
                        if sp > 0:
                            factor_rows.append(
                                {
                                    "exDate": ex_d,
                                    "splitFactor": sp,
                                    "dividendFactor": 1.0,
                                    "knownAt": ka_iso,
                                    "knownAtNs": ka_ns,
                                }
                            )
                    elif k == "cash_dividend" and ex_ns in cash_by_ex and ex_ns not in emitted_cash:
                        emitted_cash.add(ex_ns)
                        pos = bisect.bisect_left(sorted_raw_days, ex_d) - 1
                        if pos >= 0:
                            prev_c = raw_close_by_day[sorted_raw_days[pos]]
                            dv = 1.0 - cash_by_ex[ex_ns] / prev_c
                            if dv > 0:
                                ck = cash_known[ex_ns]
                                ck_iso = datetime.fromtimestamp(
                                    ck / 1_000_000_000, tz=SHANGHAI
                                ).isoformat()
                                factor_rows.append(
                                    {
                                        "exDate": ex_d,
                                        "splitFactor": 1.0,
                                        "dividendFactor": dv,
                                        "knownAt": ck_iso,
                                        "knownAtNs": ck,
                                    }
                                )

            if perturb_after is not None and perturb_idx is not None:
                fut_ex = self.dates[min(T - 1, perturb_idx + 2)]
                factor_rows.append(
                    {
                        "exDate": fut_ex,
                        "splitFactor": 3.5,
                        "dividendFactor": 0.7,
                        "knownAt": f"{fut_ex}T00:00:00+08:00",
                        "knownAtNs": sh_midnight_ns(fut_ex),
                    }
                )

            factor_rows.sort(key=lambda x: x["exDate"])
            self._factor_events_by_iid[iid] = factor_rows

            day_tr_mult = np.ones(T, dtype=np.float64)
            split_events_in_panel: list[tuple[str, int, float]] = []
            for ev in factor_rows:
                ex_d, sp, dv = ev["exDate"], ev["splitFactor"], ev["dividendFactor"]
                if sp != 1.0:
                    split_events_in_panel.append((ex_d, ev["knownAtNs"], sp))
                if ex_d < panel_start:
                    continue
                ti = bisect.bisect_left(self.dates, ex_d)
                while ti < T and ev["knownAtNs"] > self.close_ns[ti]:
                    ti += 1
                if ti < T:
                    day_tr_mult[ti] *= sp / dv
            cum_tr = np.cumprod(day_tr_mult)
            self.tr_close[:, col] = self.raw_close[:, col] * cum_tr
            self.tr_open[:, col] = self.raw_open[:, col] * cum_tr

            # Point-in-time shares (outstanding & float) with zero-lookahead split alignment
            sp_path = MARKET_ROOT / "research/shares" / f"{iid}.json"
            if sp_path.exists():
                sdoc = json.loads(sp_path.read_text(encoding="utf-8"))
                for kind, target_pit, target_eff in (
                    ("outstanding", self.shares_out_pit, self.shares_out_eff),
                    ("float", None, self.shares_flt_eff),
                ):
                    srows = []
                    for r in sdoc.get("rows") or []:
                        if r.get("kind") != kind:
                            continue
                        val = float(r["shares"])
                        if not (math.isfinite(val) and val > 0):
                            continue
                        ka_ns = int(r["knownAt"])
                        rep_d = ns_to_sh_date(int(r["date"]))
                        if perturb_after is not None and ka_ns > sh_close_ns(perturb_after):
                            val *= 2.5
                        srows.append((ka_ns, rep_d, val))
                    if not srows:
                        continue
                    srows.sort(key=lambda x: x[0])
                    ka_arr = np.array([x[0] for x in srows], dtype=np.int64)
                    pos_arr = np.searchsorted(ka_arr, self.close_ns, side="right") - 1
                    valid = pos_arr >= 0
                    if not valid.any():
                        continue
                    vals = np.array([x[2] for x in srows], dtype=np.float64)
                    if target_pit is not None:
                        target_pit[valid, col] = vals[pos_arr[valid]]
                    if not split_events_in_panel:
                        target_eff[valid, col] = vals[pos_arr[valid]]
                    else:
                        eff = vals[pos_arr[valid]].copy()
                        rep_dates = [srows[p][1] for p in pos_arr[valid]]
                        valid_indices = np.flatnonzero(valid)
                        for idx_k, ti in enumerate(valid_indices):
                            d_cur = self.dates[ti]
                            c_ns = self.close_ns[ti]
                            r_d = rep_dates[idx_k]
                            mult = 1.0
                            for ex_d, ev_ka, sp_f in split_events_in_panel:
                                if r_d < ex_d <= d_cur and ev_ka <= c_ns:
                                    mult *= sp_f
                            eff[idx_k] *= mult
                        target_eff[valid, col] = eff

        # Point-in-time CSRC industry classifications
        cls_files = sorted((MARKET_ROOT / "research/classification").glob("market-CN-*.json"))
        snap_known_ns: list[int] = []
        snap_maps: list[dict[str, str]] = []
        for cf in cls_files:
            cdoc = json.loads(cf.read_text(encoding="utf-8"))
            crows = cdoc.get("rows") or []
            if not crows:
                continue
            min_ka = min(int(r["knownAt"]) for r in crows)
            if perturb_after is not None and min_ka > sh_close_ns(perturb_after):
                smap = {r["stock"]: "PERTURBED_IND" for r in crows if r.get("name")}
            else:
                smap = {r["stock"]: str(r["name"]) for r in crows if r.get("name")}
            snap_known_ns.append(min_ka)
            snap_maps.append(smap)
        snap_known_arr = np.array(snap_known_ns, dtype=np.int64)

        self.industry_names: list[str] = []
        ind_name_to_id: dict[str, int] = {}
        self.industry_id = np.full((T, N), -1, dtype=np.int32)

        def code_for_iid_at(iid: str, ts_ns: int) -> str | None:
            for code, cs, ce in id_code_periods.get(iid, ()):
                if cs <= ts_ns and (ce is None or ts_ns < ce):
                    return code
            return inst_meta[iid]["code"]

        S = len(snap_maps)
        snap_ind_id = np.full((S, N), -1, dtype=np.int32)
        for s_idx in range(S):
            smap = snap_maps[s_idx]
            s_ts = snap_known_ns[s_idx]
            for col, iid in enumerate(self.iids):
                code = code_for_iid_at(iid, s_ts)
                ind_name = smap.get(code) if code else None
                if ind_name is None:
                    ind_name = smap.get(inst_meta[iid]["code"])
                if ind_name is not None:
                    if ind_name not in ind_name_to_id:
                        ind_name_to_id[ind_name] = len(self.industry_names)
                        self.industry_names.append(ind_name)
                    snap_ind_id[s_idx, col] = ind_name_to_id[ind_name]

        snap_pos = np.searchsorted(snap_known_arr, self.close_ns, side="right") - 1
        for ti in range(T):
            sp = int(snap_pos[ti])
            if sp >= 0:
                self.industry_id[ti, :] = snap_ind_id[sp, :]

        # Causal daily returns & log market cap
        self.daily_ret = np.full((T, N), np.nan, dtype=np.float64)
        self.daily_ret[1:, :] = self.tr_close[1:, :] / self.tr_close[:-1, :] - 1.0
        with np.errstate(divide="ignore", invalid="ignore"):
            mcap = self.raw_close * self.shares_out_pit
            self.log_size = np.where((mcap > 0) & np.isfinite(mcap), np.log(mcap), np.nan)

        # Point-in-time trailing cash dividends per *current* share.
        #
        # For every cash-dividend event (dividendFactor < 1) the cash per share is prev_raw_close * (1 - dv), where
        # prev_raw_close is the last finite raw close strictly before the ex-date. The event is placed on the first
        # session whose close is >= knownAt, so a dividend only enters the panel once it was publicly known. A cash
        # amount c is paid per share held *before* the ex-date; one such share becomes S(t)/S(ex-) shares at the
        # observation day t (S = cumulative known split multiplier, S(ex-) = value just before the event, which already
        # includes a split paid on the same ex-date). So the trailing cash per current share is
        # ``sum(c_ex * S(ex-)) / S(t)`` over the trailing 242 sessions.
        self.split_cum = np.ones((T, N), dtype=np.float64)
        self.ttm_div = np.full((T, N), np.nan, dtype=np.float64)
        for col, iid in enumerate(self.iids):
            split_mult_day = np.ones(T, dtype=np.float64)
            cash_at_ex = np.zeros(T, dtype=np.float64)  # cash per pre-event share
            col_raw = self.raw_close[:, col]
            for ev in self._factor_events_by_iid[iid]:
                ex_d, sp, dv = ev["exDate"], ev["splitFactor"], ev["dividendFactor"]
                if ex_d < self.dates[0] or ex_d > self.dates[-1]:
                    continue
                ti = bisect.bisect_left(self.dates, ex_d)
                while ti < T and ev["knownAtNs"] > self.close_ns[ti]:
                    ti += 1
                if ti >= T:
                    continue
                split_mult_day[ti] *= sp
                if dv < 1.0:
                    prev_idx = np.flatnonzero(np.isfinite(col_raw[:ti]) & (col_raw[:ti] > 0))
                    if len(prev_idx) == 0:
                        continue
                    cash = float(col_raw[prev_idx[-1]]) * (1.0 - dv)
                    if math.isfinite(cash) and cash > 0:
                        cash_at_ex[ti] += cash
            split_after = np.cumprod(split_mult_day)
            split_before = np.concatenate(([1.0], split_after[:-1]))
            self.split_cum[:, col] = split_after
            roll_sum = (
                pd.Series(cash_at_ex * split_before)
                .rolling(TTM_TRADING_DAYS, min_periods=1)
                .sum()
                .to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                self.ttm_div[:, col] = np.where(
                    (self.raw_close[:, col] > 0) & (split_after > 0), roll_sum / split_after, np.nan
                )

        # Point-in-time fundamentals from research/financials (Route B). For every metric the panel holds, per
        # session close, the value of the latest *known* report (knownAt <= close) with the newest period end, plus
        # that report's period end for staleness checks. Under perturbation every row published after the cutoff is
        # randomised (value and knownAt), which must not change any cross-section at or before the cutoff.
        self.fin: dict[str, np.ndarray] = {
            m: np.full((T, N), np.nan, dtype=np.float64) for m in FINANCIAL_METRICS
        }
        self.fin_period_end = np.full((T, N), np.nan, dtype=np.float64)
        fin_root = MARKET_ROOT / "research" / "financials"
        fin_rng = np.random.default_rng(7) if perturb_after is not None else None
        perturb_cutoff_ns = sh_close_ns(perturb_after) if perturb_after is not None else None
        for col, iid in enumerate(self.iids):
            fpath = fin_root / f"{iid}.json"
            if not fpath.exists():
                continue
            events: dict[str, list[tuple[int, int, float]]] = {
                m: [] for m in FINANCIAL_METRICS.values()
            }  # (knownAt, periodEnd, value)
            for row in json.loads(fpath.read_text(encoding="utf-8")).get("rows") or []:
                metric = row.get("metric")
                if metric not in FINANCIAL_METRICS.values():
                    continue
                known = int(row["knownAt"])
                value = float(row["value"])
                if (
                    fin_rng is not None
                    and perturb_cutoff_ns is not None
                    and known > perturb_cutoff_ns
                ):
                    value = float(fin_rng.normal(0.0, 5.0)) * max(1.0, abs(value))
                    known += int(fin_rng.integers(1, 400) * 86_400 * 1_000_000_000)
                events[metric].append((known, int(row["periodEnd"]), value))
            latest_end = np.full(T, -1, dtype=np.int64)
            for short, metric in FINANCIAL_METRICS.items():
                evs = sorted(events[metric])
                if not evs:
                    continue
                known_arr = np.asarray([e[0] for e in evs], dtype=np.int64)
                pos = np.searchsorted(known_arr, self.close_ns, side="right") - 1
                # running "newest period end wins" over the events in knownAt order
                best_val = np.full(len(evs), np.nan, dtype=np.float64)
                best_end = np.full(len(evs), -1, dtype=np.int64)
                cur_end, cur_val = -1, np.nan
                for k, (_kn, pend, val) in enumerate(evs):
                    if pend >= cur_end:
                        cur_end, cur_val = pend, val
                    best_end[k], best_val[k] = cur_end, cur_val
                valid = pos >= 0
                self.fin[short][valid, col] = best_val[pos[valid]]
                latest_end[valid] = np.maximum(latest_end[valid], best_end[pos[valid]])
            self.fin_period_end[:, col] = np.where(latest_end >= 0, latest_end, np.nan)

    # ── factor panels ────────────────────────────────────────────────────────────────────────────────────────────
    def _turnover_panel(self, shares_kind: str) -> np.ndarray:
        sh = self.shares_flt_eff if shares_kind == "float" else self.shares_out_eff
        active_vol = np.where(
            (self.raw_volume > 0) & np.isfinite(self.raw_close) & (sh > 0), self.raw_volume, np.nan
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            return active_vol / sh

    def _compute_raw_panel(self, spec: CandidateSpec) -> np.ndarray | tuple[np.ndarray, np.ndarray]:
        fk = spec.factor_kind
        p = spec.params

        if fk == "return_reversal":
            lb = int(p.get("lookback", 20))
            close_df = pd.DataFrame(self.tr_close)
            ref = close_df.shift(lb).to_numpy(dtype=np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(ref > 0, -(self.tr_close / ref - 1.0), np.nan)

        if fk == "log_market_cap":
            return self.log_size.copy()

        if fk == "high_proximity":
            lb = int(p.get("lookback", 250))
            close_df = pd.DataFrame(self.tr_close)
            roll_max = (
                close_df.rolling(lb, min_periods=max(20, lb // 2)).max().to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(
                    (roll_max > 0) & (self.tr_close > 0), self.tr_close / roll_max - 1.0, np.nan
                )

        if fk == "volume_ratio":
            sw, lw = int(p.get("short_window", 5)), int(p.get("long_window", 120))
            turn = pd.DataFrame(self._turnover_panel(p.get("shares_kind", "outstanding")))
            short_mean = turn.rolling(sw, min_periods=sw).mean().to_numpy(dtype=np.float64)
            long_mean = (
                turn.rolling(lw, min_periods=max(20, lw // 2)).mean().to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(
                    (short_mean > 0) & (long_mean > 0), np.log(short_mean / long_mean), np.nan
                )

        if fk == "return_skew":
            w = int(p.get("window", 120))
            # Two-pass per-window sample skewness (same G1 definition as pandas/scipy bias=False). pandas' running-sum
            # ``rolling().skew()`` over the full 2,300-row grid returned NaN for a handful of stocks whose windows were
            # complete (floating-point cancellation after a ±10% return leaves the window), which silently shrank the
            # universe; the production engine evaluates each 122-bar window freshly and does not suffer from it.
            return _rolling_skew_robust(self.daily_ret, w, min_periods=max(20, w // 2))

        if fk == "amihud_illiq":
            w = int(p.get("window", 20))
            with np.errstate(divide="ignore", invalid="ignore"):
                amount = self.raw_volume * self.raw_close
                daily = np.where(
                    (amount > 0) & np.isfinite(self.daily_ret),
                    np.abs(self.daily_ret) / amount * 1e8,
                    np.nan,
                )
            return (
                pd.DataFrame(daily)
                .rolling(w, min_periods=max(5, w // 2))
                .mean()
                .to_numpy(dtype=np.float64)
            )

        if fk == "dividend_yield_ttm":
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(
                    (self.raw_close > 0) & np.isfinite(self.ttm_div),
                    self.ttm_div / self.raw_close,
                    np.nan,
                )

        if fk == "rolling_return_std":
            w = int(p["window"])
            return (
                pd.DataFrame(self.daily_ret)
                .rolling(w, min_periods=1)
                .std(ddof=1)
                .to_numpy(dtype=np.float64)
            )

        if fk == "mean_turnover":
            w = int(p["window"])
            min_p = int(p.get("min_periods", max(1, w // 2)))
            use_log = bool(p.get("use_log", False))
            sh_kind = p.get("shares_kind", "outstanding")
            split_adj = bool(p.get("split_adj_shares", True))
            sh = (
                self.shares_flt_eff
                if sh_kind == "float"
                else (self.shares_out_eff if split_adj else self.shares_out_pit)
            )
            active_vol = np.where(
                (self.raw_volume > 0) & np.isfinite(self.raw_close) & (sh > 0),
                self.raw_volume,
                np.nan,
            )
            mean_turn = (
                pd.DataFrame(active_vol / sh)
                .rolling(w, min_periods=min_p)
                .mean()
                .to_numpy(dtype=np.float64)
            )
            if use_log:
                with np.errstate(divide="ignore", invalid="ignore"):
                    return np.where(mean_turn > 0, np.log(mean_turn), np.nan)
            return mean_turn

        if fk == "momentum_skip":
            lb, sk = int(p["lookback"]), int(p["skip"])
            close_df = pd.DataFrame(self.tr_close)
            num = close_df.shift(sk).to_numpy(dtype=np.float64)
            den = close_df.shift(lb).to_numpy(dtype=np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where((num > 0) & (den > 0), num / den - 1.0, np.nan)

        if fk == "risk_adj_momentum":
            lb, sk, vw = int(p["lookback"]), int(p["skip"]), int(p["vol_window"])
            close_df = pd.DataFrame(self.tr_close)
            num = close_df.shift(sk).to_numpy(dtype=np.float64)
            den = close_df.shift(lb).to_numpy(dtype=np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                mom = np.where((num > 0) & (den > 0), num / den - 1.0, np.nan)
            vol = (
                pd.DataFrame(self.daily_ret)
                .rolling(vw, min_periods=max(20, vw // 2))
                .std(ddof=1)
                .to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where((vol > 0) & np.isfinite(vol) & np.isfinite(mom), mom / vol, np.nan)

        if fk == "lowvol_lowturn_composite":
            vw, tw = int(p["vol_window"]), int(p["turn_window"])
            tmin = int(p.get("turn_min_periods", max(1, tw // 2)))
            sh_kind = p.get("shares_kind", "outstanding")
            split_adj = bool(p.get("split_adj_shares", True))
            sh = (
                self.shares_flt_eff
                if sh_kind == "float"
                else (self.shares_out_eff if split_adj else self.shares_out_pit)
            )
            vol_raw = (
                pd.DataFrame(self.daily_ret)
                .rolling(vw, min_periods=1)
                .std(ddof=1)
                .to_numpy(dtype=np.float64)
            )
            active_vol = np.where(
                (self.raw_volume > 0) & np.isfinite(self.raw_close) & (sh > 0),
                self.raw_volume,
                np.nan,
            )
            mean_turn = (
                pd.DataFrame(active_vol / sh)
                .rolling(tw, min_periods=tmin)
                .mean()
                .to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                log_turn_raw = np.where(mean_turn > 0, np.log(mean_turn), np.nan)
            return (vol_raw, log_turn_raw)

        # ── Route A (2026-12-20, non-defensive price-volume styles) ─────────────────────────────────────────────
        close_df = pd.DataFrame(self.tr_close)
        ret_df = pd.DataFrame(self.daily_ret)

        if fk == "sharpe_momentum":
            # (C(t-skip)/C(t-lookback)-1) / Std(ret over the formation window [t-lookback .. t-skip])
            lb, sk = int(p["lookback"]), int(p["skip"])
            vw = lb - sk
            with np.errstate(divide="ignore", invalid="ignore"):
                mom = (close_df.shift(sk) / close_df.shift(lb) - 1.0).to_numpy(dtype=np.float64)
            vol = (
                ret_df.rolling(vw, min_periods=max(20, vw // 2))
                .std(ddof=1)
                .shift(sk)
                .to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where((vol > 0) & np.isfinite(vol) & np.isfinite(mom), mom / vol, np.nan)

        if fk in {"ma_ratio_trend", "ma_vol_trend"}:
            fw, sw = int(p["fast_window"]), int(p["slow_window"])
            ma_f = (
                close_df.rolling(fw, min_periods=min(fw, max(20, fw // 2)))
                .mean()
                .to_numpy(dtype=np.float64)
            )
            ma_s = (
                close_df.rolling(sw, min_periods=max(20, sw // 2)).mean().to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                ratio = np.where((ma_s > 0) & (ma_f > 0), ma_f / ma_s, np.nan)
            if fk == "ma_ratio_trend":
                return ratio - 1.0
            vw = int(p["vol_window"])
            vol = (
                ret_df.rolling(vw, min_periods=max(20, vw // 2))
                .std(ddof=1)
                .to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                return np.where(
                    (vol > 0) & np.isfinite(vol) & np.isfinite(ratio), np.log(ratio) / vol, np.nan
                )

        if fk == "frog_in_the_pan":
            # Ret(t-skip, t-lookback) × PosDaysRatio over the same formation window (magnitude-weighted variant).
            # Variant "id" = Sign(Ret) × (2 × PosDaysRatio − 1) (Da–Gurun–Warachka information discreteness, sign only).
            lb, sk = int(p["lookback"]), int(p["skip"])
            vw = lb - sk
            with np.errstate(divide="ignore", invalid="ignore"):
                mom = (close_df.shift(sk) / close_df.shift(lb) - 1.0).to_numpy(dtype=np.float64)
            up = np.where(
                np.isfinite(self.daily_ret), (self.daily_ret > 0).astype(np.float64), np.nan
            )
            pos_ratio = (
                pd.DataFrame(up)
                .rolling(vw, min_periods=max(20, vw // 2))
                .mean()
                .shift(sk)
                .to_numpy(dtype=np.float64)
            )
            if p.get("variant", "magnitude") == "id":
                with np.errstate(invalid="ignore"):
                    return np.where(
                        np.isfinite(mom) & np.isfinite(pos_ratio),
                        np.sign(mom) * (2.0 * pos_ratio - 1.0),
                        np.nan,
                    )
            with np.errstate(invalid="ignore"):
                return np.where(np.isfinite(mom) & np.isfinite(pos_ratio), mom * pos_ratio, np.nan)

        if fk == "high_lowturn_composite":
            lb, tw = int(p["lookback"]), int(p["turn_window"])
            tmin = int(p.get("turn_min_periods", max(1, tw // 2)))
            sh_kind = p.get("shares_kind", "outstanding")
            split_adj = bool(p.get("split_adj_shares", True))
            sh = (
                self.shares_flt_eff
                if sh_kind == "float"
                else (self.shares_out_eff if split_adj else self.shares_out_pit)
            )
            roll_max = (
                close_df.rolling(lb, min_periods=max(20, lb // 2)).max().to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                high_raw = np.where(
                    (roll_max > 0) & (self.tr_close > 0), self.tr_close / roll_max - 1.0, np.nan
                )
            active_vol = np.where(
                (self.raw_volume > 0) & np.isfinite(self.raw_close) & (sh > 0),
                self.raw_volume,
                np.nan,
            )
            mean_turn = (
                pd.DataFrame(active_vol / sh)
                .rolling(tw, min_periods=tmin)
                .mean()
                .to_numpy(dtype=np.float64)
            )
            with np.errstate(divide="ignore", invalid="ignore"):
                log_turn_raw = np.where(mean_turn > 0, np.log(mean_turn), np.nan)
            return (high_raw, log_turn_raw)

        if fk in FUNDAMENTAL_KINDS:
            return self._fundamental_panels(fk)

        raise ValueError(f"Unsupported factor_kind: {fk}")

    def _fundamental_panels(self, fk: str) -> np.ndarray | tuple[np.ndarray, np.ndarray]:
        """Route B components, point-in-time: valuation denominators use raw close × PIT outstanding shares."""
        with np.errstate(divide="ignore", invalid="ignore"):
            mcap = self.raw_close * self.shares_out_pit
            fresh = np.isfinite(self.fin_period_end) & (
                self.fin_period_end
                >= self.close_ns[:, None] - FINANCIAL_STALENESS_DAYS * 86_400 * 1_000_000_000
            )
            ep = np.where(
                (mcap > 0) & np.isfinite(self.fin["np_ttm"]), self.fin["np_ttm"] / mcap, np.nan
            )
            # book equity = BPS (per share at the report's period end) × shares known at that period end
            bps = self.fin["bps"]
            pe_idx = np.full(bps.shape, -1, dtype=np.int64)
            finite_pe = np.isfinite(self.fin_period_end)
            if finite_pe.any():
                pe_idx[finite_pe] = (
                    np.searchsorted(self.close_ns, self.fin_period_end[finite_pe], side="right") - 1
                )
            rows_idx, cols_idx = np.nonzero(finite_pe & (pe_idx >= 0))
            shares_at_pe = np.full(bps.shape, np.nan, dtype=np.float64)
            shares_at_pe[rows_idx, cols_idx] = self.shares_out_pit[
                pe_idx[rows_idx, cols_idx], cols_idx
            ]
            with np.errstate(divide="ignore", invalid="ignore"):
                book = np.where((bps > 0) & (shares_at_pe > 0), bps * shares_at_pe, np.nan)
                bp = np.where((mcap > 0) & np.isfinite(book), book / mcap, np.nan)
            roe = self.fin["roe_ttm"] / 100.0
            eps = self.fin["eps_ttm"]
            with np.errstate(divide="ignore", invalid="ignore"):
                cfo_to_np = np.where(np.abs(eps) >= 0.01, self.fin["cfo_ttm"] / np.abs(eps), np.nan)
            yoyni = self.fin["yoyni"]
        ep, bp, roe, cfo_to_np, yoyni = (
            np.where(fresh, v, np.nan) for v in (ep, bp, roe, cfo_to_np, yoyni)
        )
        if fk == "value_composite":
            return (ep, bp)
        if fk == "quality_composite":
            return (roe, cfo_to_np)
        if fk == "garp_composite":
            return (roe, ep)
        if fk == "earnings_growth":
            return yoyni
        raise ValueError(f"Unsupported factor_kind: {fk}")

    def eligibility_mask(self, ti: int, warmup_bars: int) -> np.ndarray:
        day_iso = self.dates[ti]
        mask = self.is_member[ti].copy()
        mask &= np.isfinite(self.raw_close[ti]) & (self.raw_close[ti] > 0)
        mask &= np.isfinite(self.raw_volume[ti]) & (self.raw_volume[ti] > 0)
        mask &= self.priced_days_cum[ti] >= NEW_LISTING_DAYS
        if ti < warmup_bars:
            mask[:] = False
        else:
            mask &= self.priced_days_cum[ti - warmup_bars] > 0
        mask &= (self.industry_id[ti] >= 0) & np.isfinite(self.log_size[ti])
        for col in np.flatnonzero(mask):
            ld = self.listed_dates[col]
            if ld is not None and ld > day_iso:
                mask[col] = False
        return mask

    def compute_scores_on_dates(
        self, spec: CandidateSpec, date_indices: list[int]
    ) -> dict[int, tuple[np.ndarray, list[int]]]:
        raw_obj = self._compute_raw_panel(spec)
        N = len(self.iids)
        sign = 1.0 if spec.rank_direction == "asc" else -1.0
        results: dict[int, tuple[np.ndarray, list[int]]] = {}

        for ti in date_indices:
            elig = self.eligibility_mask(ti, spec.warmup_bars)
            elig_cols = np.flatnonzero(elig)
            full_scores = np.full(N, np.nan, dtype=np.float64)
            if len(elig_cols) < 5:
                results[ti] = (full_scores, [])
                continue

            if spec.factor_kind in COMPOSITE_KINDS:
                panels = raw_obj  # type: ignore[misc]
                comps = [panel[ti, elig_cols] for panel in panels]
                ok = np.isfinite(comps[0])
                for arr in comps[1:]:
                    ok &= np.isfinite(arr)
                elig_cols = elig_cols[ok]
                if len(elig_cols) < 5:
                    results[ti] = (full_scores, [])
                    continue
                x = np.zeros(len(elig_cols), dtype=np.float64)
                weights = spec.params.get("weights") or tuple(1.0 / len(comps) for _ in comps)
                # NOTE: never name the component sign ``sign`` — it would shadow the rank-direction sign below and
                # silently invert every ``desc`` composite (found in review of route B, 2026-12-20).
                for arr, (_idx, component_sign), weight in zip(
                    comps, COMPOSITE_KINDS[spec.factor_kind], weights, strict=True
                ):
                    z = _zscore_1d(
                        _mad_clip_1d(arr[ok], mad_scale=MAD_SCALE, k=MAD_K), ddof=ZSCORE_DDOF
                    )
                    x += component_sign * weight * z
                x = _mad_clip_1d(x, mad_scale=MAD_SCALE, k=MAD_K)
                x = _zscore_1d(x, ddof=ZSCORE_DDOF)
            else:
                raw_arr = raw_obj[ti, elig_cols]  # type: ignore[index]
                ok = np.isfinite(raw_arr)
                elig_cols = elig_cols[ok]
                if len(elig_cols) < 5:
                    results[ti] = (full_scores, [])
                    continue
                x = _mad_clip_1d(raw_arr[ok], mad_scale=MAD_SCALE, k=MAD_K)
                x = _zscore_1d(x, ddof=ZSCORE_DDOF)

            inds = [self.industry_names[int(self.industry_id[ti, c])] for c in elig_cols]
            lsizes = self.log_size[ti, elig_cols] if spec.neutralize == "industry+size" else None
            x = _neutralize_1d(x, inds, lsizes)

            finite = np.isfinite(x)
            ranked_cols = elig_cols[finite]
            ranked_vals = x[finite]
            full_scores[ranked_cols] = ranked_vals

            order = sorted(
                range(len(ranked_cols)),
                key=lambda k: (
                    sign * float(ranked_vals[k]),
                    self.symbols[ranked_cols[k]],
                    self.iids[ranked_cols[k]],
                ),
            )
            top_cols = [int(ranked_cols[k]) for k in order[: spec.top_n]]
            results[ti] = (full_scores, top_cols)

        return results


def verify_parity_with_production(
    panel_500: ReadOnlyMarketPanel, spec: CandidateSpec, session_date: str = "2026-12-10"
) -> dict[str, Any]:
    """Bit-level parity of ``spec`` against the stored production watch snapshot on ``session_date``."""
    if not REC_DB.exists():
        return {"checked": False, "reason": "recommendation.sqlite3 not found"}
    conn = sqlite3.connect(f"file:{REC_DB}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT s.payload_json FROM snapshots s JOIN day_slots d ON s.slot_id=d.slot_id "
            "WHERE d.channel='watch' AND d.session_date=? ORDER BY s.revision_no DESC LIMIT 1",
            (session_date,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return {"checked": False, "reason": f"no {session_date} watch snapshot found"}

    payload = json.loads(row[0])
    prod_ranking = {r["instrumentId"]: r["score"] for r in payload["ranking"]}
    prod_top20 = [r["instrumentId"] for r in payload["targets"]]

    ti = panel_500.date_to_idx[session_date]
    scores, top_cols = panel_500.compute_scores_on_dates(spec, [ti])[ti]
    our_top20 = [panel_500.iids[c] for c in top_cols]
    our_ranking = {panel_500.iids[c]: float(scores[c]) for c in np.flatnonzero(np.isfinite(scores))}

    common = sorted(set(prod_ranking) & set(our_ranking))
    diffs = [abs(prod_ranking[iid] - our_ranking[iid]) for iid in common]
    max_diff = max(diffs) if diffs else float("nan")

    cutoff_ns = sh_close_ns("2026-12-10")
    win_start = ti - 250
    pit_max_ret_diff = 0.0
    for c in top_cols[:10]:
        iid = panel_500.iids[c]
        f_dates = [
            panel_500.dates[k]
            for k in range(win_start, ti + 1)
            if np.isfinite(panel_500.raw_close[k, c])
        ]
        f_raw = np.array(
            [panel_500.raw_close[panel_500.date_to_idx[d], c] for d in f_dates], dtype=np.float64
        )
        adj = adjust_close_pit(
            f_dates,
            f_raw,
            panel_500._factor_events_by_iid[iid],
            session_date_iso="2026-12-10",
            cutoff_ns=cutoff_ns,
            adjustment="split_dividend",
        )
        s_pit = pd.Series(adj, index=f_dates).reindex(panel_500.dates[win_start : ti + 1])
        std_pit = float(
            (s_pit / s_pit.shift(1) - 1.0).rolling(250, min_periods=1).std(ddof=1).iloc[-1]
        )
        s_tr = pd.Series(
            panel_500.tr_close[win_start : ti + 1, c], index=panel_500.dates[win_start : ti + 1]
        )
        std_tr = float(
            (s_tr / s_tr.shift(1) - 1.0).rolling(250, min_periods=1).std(ddof=1).iloc[-1]
        )
        pit_max_ret_diff = max(pit_max_ret_diff, abs(std_pit - std_tr))

    return {
        "checked": True,
        "sessionDate": session_date,
        "candidateId": spec.candidate_id,
        "prodRanked": len(prod_ranking),
        "ourRanked": len(our_ranking),
        "commonRanked": len(common),
        "maxScoreDiff": max_diff,
        "top20ExactOrderMatch": our_top20 == prod_top20,
        "top20SetOverlap": len(set(our_top20) & set(prod_top20)),
        "pitVsCausalStdMaxDiff": pit_max_ret_diff,
    }


def verify_zero_lookahead(
    panel_clean: ReadOnlyMarketPanel, specs: list[CandidateSpec], test_date: str = "2024-06-28"
) -> dict[str, Any]:
    panel_perturbed = ReadOnlyMarketPanel(
        panel_clean.index_symbol,
        panel_start=panel_clean.panel_start,
        panel_end=panel_clean.panel_end,
        perturb_after=test_date,
    )
    ti = panel_clean.date_to_idx[test_date]
    checks = {}
    all_pass = True
    for spec in specs:
        if spec.index_symbol != panel_clean.index_symbol:
            continue
        s1, top1 = panel_clean.compute_scores_on_dates(spec, [ti])[ti]
        s2, top2 = panel_perturbed.compute_scores_on_dates(spec, [ti])[ti]
        both_nan = np.isnan(s1) & np.isnan(s2)
        equal_vals = bool(np.all(both_nan | (s1 == s2)))
        same_top = top1 == top2
        all_pass = all_pass and equal_vals and same_top
        checks[spec.candidate_id] = {"bitExactScores": equal_vals, "sameTopN": same_top}
    return {"testDate": test_date, "allBitExact": all_pass, "details": checks}


def month_end_signal_indices(
    dates: list[str], start_ym: str = "2018-12", end_ym: str = "2026-11"
) -> list[int]:
    by_ym: dict[str, int] = {}
    for idx, d in enumerate(dates):
        ym = d[:7]
        if start_ym <= ym <= end_ym:
            by_ym[ym] = idx
    return [idx for ym, idx in sorted(by_ym.items()) if idx + 1 < len(dates)]


def compute_rank_ic_stats(
    panel: ReadOnlyMarketPanel,
    scores_by_ti: dict[int, tuple[np.ndarray, list[int]]],
    rank_direction: str,
    holding: int = 20,
    delay: int = 1,
) -> dict[str, float]:
    T, _ = panel.tr_close.shape
    sign = -1.0 if rank_direction == "asc" else 1.0
    ics: list[float] = []
    for ti in sorted(scores_by_ti):
        t_enter = ti + delay
        t_exit = ti + delay + holding
        if t_exit >= T:
            continue
        scores, _ = scores_by_ti[ti]
        c_enter = panel.tr_close[t_enter]
        c_exit = panel.tr_close[t_exit]
        valid = (
            np.isfinite(scores)
            & np.isfinite(c_enter)
            & (c_enter > 0)
            & np.isfinite(c_exit)
            & (c_exit > 0)
        )
        if int(valid.sum()) < 20:
            continue
        fwd_ret = c_exit[valid] / c_enter[valid] - 1.0
        sig = sign * scores[valid]
        corr, _ = stats.spearmanr(sig, fwd_ret)
        if math.isfinite(corr):
            ics.append(float(corr))
    if len(ics) < 2:
        return {
            "mean": float("nan"),
            "std": float("nan"),
            "icir": float("nan"),
            "tstat": float("nan"),
            "win_rate": float("nan"),
            "n": len(ics),
        }
    arr = np.asarray(ics, dtype=np.float64)
    mean = float(np.mean(arr))
    std = float(np.std(arr, ddof=1))
    icir = mean / std if std > 0 else float("nan")
    tstat = mean / (std / math.sqrt(len(arr))) if std > 0 else float("nan")
    return {
        "mean": mean,
        "std": std,
        "icir": icir,
        "tstat": tstat,
        "win_rate": float(np.mean(arr > 0)),
        "n": len(arr),
    }


def simulate_monthly_portfolio(
    panel: ReadOnlyMarketPanel,
    rebalance_targets: dict[int, list[int]],
    *,
    apply_costs: bool = True,
) -> dict[str, Any]:
    sig_indices = sorted(rebalance_targets)
    start_ti = sig_indices[0] + 1
    end_ti = len(panel.dates) - 1
    exec_map: dict[int, list[int]] = {
        ti + 1: rebalance_targets[ti] for ti in sig_indices if ti + 1 <= end_ti
    }

    T_sim = end_ti - start_ti + 1
    sim_dates = panel.dates[start_ti : end_ti + 1]
    nav = np.ones(T_sim, dtype=np.float64)
    daily_rets = np.zeros(T_sim, dtype=np.float64)
    monthly_one_way_turnovers: list[float] = []
    untradable_buy_events = 0
    untradable_sell_events = 0

    weights: dict[int, float] = {}
    cash = 1.0
    cur_nav = 1.0

    for step, ti in enumerate(range(start_ti, end_ti + 1)):
        day_iso = panel.dates[ti]
        prev_nav = cur_nav

        if ti in exec_map:
            if weights:
                new_val = cash
                updated_w: dict[int, float] = {}
                for c, w in weights.items():
                    c_prev, o_now = panel.tr_close[ti - 1, c], panel.tr_open[ti, c]
                    v = (
                        w * (o_now / c_prev)
                        if (np.isfinite(c_prev) and c_prev > 0 and np.isfinite(o_now) and o_now > 0)
                        else w
                    )
                    updated_w[c] = v
                    new_val += v
                if new_val > 0:
                    cur_nav *= new_val
                    weights = {c: v / new_val for c, v in updated_w.items()}
                    cash /= new_val

            targets = exec_map[ti]
            tradable_targets = [
                c
                for c in targets
                if np.isfinite(panel.tr_open[ti, c])
                and panel.tr_open[ti, c] > 0
                and np.isfinite(panel.raw_volume[ti, c])
                and panel.raw_volume[ti, c] > 0
            ]
            untradable_buy_events += len(targets) - len(tradable_targets)

            frozen_w: dict[int, float] = {}
            for c, w in weights.items():
                is_tradable = (
                    np.isfinite(panel.tr_open[ti, c])
                    and panel.tr_open[ti, c] > 0
                    and np.isfinite(panel.raw_volume[ti, c])
                    and panel.raw_volume[ti, c] > 0
                )
                if not is_tradable and c not in tradable_targets:
                    frozen_w[c] = w
                    untradable_sell_events += 1

            frozen_total = sum(frozen_w.values())
            alloc_budget = max(0.0, 1.0 - frozen_total)
            target_w: dict[int, float] = dict(frozen_w)
            if tradable_targets and alloc_budget > 0:
                per_stock = alloc_budget / len(tradable_targets)
                for c in tradable_targets:
                    target_w[c] = target_w.get(c, 0.0) + per_stock

            all_cols = set(weights) | set(target_w)
            buys = sum(max(0.0, target_w.get(c, 0.0) - weights.get(c, 0.0)) for c in all_cols)
            sells = sum(max(0.0, weights.get(c, 0.0) - target_w.get(c, 0.0)) for c in all_cols)
            if step > 0:
                monthly_one_way_turnovers.append(0.5 * (buys + sells))

            if apply_costs:
                stamp = STAMP_DUTY_PRE if day_iso < STAMP_DUTY_CUTOFF else STAMP_DUTY_POST
                cost_frac = buys * (COMMISSION_RATE + SLIPPAGE_RATE) + sells * (
                    COMMISSION_RATE + SLIPPAGE_RATE + stamp
                )
                cur_nav *= 1.0 - cost_frac

            weights = {c: w for c, w in target_w.items() if w > 1e-12}
            cash = max(0.0, 1.0 - sum(weights.values()))

            if weights:
                new_val = cash
                updated_w = {}
                for c, w in weights.items():
                    o_now, c_now = panel.tr_open[ti, c], panel.tr_close[ti, c]
                    v = (
                        w * (c_now / o_now)
                        if (np.isfinite(o_now) and o_now > 0 and np.isfinite(c_now) and c_now > 0)
                        else w
                    )
                    updated_w[c] = v
                    new_val += v
                if new_val > 0:
                    cur_nav *= new_val
                    weights = {c: v / new_val for c, v in updated_w.items()}
                    cash /= new_val
        else:
            if weights:
                new_val = cash
                updated_w = {}
                for c, w in weights.items():
                    c_prev, c_now = panel.tr_close[ti - 1, c], panel.tr_close[ti, c]
                    v = (
                        w * (c_now / c_prev)
                        if (np.isfinite(c_prev) and c_prev > 0 and np.isfinite(c_now) and c_now > 0)
                        else w
                    )
                    updated_w[c] = v
                    new_val += v
                if new_val > 0:
                    cur_nav *= new_val
                    weights = {c: v / new_val for c, v in updated_w.items()}
                    cash /= new_val

        nav[step] = cur_nav
        daily_rets[step] = (cur_nav / prev_nav - 1.0) if prev_nav > 0 else 0.0

    return {
        "dates": sim_dates,
        "nav": nav,
        "daily_ret": daily_rets,
        "ann_one_way_turnover": float(np.mean(monthly_one_way_turnovers) * 12.0)
        if monthly_one_way_turnovers
        else 0.0,
        "untradable_buy_events": untradable_buy_events,
        "untradable_sell_events": untradable_sell_events,
    }


def compute_perf_metrics(
    dates: list[str], nav: np.ndarray, daily_ret: np.ndarray
) -> dict[str, float]:
    d0 = date.fromisoformat(dates[0])
    d1 = date.fromisoformat(dates[-1])
    years = max((d1 - d0).days / 365.25, 1.0 / 365.25)
    cagr = (float(nav[-1]) ** (1.0 / years) - 1.0) if nav[-1] > 0 else -1.0
    std_d = float(np.std(daily_ret, ddof=1)) if len(daily_ret) > 1 else float("nan")
    mean_d = float(np.mean(daily_ret))
    ann_vol = std_d * math.sqrt(TRADING_DAYS_PER_YEAR) if math.isfinite(std_d) else float("nan")
    sharpe_0 = (mean_d / std_d * math.sqrt(TRADING_DAYS_PER_YEAR)) if std_d > 0 else float("nan")
    sharpe_2 = (
        ((mean_d - 0.02 / TRADING_DAYS_PER_YEAR) / std_d * math.sqrt(TRADING_DAYS_PER_YEAR))
        if std_d > 0
        else float("nan")
    )
    curve = np.concatenate(([1.0], nav))
    peak = np.maximum.accumulate(curve)
    max_dd = float(np.min(curve / peak - 1.0))
    calmar = (cagr / abs(max_dd)) if max_dd < 0 else float("nan")
    return {
        "total_ret": float(nav[-1] - 1.0),
        "cagr": cagr,
        "ann_vol": ann_vol,
        "sharpe_rf0": sharpe_0,
        "sharpe_rf2": sharpe_2,
        "max_dd": max_dd,
        "calmar": calmar,
        "years": years,
    }


def subperiod_metrics(
    dates: list[str], nav: np.ndarray, daily_ret: np.ndarray, start_d: str, end_d: str
) -> dict[str, float]:
    idx = [i for i, d in enumerate(dates) if start_d <= d <= end_d]
    if len(idx) < 5:
        return {
            "total_ret": float("nan"),
            "cagr": float("nan"),
            "sharpe_rf0": float("nan"),
            "max_dd": float("nan"),
        }
    i0, i1 = idx[0], idx[-1]
    base = nav[i0 - 1] if i0 > 0 else 1.0
    return compute_perf_metrics(dates[i0 : i1 + 1], nav[i0 : i1 + 1] / base, daily_ret[i0 : i1 + 1])


def compute_quintile_cagrs(
    panel: ReadOnlyMarketPanel,
    monthly_scores: dict[int, tuple[np.ndarray, list[int]]],
    rank_direction: str,
) -> list[float]:
    sign = 1.0 if rank_direction == "asc" else -1.0
    out = []
    for q in range(5):
        q_targets: dict[int, list[int]] = {}
        for ti, (arr, _top) in monthly_scores.items():
            cols = np.flatnonzero(np.isfinite(arr))
            order = sorted(
                cols, key=lambda c: (sign * float(arr[c]), panel.symbols[c], panel.iids[c])
            )
            n = len(order)
            q_targets[ti] = order[int(n * q / 5) : int(n * (q + 1) / 5)]
        sim = simulate_monthly_portfolio(panel, q_targets, apply_costs=False)
        out.append(compute_perf_metrics(sim["dates"], sim["nav"], sim["daily_ret"])["cagr"])
    return out


def index_benchmark_cagr(
    panel: ReadOnlyMarketPanel, start_d: str, end_d: str
) -> tuple[float, str, str]:
    valid = [
        (i, panel.dates[i], panel.index_close[i])
        for i in range(len(panel.dates))
        if start_d <= panel.dates[i] <= end_d and np.isfinite(panel.index_close[i])
    ]
    if len(valid) < 2:
        return float("nan"), start_d, end_d
    i0 = valid[0][0]
    base_close = (
        panel.index_close[i0 - 1]
        if (i0 > 0 and np.isfinite(panel.index_close[i0 - 1]))
        else valid[0][2]
    )
    d0, d1 = date.fromisoformat(valid[0][1]), date.fromisoformat(valid[-1][1])
    years = max((d1 - d0).days / 365.25, 1.0 / 365.25)
    return (float(valid[-1][2] / base_close) ** (1.0 / years) - 1.0), valid[0][1], valid[-1][1]
