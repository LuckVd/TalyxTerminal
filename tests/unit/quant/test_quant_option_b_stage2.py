"""QAC-1228 Stage 2: Option B study helper and registration contract tests."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import quant_option_b_study as STUDY
from scripts import register_quant_option_b_objects as REG


def test_series_metrics_excess_and_yearly_breakdown():
    days = ["2021-01-04", "2021-01-05", "2022-01-04", "2022-01-05"]
    rets = np.array([0.01, 0.02, 0.01, 0.0])
    ew = pd.Series([0.00, 0.00, 0.00, 0.00], index=days)
    idx = pd.Series([0.00, 0.00, 0.00, 0.00], index=days)
    m = STUDY._series_metrics(days, rets, ew, idx, turnover=2.5)
    assert m["turnover"] == 2.5
    assert m["excessEw"] > 0 and m["excessIdx"] > 0
    assert m["yearsBeatEw"] == 2 and m["yearsBeatIdx"] == 2
    assert set(m["yearly"]) == {"2021", "2022"}


def test_fixed_slot_daily_targets_preserve_held_inside_buffer():
    signal = np.array([
        [1.0, 2.0, 3.0, 4.0],
        [0.1, 0.2, 0.3, 0.4],
    ])
    # First rebalance at bar 0 selects top 2 = columns 3,2; bar 1 not due so holds.
    out = STUDY._daily_targets(signal, ["2021-01-04", "2021-01-05"], 0, top_n=2, buffer=1, rebalance_every=2)
    assert out["2021-01-04"] == ["2", "3"]
    assert out["2021-01-05"] == ["2", "3"]


def test_registration_object_match_detects_changed_allocation_and_strategy_files(tmp_path: Path):
    entry = "allocation.py"
    (tmp_path / entry).write_text("SCHEME = 'P1'\n", encoding="utf-8")
    spec = {
        "kind": "allocation", "mode": "code",
        "settings": {"mode": "code", "data": {"timeframe": "1d"}, "params": {"scheme": "P1"}, "run": {}},
        "files": {entry: "SCHEME = 'P1'\n"}, "entry": entry,
    }
    existing = {
        "kind": "allocation", "mode": "code", "directory": str(tmp_path),
        "entry": entry, "settings": spec["settings"],
    }
    assert REG._object_matches(spec, existing) is True
    (tmp_path / entry).write_text("SCHEME = 'P2'\n", encoding="utf-8")
    assert REG._object_matches(spec, existing) is False


def test_registration_archive_snapshot_is_scoped_to_three_archived_signals():
    records = []
    for i, name in enumerate(REG.ARCHIVED_SIGNAL_NAMES):
        records.append({
            "id": f"sig_arch{i}", "kind": "signal", "name": name, "version": 1,
            "workspaceId": REG.DEFAULT_WORKSPACE, "deleted": False,
            "settings": {"mode": "formula", "signal": i},
        })
    records.append({
        "id": "sig_other", "kind": "signal", "name": "QAC-1214 C1", "version": 1,
        "workspaceId": REG.DEFAULT_WORKSPACE, "deleted": False, "settings": {},
    })
    snap = REG._snapshot_archived(records, REG.DEFAULT_WORKSPACE)
    assert len(snap) == 3
    assert sorted(v["name"] for v in snap.values()) == sorted(REG.ARCHIVED_SIGNAL_NAMES)
    assert "sig_other" not in snap


def test_registration_specs_cover_all_pre_registered_objects(tmp_path: Path):
    # Minimal results/cache fixture mirroring the Stage 2 artifacts layout.
    results = {
        "track1": {"layerB3M": {s: {"cagr": 0.05, "sharpe0": 0.5} for s in ("P1", "P2", "P3", "P4", "P5", "P6")}},
        "track2": {
            "metrics": {n: {"cagr": 0.05, "sharpe0": 0.5 if n != "M3" else 0.6}
                        for n in ("M1", "M2", "M3", "M4", "M5")},
            "signalDiagnostics": {},
        },
        "g07": {"lookahead": {n: {"status": "clean"} for n in ("M1", "M2", "M3", "M4", "M5")}, "optionB": {"passed": True}},
    }
    (tmp_path / "results.json").write_text(json.dumps(results), encoding="utf-8")
    (tmp_path / "cache").mkdir()
    with (tmp_path / "cache" / "wf.pkl").open("wb") as fh:
        import pickle
        pickle.dump({n: {
            "metrics": {"cagr": 0.04, "sharpe0": 0.4, "dailyReturns": {"2021-01-04": 0.01}},
            "windows": [], "efficiency": 0.5, "handoff": "continuous_carry",
            "totalHandoffCloseCost": 0.0, "axes": [],
        } for n in ("M1", "M2", "M3", "M4", "M5")}, fh)
    specs = REG.build_specs(tmp_path)
    assert len(specs["allocations"]) == 6
    assert len(specs["signals"]) == 5
    assert len(specs["strategies"]) == 6
    assert specs["wfRecord"]["runId"] == "run-qac1228-wf-m3"
    assert specs["wfRecord"]["strategyName"].startswith("QAC-1228 M3")


def _layer_a_schedule(weights: list[list[float]], exposure: list[float]):
    idx = pd.DatetimeIndex(pd.to_datetime(["2020-12-31", "2021-01-04"], utc=True))
    wdf = pd.DataFrame(weights, index=idx, columns=["L1", "L2"], dtype=float)
    eser = pd.Series(exposure, index=idx, dtype=float)
    return {"weights": wdf, "exposure": eser}


def test_layer_a_no_double_exposure_and_uses_prior_bar_weights():
    # 2021-01-04 must consume 2020-12-31 close weights, unaffected by 2021-01-04 schedule values.
    sched = _layer_a_schedule([[0.25, 0.75], [0.75, 0.25]], [0.95, 0.95])
    sched_perturbed = _layer_a_schedule([[0.25, 0.75], [0.99, 0.01]], [0.95, 0.95])
    idx = pd.DatetimeIndex(["2021-01-04"], tz="UTC")
    rets = pd.DataFrame([[0.02, 0.0]], index=idx, columns=["L1", "L2"], dtype=float)
    ew = pd.Series([0.0], index=["2021-01-04"], dtype=float)
    idx_bench = pd.Series([0.0], index=["2021-01-04"], dtype=float)
    m1 = STUDY._layer_a_backtest(rets, sched, ["2021-01-04"], ew, idx_bench, "P1")
    m2 = STUDY._layer_a_backtest(rets, sched_perturbed, ["2021-01-04"], ew, idx_bench, "P1")
    # gross = 0.25*0.02 = 0.005; initial leg build cost (sum risky=1, buy) = 8bp -> net 0.0042.
    assert m1["dailyReturns"]["2021-01-04"] == pytest.approx(0.005 - 0.0008, abs=1e-12)
    # If exposure 0.95 were applied twice (risky=0.95) gross=0.00475 and net=0.00399, not 0.0042.
    assert m1["dailyReturns"]["2021-01-04"] != pytest.approx(0.95 * 0.005 - 0.95 * 0.0008, abs=1e-8)
    # Perturbing first OOS bar's schedule must not change this OOS bar.
    assert m2["dailyReturns"]["2021-01-04"] == m1["dailyReturns"]["2021-01-04"]
    # Target-vol style exposure <0.95 scales by exposure/0.95 against the already-95%-invested leg returns.
    sched_half = _layer_a_schedule([[0.25, 0.75], [0.75, 0.25]], [0.475, 0.475])
    mhalf = STUDY._layer_a_backtest(rets, sched_half, ["2021-01-04"], ew, idx_bench, "P4")
    expected_scale = 0.475 / 0.95
    assert mhalf["dailyReturns"]["2021-01-04"] == pytest.approx(
        expected_scale * 0.005 - expected_scale * 0.0008, abs=1e-12)


def test_layer_a_rejects_missing_prior_bar_schedule():
    idx = pd.DatetimeIndex(pd.to_datetime(["2021-01-04"], utc=True))
    sched = {
        "weights": pd.DataFrame([[0.5, 0.5]], index=idx, columns=["L1", "L2"], dtype=float),
        "exposure": pd.Series([0.95], index=idx, dtype=float),
    }
    rets = pd.DataFrame([[0.0, 0.0]], index=idx, columns=["L1", "L2"], dtype=float)
    bench = pd.Series([0.0], index=["2021-01-04"], dtype=float)
    with pytest.raises(ValueError, match="full-history schedule must cover prior bar"):
        STUDY._layer_a_backtest(rets, sched, ["2021-01-04"], bench, bench, "P1")


def test_allocation_template_uses_native_risk_parity_and_20d_target_vol():
    assert "allocation_solver" in REG.ALLOCATION_CODE_TEMPLATE
    assert "RiskBudgeting" in REG.ALLOCATION_CODE_TEMPLATE
    assert "tail(20).dropna" in REG.ALLOCATION_CODE_TEMPLATE
    assert "raw = 1.0 / vol" in REG.ALLOCATION_CODE_TEMPLATE
    assert "raw / float(raw.sum())" in REG.ALLOCATION_CODE_TEMPLATE
    # Heteroscedastic daily returns: low-vol legs must receive strictly higher
    # normalized weights than high-vol legs for both invvol and risk_parity schemes.
    rng = np.random.default_rng(20261223)
    idx = pd.date_range("2021-01-04", periods=240, freq="B", tz="UTC")
    std_map = {"#8": 0.010, "S3": 0.015, "S7": 0.020, "A4": 0.030}
    returns_data = {}
    for col, std in std_map.items():
        x = rng.normal(0.0002, 1.0, len(idx))
        returns_data[col] = (x - x.mean()) / x.std(ddof=1) * std
    returns = pd.DataFrame(returns_data, index=idx)
    for scheme in ("P1", "P2", "P3", "P4", "P5", "P6"):
        spec = REG._allocation_settings(scheme, REG.TRACK1_CONFIG[scheme])
        code = spec["files"]["allocation.py"]
        ns: dict[str, object] = {}
        exec(compile(code, f"<{scheme}_allocation>", "exec"), ns)
        if REG.TRACK1_CONFIG[scheme]["kind"] == "risk_parity":
            assert "allocation_solver" in code and "RiskBudgeting" in code
        if REG.TRACK1_CONFIG[scheme]["targetVol"] is not None:
            assert "hist20 = history.tail(20)" in code
        if scheme == "P1":
            continue
        out = ns["weights"](returns, pd.Series(dtype=float))
        legs = REG.TRACK1_CONFIG[scheme]["legs"]
        assert list(out.index) == legs
        assert np.isfinite(out.to_numpy(dtype=float)).all()
        total = float(out.sum())
        if REG.TRACK1_CONFIG[scheme]["targetVol"] is not None:
            assert 0.35 - 1e-9 <= total <= 0.95 + 1e-9
        else:
            assert total == pytest.approx(0.95, abs=1e-9)
        norm = out / total
        vals = [float(norm[c]) for c in legs]
        assert all(vals[i] > vals[i + 1] + 1e-3 for i in range(len(vals) - 1)), (scheme, vals)
        base_lo, base_hi = REG.TRACK1_CONFIG[scheme]["baseBounds"]
        sat = REG.TRACK1_CONFIG[scheme]["satBounds"]
        for col in legs:
            lo, hi = (sat if (col == "A4" and sat) else (base_lo, base_hi))
            assert lo - 1e-9 <= float(norm[col]) <= hi + 1e-9
