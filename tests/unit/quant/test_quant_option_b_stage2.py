"""QAC-1228 Stage 2: Option B study helper and registration contract tests."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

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
