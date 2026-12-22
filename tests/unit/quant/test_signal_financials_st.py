"""Quant native financials/st point-in-time channel, causal factor library and G07 checks (QAC-1215)."""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from modules.quant.backend import data_freeze, freeze_extras
from modules.quant.backend import signal_runs as SR_BE
from modules.quant.native import capabilities as CAP
from modules.quant.native.signal_engine import (
    SignalCodeData,
    SignalPanel,
    check_signal_lookahead,
    parse_financials_extra,
    parse_st_extra,
)
from scripts import quant_multifactor_lib as LIB
from tests.unit.test_quant_edit_protection import research
from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

DAY_MS = 86_400_000


def _ms(ts: str | pd.Timestamp) -> int:
    stamp = pd.Timestamp(ts)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("UTC")
    else:
        stamp = stamp.tz_localize("UTC")
    return int(stamp.value // 1_000_000)


def _ns_str(ms: int) -> str:
    return str(int(ms) * 1_000_000)


def _quarter_ends(start_year: int, end_year: int) -> list[pd.Timestamp]:
    out = []
    for year in range(start_year, end_year + 1):
        for month, day in ((3, 31), (6, 30), (9, 30), (12, 31)):
            out.append(pd.Timestamp(f"{year}-{month:02d}-{day:02d}", tz="UTC"))
    return out


def _period_kind(ts: pd.Timestamp) -> str:
    return {3: "Q1", 6: "H1", 9: "9M", 12: "FY"}[ts.month]


def _make_fin_panel(*, n_days: int = 320, n_cols: int = 12) -> SignalPanel:
    """Synthetic daily panel with industries, PIT financials and ST rows covering every factor."""
    rng = np.random.default_rng(20261223)
    dates = pd.bdate_range("2023-01-02", periods=n_days, tz="UTC")
    labels = dates.as_unit("ms").asi8
    cols = [f"S{i:02d}" for i in range(n_cols)]
    rets = rng.normal(0.0002, 0.014, (n_days, n_cols))
    closes = 20.0 * np.exp(np.cumsum(rets, axis=0))
    opens = closes * np.exp(rng.normal(0.0, 0.004, (n_days, n_cols)))
    highs = np.maximum(opens, closes) * 1.01
    lows = np.minimum(opens, closes) * 0.99
    volumes = np.exp(rng.normal(12.0, 0.35, (n_days, n_cols)))
    turnovers = ((lows + highs) * 0.5) * volumes

    rows = []
    for t_i, lbl in enumerate(labels):
        close_ms = int(lbl) + 7 * 3_600_000
        for c_i, col in enumerate(cols):
            rows.append({
                "time": int(lbl),
                "openAt": int(lbl),
                "closeAt": close_ms,
                "knownAt": close_ms,
                "label": int(lbl),
                "sessionDate": str(dates[t_i].date()),
                "column": col,
                "instrumentId": f"CN:{col}",
                "open": float(opens[t_i, c_i]),
                "high": float(highs[t_i, c_i]),
                "low": float(lows[t_i, c_i]),
                "close": float(closes[t_i, c_i]),
                "volume": float(volumes[t_i, c_i]),
                "turnover": float(turnovers[t_i, c_i]),
                "mp": 1.0,
                "mv": 1.0,
            })
    bars = pd.DataFrame(rows)
    industries = ["Tech", "Fin", "Energy"]
    instruments = [{
        "instrumentId": f"CN:{col}", "displaySymbol": col, "symbol": col, "column": col,
        "assetClass": "equity", "calendarId": "XSHG", "currency": "CNY",
    } for col in cols]
    info = {
        "timeframe": "1d", "annualization": 252,
        "instruments": instruments,
        "coverage": {"requested": n_cols, "used": n_cols, "droppedTotal": 0,
                     "start": str(dates[0].date()), "end": str(dates[-1].date())},
    }
    panel = SignalPanel.from_bars(bars, info, adjustment="raw")
    panel.shares = np.tile(np.linspace(1e8, 5e8, n_cols), (n_days, 1))
    panel.industry = pd.DataFrame(
        np.tile(np.array(industries * ((n_cols + 2) // 3))[:n_cols], (n_days, 1)),
        index=dates, columns=cols,
    )

    periods = _quarter_ends(2021, 2024)
    financials: dict[str, list[dict]] = {}
    for c_i, col in enumerate(cols):
        if col == "S04":
            continue  # completely missing fundamentals + ST
        rows_fin: list[dict] = []
        for p_i, end in enumerate(periods):
            kind = _period_kind(end)
            known_ms = _ms(end + pd.Timedelta(days=30))
            if col == "S07" and end > pd.Timestamp("2022-03-31", tz="UTC"):
                continue  # only one stale report (>270d old by the panel)
            base = 5.0 + c_i * 0.3 + p_i * 0.05
            np_ttm = base
            np_ytd = base * 0.8
            cfo = 1.0 + c_i * 0.05
            eps = 0.5 + c_i * 0.01
            bps = 8.0 + c_i * 0.2
            yoyni = 10.0 + c_i + p_i * 1.5
            roe = 6.0 + c_i * 0.2 + (p_i % 4) * 0.4
            yoyor = 8.0 + c_i * 0.4 + p_i * 0.9
            if col == "S01":
                np_ttm, np_ytd = -2.0 - p_i * 0.1, -1.0
            elif col == "S02":
                if end >= pd.Timestamp("2023-09-30", tz="UTC"):
                    cfo = -0.8
            elif col == "S03":
                cfo = -5.0
                eps = 1.0
                bps = 10.0
            elif col == "S07":
                np_ttm, np_ytd = -9.0, -8.0  # negative but stale: must not trigger HARD_FILTER
            elif col == "S08":
                bps = 0.001  # micro BPS denominator must be floored at 1.0
            values = {
                "em:PARENT_NETPROFIT_TTM": np_ttm,
                "em:PARENT_NETPROFIT": np_ytd,
                "em:MGJYXJJE_TTM": cfo,
                "em:BASIC_EPS_TTM": eps,
                "em:BPS": bps,
                "em:YOYNI": yoyni,
                "em:WEIGHTAVG_ROE_TTM": roe,
                "em:YOYOR": yoyor,
            }
            for metric, value in values.items():
                rows_fin.append({
                    "metric": metric,
                    "periodEnd": _ms(end),
                    "periodKind": kind,
                    "value": float(value),
                    "knownAt": int(known_ms),
                })
        # A row without knownAt must be dropped rather than treated as known at t=0.
        rows_fin.append({"metric": "em:YOYNI", "periodEnd": _ms(periods[0]), "periodKind": "Q1", "value": 999.0})
        financials[col] = rows_fin

    # ST rows: S00 becomes ST on the last 10 bars; S09 was ST in the middle; S01 known non-ST early.
    st_rows: dict[str, list[dict]] = {}
    for col in cols:
        if col == "S04":
            continue
        entries = [{
            "date": _ms(dates[0]),
            "isST": False,
            "knownAt": _ms(dates[0]) + 7 * 3_600_000,
        }]
        if col == "S00":
            entries.append({"date": _ms(dates[-10]), "isST": True, "knownAt": _ms(dates[-10]) + 7 * 3_600_000})
        if col == "S09":
            entries.append({"date": _ms(dates[180]), "isST": True, "knownAt": _ms(dates[180]) + 7 * 3_600_000})
            entries.append({"date": _ms(dates[200]), "isST": False, "knownAt": _ms(dates[200]) + 7 * 3_600_000})
        st_rows[col] = entries

    panel.financials = {
        col: [{**row, "knownAt": int(row["knownAt"])} for row in rows_fin if "knownAt" in row]
        for col, rows_fin in financials.items()
    }
    grid = np.full((n_days, n_cols), None, dtype=object)
    for c_i, col in enumerate(cols):
        entries = sorted(st_rows.get(col, []), key=lambda r: (r["knownAt"], r["date"]))
        for t_i in range(n_days):
            close_ms = int(panel.close_times[t_i])
            eligible = [e for e in entries if e["knownAt"] <= close_ms and e["date"] <= int(labels[t_i]) + DAY_MS - 1]
            if eligible:
                best = max(eligible, key=lambda e: (e["date"], e["knownAt"]))
                grid[t_i, c_i] = bool(best["isST"])
    panel.st = pd.DataFrame(grid, index=dates, columns=cols).astype("boolean")
    return panel


def test_required_signal_extras_detects_financials_and_st_only_when_referenced():
    plain = "def compute(data):\n    return data.close.pct_change(5)\n"
    assert CAP.required_signal_extras({"mode": "code"}, code_text=plain) == []
    fin = "def compute(data):\n    rows = data.financials\n    return data.close\n"
    assert CAP.required_signal_extras({"mode": "code"}, code_text=fin) == ["financials"]
    st = "def compute(data):\n    flag = data.st\n    return data.close\n"
    assert CAP.required_signal_extras({"mode": "code"}, code_text=st) == ["st"]
    both = "def compute(data):\n    return data.close + (1 if data.financials else 0) + (1 if data.st is not None else 0)\n"
    assert set(CAP.required_signal_extras({"mode": "code"}, code_text=both)) == {"financials", "st"}
    # Words containing "st" must not trigger ST fetching.
    assert CAP.required_signal_extras({"mode": "code"}, code_text="def compute(data):\n    first_cost = 1\n    return data.close\n") == []
    assert set(CAP.required_signal_extras({"mode": "formula", "formula": "CSRank($close)"})) == set()
    assert "financials" in data_freeze.EXTRA_KINDS


def test_freeze_auxiliaries_financials_request_omits_start_and_groups_by_instrument():
    class _FakeCtx:
        def __init__(self):
            self.requests = []

        async def call(self, name, args):
            self.requests.append((name, copy.deepcopy(args)))
            columns = [{"name": n} for n in ("instrumentId", "metric", "periodEnd", "periodKind", "value", "unit",
                                              "currency", "knownAt", "revision")]
            row = ["vi2_a", "em:YOYNI", _ns_str(_ms("2024-03-31")), "Q1", "1.5", "%", None,
                   _ns_str(_ms("2024-04-30")), 0]
            return {"meta": [{"instrumentId": "vi2_a", "revision": 1}], "unmapped": 0, "total": 1,
                    "columns": columns, "rows": [row], "nextCursor": None, "note": None}

    async def run():
        ctx = _FakeCtx()
        info = {
            "instruments": [{"instrumentId": "vi2_a", "column": "A", "adjustmentEligible": True, "marketType": "spot"}],
            "coverage": {"start": "2024-01-01", "end": "2024-12-31"},
            "revisions": {"vi2_a": {}},
        }
        window = {"start": "2024-01-01", "end": "2024-12-31", "asOf": "2025-01-01T00:00:00+00:00"}
        extras = await freeze_extras.freeze_auxiliaries(
            ctx, ["financials"], info, window, "1d", strategy=None, allocation=None, fill="none",
        )
        assert len(ctx.requests) == 1
        name, args = ctx.requests[0]
        assert name == "market.read_research"
        assert args["data"] == "financials"
        assert "start" not in args, "financials must omit start so pre-window reports carry forward via asOf"
        assert args["fill"] == "none" and args["symbols"] == ["vi2_a"]
        assert extras["financials"]["kind"] == "financials"
        grouped = extras["financials"]["byInstrument"]["vi2_a"]
        assert grouped[0]["metric"] == "em:YOYNI"
        assert info["revisions"]["vi2_a"]["financials"]["revision"] == 1

    asyncio.run(run())


def test_freeze_financials_and_st_extras_load_gate_and_truncate(tmp_path: Path):
    bars, info = _make_bars_and_info(n_days=30, cols=["S00", "S01"], timeframe="1d")
    close_times = bars.groupby("label")["closeAt"].max().to_numpy()
    known_early = int(close_times[10])
    known_late = int(close_times[-1]) + 5 * DAY_MS
    fin_payload = {
        "kind": "financials",
        "byInstrument": {
            "US:S00": [
                {"instrumentId": "US:S00", "metric": "em:PARENT_NETPROFIT_TTM", "periodEnd": _ns_str(known_early - 40 * DAY_MS),
                 "periodKind": "FY", "value": "12.5", "knownAt": _ns_str(known_early)},
                {"instrumentId": "US:S00", "metric": "em:PARENT_NETPROFIT_TTM", "periodEnd": _ns_str(known_early + 10 * DAY_MS),
                 "periodKind": "Q1", "value": "99.0", "knownAt": _ns_str(known_late)},
            ],
            "US:S01": [
                {"instrumentId": "US:S01", "metric": "em:YOYNI", "periodEnd": _ns_str(known_early - 40 * DAY_MS),
                 "periodKind": "FY", "value": "3.0"},  # missing knownAt -> dropped
            ],
        },
        "items": [],
    }
    st_payload = {
        "kind": "st",
        "byInstrument": {
            "US:S00": [
                {"instrumentId": "US:S00", "date": _ns_str(int(close_times[0])), "isST": False, "knownAt": _ns_str(int(close_times[0]))},
                {"instrumentId": "US:S00", "date": _ns_str(int(close_times[20])), "isST": True, "knownAt": _ns_str(int(close_times[20]))},
            ],
        },
        "items": [],
    }
    with research(tmp_path) as svc:
        committed = svc.freeze_store.write_freeze(
            fingerprint_payload={"test": "fin_st"},
            timeframe="1d",
            start_date=info["coverage"]["start"],
            end_date=info["coverage"]["end"],
            bars=bars,
            info=info,
            extras={"financials": fin_payload, "st": st_payload},
        )
        panel = SR_BE._load_freeze_panel(svc, committed["freezeId"])
        assert panel.financials is not None
        rows = panel.financials["S00"]
        assert len(rows) == 2
        assert rows[0]["metric"] == "em:PARENT_NETPROFIT_TTM"
        assert rows[0]["value"] == pytest.approx(12.5)
        assert rows[0]["knownAt"] == known_early and rows[0]["periodEnd"] == known_early - 40 * DAY_MS
        assert "S01" not in panel.financials  # row missing knownAt was dropped
        assert panel.st is not None and panel.st.shape == (len(panel.dates), 2)
        row20 = int(np.searchsorted(panel.close_times, close_times[20]))
        assert bool(panel.st.iloc[row20, 0]) is True
        assert bool(panel.st.iloc[0, 0]) is False
        assert pd.isna(panel.st.iloc[0, 1])

        # truncate filters financials strictly by knownAt <= close_times[cut-1] and slices st.
        cut = 15
        trunc = panel.truncate(cut)
        cutoff_ms = int(panel.close_times[cut - 1])
        assert all(int(row["knownAt"]) <= cutoff_ms for row in trunc.financials.get("S00", []))
        assert len(trunc.financials["S00"]) == 1
        assert trunc.st.shape[0] == cut
        assert bool(trunc.st.iloc[0, 0]) is False  # earlier known non-ST remains; later ST row beyond cut removed

        code_data = SignalCodeData(panel)
        assert code_data.financials["S00"][0]["metric"] == "em:PARENT_NETPROFIT_TTM"
        assert code_data.st is not None and code_data.st.shape == panel.st.shape
        # Returned copies cannot mutate the panel's stored rows.
        code_data.financials["S00"][0]["value"] = -1.0
        assert panel.financials["S00"][0]["value"] == pytest.approx(12.5)


def test_parse_financials_and_st_extra_drop_missing_known_at_and_keep_causality():
    dates = pd.date_range("2024-01-02", periods=4, tz="UTC")
    close_times = (dates.as_unit("ms").asi8 + 7 * 3_600_000)
    info = {"instruments": [{"instrumentId": "i1", "column": "A"}, {"instrumentId": "i2", "column": "B"}]}
    fin = parse_financials_extra(
        {"byInstrument": {"i1": [
            {"metric": "em:YOYNI", "periodEnd": _ns_str(close_times[0] - DAY_MS), "periodKind": "FY",
             "value": 1.0, "knownAt": _ns_str(close_times[2])},
            {"metric": "em:YOYNI", "periodEnd": _ns_str(close_times[0] - DAY_MS), "periodKind": "FY", "value": 9.0},
        ]}},
        dates, ["A", "B"], info, close_times=close_times,
    )
    assert list(fin) == ["A"] and len(fin["A"]) == 1 and fin["A"][0]["knownAt"] == int(close_times[2])
    st = parse_st_extra(
        {"byInstrument": {"i2": [
            {"date": _ns_str(int(close_times[1])), "isST": True, "knownAt": _ns_str(int(close_times[1]))},
            {"date": _ns_str(int(close_times[3])), "isST": False, "knownAt": _ns_str(int(close_times[3]))},
        ]}},
        dates, ["A", "B"], info, close_times=close_times,
    )
    assert st is not None and pd.isna(st.iloc[0]["B"])
    assert bool(st.iloc[1]["B"]) is True and bool(st.iloc[2]["B"]) is True
    assert bool(st.iloc[3]["B"]) is False
    assert pd.isna(st.iloc[3]["A"])


def test_from_bars_forwards_financials_and_st_and_truncate_handles_known_at_variants():
    bars, info = _make_bars_and_info(n_days=20, cols=["S00", "S01"], timeframe="1d")
    panel = SignalPanel.from_bars(
        bars, info,
        financials={"S00": [{"metric": "em:YOYNI", "periodEnd": 1, "periodKind": "FY", "value": 1.0,
                             "knownAt": int(bars["closeAt"].iloc[0])}]},
        st=pd.DataFrame(False, index=pd.to_datetime(sorted(bars["label"].unique()), unit="ms", utc=True),
                        columns=["S00", "S01"], dtype="boolean"),
    )
    assert panel.financials is not None and panel.financials["S00"][0]["value"] == 1.0
    assert panel.st is not None and panel.st.shape == panel.shape

    # truncate: drop missing knownAt, accept nanosecond knownAt strings, drop rows after cutoff.
    base = _make_fin_panel(n_days=30, n_cols=2)
    cut = 12
    cutoff_ms = int(base.close_times[cut - 1])
    base.financials["S00"] = [
        {"metric": "em:YOYNI", "periodEnd": 1, "periodKind": "FY", "value": 1.0},  # missing knownAt -> drop
        {"metric": "em:YOYNI", "periodEnd": 1, "periodKind": "FY", "value": 2.0,
         "knownAt": _ns_str(cutoff_ms - 1)},  # ns string before cutoff -> keep
        {"metric": "em:YOYNI", "periodEnd": 1, "periodKind": "FY", "value": 3.0,
         "knownAt": _ns_str(cutoff_ms + 1)},  # ns string after cutoff -> drop
    ]
    trunc = base.truncate(cut)
    assert [row["value"] for row in trunc.financials["S00"]] == [2.0]
    assert all(LIB._to_ms(row["knownAt"]) <= cutoff_ms for row in trunc.financials["S00"])


def test_parse_st_extra_xshg_timezone_and_future_date_gate():
    from modules.market.backend import calendars
    from modules.market.backend.common import ns_of_date

    day_texts = ["2024-01-02", "2024-01-03", "2024-01-04"]
    days = np.asarray(day_texts, dtype="datetime64[D]")
    local_midnights = calendars.local_midnight("XSHG", days)
    session_closes = calendars.session_closes("XSHG", days)
    dates = pd.to_datetime(local_midnights, unit="ns", utc=True)
    close_times = session_closes // 1_000_000
    info = {"instruments": [{"instrumentId": f"i{i}", "column": col}
                            for i, col in enumerate(["LOCAL", "UTC", "CLOSE", "FUTURE"])]}
    day_ns = int(local_midnights[1])
    extra = {
        "byInstrument": {
            "i0": [{"date": str(day_ns), "isST": True, "knownAt": str(day_ns)}],
            "i1": [{"date": str(ns_of_date("2024-01-03")), "isST": True, "knownAt": str(ns_of_date("2024-01-03"))}],
            "i2": [{"date": str(int(session_closes[1])), "isST": True, "knownAt": str(int(session_closes[1]))}],
            "i3": [{"date": str(int(local_midnights[2])), "isST": True, "knownAt": str(int(local_midnights[2]))}],
        },
        "items": [],
    }
    st = parse_st_extra(extra, dates, ["LOCAL", "UTC", "CLOSE", "FUTURE"], info, close_times=close_times)
    assert st is not None
    # All three same-day date conventions must be visible on 2024-01-03 (row 1), not one day later.
    for col in ("LOCAL", "UTC", "CLOSE"):
        assert pd.isna(st.iloc[0][col])
        assert bool(st.iloc[1][col]) is True
        assert bool(st.iloc[2][col]) is True
    # Future observation date (2024-01-04) must not leak back to 2024-01-03.
    assert pd.isna(st.iloc[0]["FUTURE"]) and pd.isna(st.iloc[1]["FUTURE"])
    assert bool(st.iloc[2]["FUTURE"]) is True


def test_dynamic_member_mask_filters_cross_sections_and_preserves_own_history():
    panel = _make_fin_panel()
    # S11 joins the pool late (future inclusion); S10 leaves at row 300.
    panel.member[:250, 11] = False
    panel.member[250:, 11] = True
    panel.member[300:, 10] = False
    bundle = LIB.compute_factor_bundle(panel)
    factors = bundle["factors"]
    for name in LIB.FACTOR_NAMES:
        arr = factors[name].to_numpy(dtype=float)
        assert np.isnan(arr[:250, 11]).all(), f"{name} must be NaN before S11 joins"
        # Own rolling history is kept, so the new member has finite scores right after joining.
        assert np.isfinite(arr[260, 11]), f"{name} should be finite after S11 joins"
        assert np.isnan(arr[300:, 10]).all(), f"{name} must be NaN after S10 leaves"

    # Perturbing a non-member's prices/amounts on day t must not move any member's factor on day t.
    baseline = {name: factors[name].to_numpy(dtype=float).copy() for name in LIB.FACTOR_NAMES}
    keys = ("open", "high", "low", "close", "volume", "turnover", "raw_open", "raw_high", "raw_low",
            "raw_close", "raw_volume")
    for label, row_slice, col_idx in (("pre-join", slice(0, 250), 11), ("post-leave", slice(300, None), 10)):
        changed = copy.deepcopy(panel)
        for key in keys:
            arr = changed.fields[key]
            arr[row_slice, col_idx] *= 7.0
            arr[row_slice, col_idx] += 50.0
        changed._derived = {}
        changed._cache = {}
        perturbed = LIB.compute_factor_bundle(changed)["factors"]
        for name in LIB.FACTOR_NAMES:
            a = baseline[name]
            b = perturbed[name].to_numpy(dtype=float)
            # Non-member cells remain NaN regardless of their perturbed prices/amounts.
            assert np.isnan(b[row_slice, col_idx]).all(), f"{name} ({label}) non-member output must be NaN"
            mask = panel.member[row_slice].copy()
            mask[:, col_idx] = False  # the perturbed non-member cell is excluded from its own row comparison
            assert np.array_equal(a[row_slice][mask], b[row_slice][mask], equal_nan=True), \
                f"{name} ({label}) leaked non-member data"

    # N1/N2 with non-empty shares/size and member masking.
    assert panel.shares is not None
    raw = factors["F_OVN_INTRA"]
    n1 = LIB.apply_neutralization(raw, "N1", industry=panel.industry, size=panel.shares, member=panel.member)
    n2 = LIB.apply_neutralization(raw, "N2", industry=panel.industry, size=panel.shares,
                                  industry_strength=factors["F_IND_MOM"], member=panel.member)
    assert np.isnan(n1.to_numpy()[:250, 11]).all() and np.isnan(n2.to_numpy()[:250, 11]).all()
    assert np.isfinite(n1.to_numpy()[260, 11]) and np.isfinite(n2.to_numpy()[260, 11])
    assert not np.allclose(n1.to_numpy()[260], n2.to_numpy()[260], equal_nan=True)
    # Direct cs_z also honours member mask.
    z = LIB.cs_z(raw, member=panel.member)
    assert np.isnan(z.to_numpy()[:250, 11]).all()
    # N1 residuals should be orthogonal to industry dummies and log size on member rows.
    row = 280
    vals = n1.to_numpy()[row]
    valid = panel.member[row] & np.isfinite(vals)
    for label in set(panel.industry.iloc[row].to_numpy()[valid]):
        members = valid & (panel.industry.iloc[row].to_numpy() == label)
        assert abs(float(np.mean(vals[members]))) < 1e-10
    log_size = np.log(panel.shares[row][valid])
    assert abs(float(np.corrcoef(vals[valid], log_size)[0, 1])) < 1e-10


def test_legacy_cn_st_fallback_is_readonly_and_research_st_wins(tmp_path: Path):
    from modules.market.backend import calendars
    from tests.unit.test_quant_freeze_repair import LocalMarket

    market = LocalMarket(tmp_path / "market")
    inst = market.listing(46, venueId="CN", symbol="000046.SZ", displaySymbol="000046.SZ",
                          calendarId="XSHG", currency="CNY", listedFrom="1")
    legacy_dir = market.market.root / "cn-st"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "000046.SZ.json").write_text(json.dumps({
        "spans": [{"from": "2023-05-01", "until": "2024-01-10"}],
        "st": [{"from": "2023-05-05", "until": "2023-12-27"}],
    }), encoding="utf-8")

    async def scenario():
        try:
            record = market.market.identity.record(inst.instrumentId)
            page = await market.market.research.read({
                "kind": "st", "instruments": [record], "fill": False,
                "asOf": str(int(pd.Timestamp("2024-01-01", tz="UTC").value)),
            })
            cols = page["columns"]
            rows = dict(zip(cols["date"], cols["isST"], strict=True))
            local = lambda day: str(int(calendars.local_midnight(
                "XSHG", np.asarray([np.datetime64(day, "D")]))[0]))
            assert rows[local("2023-05-04")] is False
            assert rows[local("2023-05-05")] is True
            assert rows[local("2023-12-27")] is True
            assert rows[local("2023-12-28")] is False
            assert page["coverage"][0]["source"]["sourceId"] == "legacy_cn_st"
            assert not (market.market.root / "research" / "st" / f"{inst.instrumentId}.json").exists()
            # Cache hit returns same read-only document; research/st/ takes precedence when present.
            first = market.market.research.stored(inst.instrumentId, "st")
            second = market.market.research.stored(inst.instrumentId, "st")
            assert first is second and first["source"] == "legacy_cn_st"
            market.market.research.documents["st"].write(inst.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [{"date": local("2023-05-05"), "isST": False, "knownAt": local("2023-05-05")}],
            })
            real = market.market.research.stored(inst.instrumentId, "st")
            assert real["source"] == "local" and len(real["rows"]) == 1
        finally:
            await market.market.close()

    asyncio.run(scenario())


def test_all_factors_hard_filter_boundaries_and_neutralization_variants():
    panel = _make_fin_panel()
    bundle = LIB.compute_factor_bundle(panel)
    factors = bundle["factors"]
    assert tuple(factors) == LIB.FACTOR_NAMES
    last = -1
    for name in LIB.FACTOR_NAMES:
        values = factors[name].to_numpy(dtype=float)
        assert values.shape == panel.shape
        assert np.isfinite(values[last, 5]), f"{name} should be finite for healthy stock S05"
        assert np.isfinite(values[last, 11])
    # High-52 proximity is bounded in (0, ~1]; IVOL is non-positive; skew is finite.
    assert 0.0 < float(factors["F_HIGH52"].iloc[last, 5]) <= 1.0 + 1e-9
    assert float(factors["F_IVOL"].iloc[last, 5]) <= 0.0
    assert np.isfinite(factors["F_IND_MOM"].iloc[last, 5])

    hard = bundle["hardFilter"]
    exclude = hard["exclude"]
    reasons = hard["reasons"]
    assert bool(exclude[last, 0]) and bool(reasons["st"][last, 0])  # S00 ST on final bars
    assert bool(exclude[last, 1]) and bool(reasons["consecutiveLoss"][last, 1])
    assert bool(exclude[last, 2]) and bool(reasons["cashFlowDeterioration"][last, 2])
    assert bool(exclude[last, 3]) and bool(reasons["cashFlowDeterioration"][last, 3])
    assert not bool(exclude[last, 4])  # no records -> not silently excluded, but counted missing
    assert not bool(exclude[last, 5])
    assert not bool(exclude[last, 7])  # stale negative report must not trigger the hard filter
    assert not bool(exclude[last, 8])  # micro BPS floor keeps F_REV_CFO finite
    assert np.isfinite(factors["F_REV_CFO"].iloc[last, 8])
    cov = hard["coverage"]
    assert cov["stKnownCells"] > 0 and cov["financialKnownCells"] > 0
    assert cov["missingBothCells"] >= 1
    # Stale stock S07 fundamentals produce NaN factors after 270 days.
    assert np.isnan(factors["F_NP_ACCEL"].to_numpy(dtype=float)[:, 7]).all()
    assert np.isnan(factors["F_ROE_DELTA"].to_numpy(dtype=float)[:, 7]).all()
    # S09 was ST only in the middle, then cleared.
    assert bool(reasons["st"][180, 9]) and not bool(reasons["st"][-1, 9])

    # N1 vs N2 neutralization variants differ and both remain finite where inputs are finite.
    raw = factors["F_OVN_INTRA"]
    n1 = LIB.apply_neutralization(raw, "N1", industry=panel.industry, size=panel.shares)
    n2 = LIB.apply_neutralization(raw, "N2", industry=panel.industry, size=panel.shares,
                                  industry_strength=factors["F_IND_MOM"])
    assert n1.shape == raw.shape and n2.shape == raw.shape
    assert np.isfinite(n1.to_numpy()[last, 5]) and np.isfinite(n2.to_numpy()[last, 5])
    assert not np.allclose(n1.to_numpy()[last], n2.to_numpy()[last], equal_nan=True)
    with pytest.raises(ValueError):
        LIB.apply_neutralization(raw, "N2", industry=panel.industry, size=panel.shares)
    # Industry momentum needs industry labels; without them every cell is NaN.
    assert not np.isnan(LIB.f_ind_mom(panel).to_numpy()).all()
    bare = SignalPanel.from_bars(*_panel_bars_info(panel))
    assert np.isnan(LIB.f_ind_mom(bare).to_numpy()).all()


def _panel_bars_info(panel: SignalPanel):
    """Reconstruct minimal bars/info for a bare panel without industry/financials (test helper)."""
    f = panel.fields
    rows = []
    for j, col in enumerate(panel.columns):
        for t in range(len(panel.labels)):
            if not np.isfinite(f["close"][t, j]):
                continue
            rows.append({
                "label": int(panel.labels[t]), "time": int(panel.bar_opens[t, j]),
                "openAt": int(panel.bar_opens[t, j]), "closeAt": int(panel.bar_closes[t, j]),
                "knownAt": int(panel.bar_closes[t, j]), "sessionDate": str(panel.dates[t].date()),
                "column": col, "instrumentId": panel.info["instruments"][j]["instrumentId"],
                "open": float(f["open"][t, j]), "high": float(f["high"][t, j]), "low": float(f["low"][t, j]),
                "close": float(f["close"][t, j]), "volume": float(f["volume"][t, j]),
                "turnover": float(f.get("turnover", np.ones_like(f["close"]))[t, j]),
                "mp": 1.0, "mv": 1.0,
            })
    return pd.DataFrame(rows), panel.info


def test_g07_perturbation_and_truncate_are_bit_exact():
    panel = _make_fin_panel()
    cutoff = 220
    report = LIB.g07_perturbation_check(panel, cutoff_index=cutoff)
    assert report["passed"] is True, json.dumps(report, ensure_ascii=False, indent=2)
    assert report["hardFilter"]["exact"] is True
    assert all(entry["exact"] and entry["mismatches"] == 0 for entry in report["factors"].values())
    assert report["perturbation"]["rowsAfterCutoff"] == len(panel.labels) - cutoff - 1

    # Truncating the panel must yield identical factor/hard-filter prefixes.
    trunc = panel.truncate(cutoff + 1)
    assert all(int(row["knownAt"]) <= int(panel.close_times[cutoff])
               for rows in trunc.financials.values() for row in rows)
    trunc_bundle = LIB.compute_factor_bundle(trunc)
    full_bundle = LIB.compute_factor_bundle(panel)
    for name in LIB.FACTOR_NAMES:
        a = full_bundle["factors"][name].to_numpy(dtype=float)[: cutoff + 1]
        b = trunc_bundle["factors"][name].to_numpy(dtype=float)
        assert np.array_equal(a, b, equal_nan=True), name
    assert np.array_equal(full_bundle["hardFilter"]["exclude"][: cutoff + 1], trunc_bundle["hardFilter"]["exclude"])


def test_check_signal_lookahead_clean_causal_vs_financials_st_leak():
    panel = _make_fin_panel(n_days=200, n_cols=6)
    causal_code = (
        "def compute(data):\n"
        "    from scripts.quant_multifactor_lib import f_np_accel\n"
        "    return f_np_accel(data)\n"
    )
    clean = check_signal_lookahead(causal_code, panel)
    assert clean["status"] == "clean", clean
    assert clean["leaked"] is False and clean["maxDiff"] == 0.0

    leaky_fin_code = (
        "import pandas as pd\n"
        "def compute(data):\n"
        "    out = pd.DataFrame(0.0, index=data.dates, columns=data.columns)\n"
        "    for col, rows in data.financials.items():\n"
        "        if col in out.columns:\n"
        "            out[col] = sum(float(r['value']) for r in rows)\n"
        "    return out\n"
    )
    leaky = check_signal_lookahead(leaky_fin_code, panel)
    assert leaky["status"] == "leak_detected" and leaky["leaked"] is True, leaky

    leaky_st_code = (
        "import pandas as pd\n"
        "def compute(data):\n"
        "    st = data.st.fillna(False).astype(float)\n"
        "    # Reverse cumsum deliberately peeks at future ST rows.\n"
        "    return st.iloc[::-1].cumsum().iloc[::-1]\n"
    )
    leaky_st = check_signal_lookahead(leaky_st_code, panel)
    assert leaky_st["status"] == "leak_detected" and leaky_st["leaked"] is True, leaky_st


def test_score_signal_read_only_with_financials_and_st(tmp_path: Path):
    from modules.market.backend import calendars
    from modules.quant.backend import edit_files
    from modules.quant.backend.object_routes import Services, handle_actions
    from modules.quant.backend.work_records import WorkRecords
    from tests.unit.test_quant_b3_ui_projections import _LocalCtx
    from tests.unit.test_quant_freeze_repair import LocalMarket
    from vocabulary.instruments import ohlcv_series
    from modules.market.backend.store import SeriesKey

    class _MarketCtx(_LocalCtx):
        def __init__(self, root: Path, market: LocalMarket, workspace: str = "ws-fin-st"):
            super().__init__(root, workspace_id=workspace)
            self.market = market
            self.calls: list[tuple[str, dict]] = []

        async def call(self, name, args, **kwargs):
            assert name != "market.fetch", "score_signal must never start a market download"
            if name.startswith("market."):
                self.calls.append((name, copy.deepcopy(args)))
                return await self.market.call(name, args)
            raise AssertionError(name)

        async def hand_over(self, path, name, *, move=False):
            return await self.market.hand_over(path, name, move=move)

    def seed_series(market, inst, times, closes):
        series = ohlcv_series(inst, "1d", adjustment="raw")
        key = SeriesKey(inst.instrumentId, "ohlcv", "last", series.sessionScope, "1d")
        close_time = calendars.session_closes("XSHG", calendars.trading_day("XSHG", times))
        values = {field: np.asarray(closes, dtype=float) for field in ("open", "high", "low", "close")}
        market.market.store.write(
            key,
            {"time": np.asarray(times, dtype=np.int64), "close_time": close_time, **values,
             "volume": np.full(len(times), 1000.0)},
            fetched=[(int(times[0]), int(close_time[-1]))],
        )

    market = LocalMarket(tmp_path / "market")
    ctx = _MarketCtx(tmp_path / "ctx", market)
    records = WorkRecords(ctx.data_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    try:
        sessions = calendars.sessions("XSHG", date(2024, 1, 2), date(2025, 4, 30))["sessions"]
        day_list = sorted(row["date"] for row in sessions)
        days = np.array(day_list, dtype="datetime64[D]")
        times = calendars.local_midnight("XSHG", days)
        symbols = ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]
        for i, sym in enumerate(symbols):
            inst = market.listing(10 + i, venueId="CN", symbol=sym, displaySymbol=sym, calendarId="XSHG",
                                  currency="CNY", listedFrom=str(times[0]))
            closes = 10.0 + i * 5.0 + np.arange(len(times), dtype=float) * 0.1
            seed_series(market, inst, times, closes)
            end_ms = _ms("2024-09-30")
            known_ms = _ms("2024-10-30")
            market.market.research.write_financials(inst.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [
                    {"metric": "em:PARENT_NETPROFIT_TTM", "periodEnd": str(end_ms * 1_000_000), "periodKind": "Q1",
                     "value": str(5.0 + i), "unit": "CNY", "currency": None,
                     "knownAt": str(known_ms * 1_000_000), "revision": 0},
                ],
            })
            market.market.research.documents["st"].write(inst.instrumentId, {
                "source": "local", "revision": 1,
                "rows": [{"date": str(_ms(day_list[0]) * 1_000_000), "isST": False,
                          "knownAt": str(_ms(day_list[0]) * 1_000_000)}],
            })
        session_iso = day_list[-5]

        async def scenario():
            code = (
                "import pandas as pd\n"
                "def compute(data):\n"
                "    out = data.close * 0.0\n"
                "    for col, rows in data.financials.items():\n"
                "        known = [float(r['value']) for r in rows if int(r['knownAt']) <= int(data.close_times[-1])]\n"
                "        if col in out.columns:\n"
                "            out[col] = out[col] + (sum(known) if known else 0.0)\n"
                "    st = data.st\n"
                "    if st is not None:\n"
                "        out = out + st.fillna(False).astype(float) * 0.0\n"
                "    return out\n"
            )
            obj = services.store.create({
                "kind": "signal", "name": "FinSt code", "mode": "code", "code": code,
                "data": {"symbols": symbols},
            }, workspace_id=ctx.workspace())
            result = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 120}, None,
            )
            assert result["mode"] == "code" and result["sessionDate"] == session_iso
            assert result["universeCount"] == 4 and result["scoredCount"] == 4
            assert all(row["eligible"] and row["score"] is not None for row in result["rows"])
            research_calls = [args for name, args in ctx.calls if name == "market.read_research"]
            assert any(args.get("data") == "financials" for args in research_calls), research_calls
            assert any(args.get("data") == "st" for args in research_calls), research_calls
            assert all(args.get("fill") == "none" for _name, args in ctx.calls
                       if _name in {"market.read_series", "market.read_research"})
            assert all(name != "market.fetch" for name, _args in ctx.calls)

            # A plain formula signal must not request financials or st extras.
            ctx.calls.clear()
            formula_obj = services.store.create({
                "kind": "signal", "name": "Plain momentum", "mode": "formula",
                "formula": "CSRank($close / Ref($close, 20) - 1)",
                "data": {"symbols": symbols},
            }, workspace_id=ctx.workspace())
            plain = await ctx.handlers["score_signal"](
                {"objectId": formula_obj["id"], "sessionDate": session_iso, "lookbackDays": 120}, None,
            )
            assert plain["scoredCount"] == 4
            plain_research = [args for name, args in ctx.calls if name == "market.read_research"]
            assert not any(args.get("data") in ("financials", "st") for args in plain_research), plain_research

        asyncio.run(scenario())
    finally:
        asyncio.run(services.close())
        records.close()
        asyncio.run(market.market.close())
