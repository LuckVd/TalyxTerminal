import json
from datetime import datetime

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from scripts import strategy_recommendation as slips
from scripts.csi500_momentum_study import freeze_signals, monthly_momentum


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    run = tmp_path / slips.BASELINE
    out = run / "output"
    (out / "strategy").mkdir(parents=True)
    (run / "source").mkdir()
    code = b"# frozen fixture\n"
    (run / "source/strategy.py").write_bytes(code)
    monkeypatch.setattr(slips, "CODE_HASH", slips.sha256(code).hexdigest())
    params = {"top_n": 2, "invest_fraction": 0.95, "signal": "signal"}
    monkeypatch.setattr(slips, "PARAMS_HASH", slips.digest(params))
    accepted = slips.to_ns(datetime.fromisoformat("2026-05-06T15:00:00+08:00"))
    skipped = accepted - 86_400 * 10**9
    at = accepted // 10**6
    names = ["600001.SH", "600002.SH", "600003.SH"]
    sources = [{"nativeInstrument": s + ".SIM", "instrument": {"instrumentId": "id-" + s,
                "displaySymbol": s, "name": s}} for s in names]
    members = [{"instrumentId": f"id-{s}", "knownAt": 0, "effectiveTime": 0,
                "effectiveUntil": at + 1} for s in names]
    ids = {"runId": slips.BASELINE, "operation": "strategy.backtest"}
    (run / "info.json").write_text(json.dumps({"sources": sources}))
    (run / "invocation.json").write_text(json.dumps(ids | {"title": "strategy-8", "params": params,
        "index": {"selection": {"instrument": {"symbol": "000905.SH"}}, "members": members},
        "libraryValues": {"items": [{"versionId": slips.PINNED, "name": "signal", "fields": ["value"], "version": 1}]},
        "backtest": {"priceBasis": "split_dividend"}}))
    artifacts = [{"name": f"raw-{part}.parquet", "title": f"Signal {part}", "kind": "table"}
                 for part in ("rebalances", "ranking")]
    (out / "result-index.json").write_text(json.dumps(ids | {"status": "completed", "engineVersion": "engine", "artifacts": artifacts}))

    def table(file, rows):
        pq.write_table(pa.Table.from_pylist(rows), file)

    table(out / "raw-rebalances.parquet", [
        {"ts_available": str(skipped), "state": "skipped", "reason": "Earlier orders are still open", "version": 1},
        {"ts_available": str(accepted), "state": "rebalanced", "reason": None, "version": 1},
    ])
    table(out / "raw-ranking.parquet", [
        {"ts_available": str(accepted), "rank": rank, "instrument": s + ".SIM", "value": -0.5, "weight": 0.475}
        for rank, s in reversed(list(enumerate(names[:2], 1)))
    ])
    table(run / "library-values.parquet", [
        {"instrument": s + ".SIM", "name": "signal", "field": "value", "value": -0.5,
         "version": 1, "ts_event": accepted - 6 * 3600 * 10**9, "ts_init": accepted}
        for s in names[:2]
    ])
    order = {"name": names[0], "status": "Rejected", "reason": "No bar"}
    table(out / "strategy/rebalances.parquet", [{"at": at, "targets": json.dumps(dict(zip(names, [0.475, 0.475, 0]))),
        "actual": json.dumps({names[0]: 0, names[1]: 0.47, names[2]: 0.01}), "count": 1,
        "orders": json.dumps([order]), "unfilled": json.dumps([order]), "skipped": None}])
    return slips.FrozenRun(tmp_path, slips.BASELINE)


def test_targets_come_from_preserving_rank_not_fills(frozen):
    report = frozen.select("2026-05")
    assert report["status"] == "decided"
    assert report["signalPeriod"] == "2026-04"
    assert report["signalEventLabel"] < report["signalAvailableAt"] == report["decisionAt"]
    assert report["coverage"]["notRanked"] == 1
    assert report["targetCashWeight"] == pytest.approx(0.05)
    assert [t["rank"] for t in report["targets"]] == [1, 2]
    assert report["targets"][0]["targetWeight"] == 0.475
    assert "| 600001.SH | 47.50% | 0.00% | No bar |" in slips.markdown(report)
    assert "| 600003.SH | 0.00% | 1.00% |" in slips.markdown(report)


def test_skipped_attempt_does_not_lock_month_or_create_targets(frozen):
    d = frozen.select("2026-05", as_of=datetime.fromisoformat("2026-05-05T16:00:00+08:00"))
    assert d["status"] == "skipped" and d["targets"] == [] and d["decisionAt"] is None
    d = frozen.select("2026-05", as_of=datetime.fromisoformat("2026-05-04T16:00:00+08:00"))
    assert d["status"] == "no_rebalance" and d["targets"] == []
    assert frozen.select("2026-05")["status"] == "decided"


def test_active_month_does_not_serve_late_historical_decision(frozen):
    report = frozen.observation(datetime.fromisoformat("2026-05-10T16:00:00+08:00"))
    assert report["status"] == "waiting_data"
    assert report["historicalAnchor"]["decisionAt"].startswith("2026-05-06")
    assert report["targets"] == [] and report["sourceRunId"] is None
    report = frozen.observation(datetime.fromisoformat("2026-06-10T16:00:00+08:00"))
    assert report["historicalAnchor"] is None


def test_disagreement_is_not_published(frozen):
    row = next(iter(frozen.rebalances.values()))
    row["targets"] = json.dumps({"600001.SH": 0.475})
    with pytest.raises(ValueError, match="权重不完整"):
        frozen.select("2026-05")


def test_bundle_is_atomic_idempotent_and_immutable(frozen, tmp_path, monkeypatch):
    monkeypatch.setattr(slips, "ROOT", tmp_path)
    root = tmp_path / "output/slips"
    report = frozen.select("2026-05")
    folder = slips.publish(report, root)
    saved = (folder / "decision.json").read_bytes()
    assert slips.publish(report | {"generatedAt": "retry"}, root) == folder
    with pytest.raises(ValueError, match="未覆盖"):
        slips.publish(report | {"targetCashWeight": 0.1}, root)
    with pytest.raises(ValueError, match="仅写入"):
        slips.publish(report, tmp_path / "data")
    assert list(root.iterdir()) == [folder]
    assert (folder / "decision.json").read_bytes() == saved


def test_momentum_uses_exact_endpoints_and_does_not_carry_a_missing_month():
    sessions = pd.bdate_range("2024-01-02", "2025-06-30")
    labels = sessions.as_unit("ms").asi8
    months = sessions.to_period("M")
    prices = pd.DataFrame({"complete": np.arange(len(labels), dtype=float) + 100}, index=labels)
    prices["missing"] = prices["complete"]
    end = np.flatnonzero(months == pd.Period("2025-03"))[-1]
    prices.iloc[end - 21, 1] = np.nan
    scores = monthly_momentum(prices)
    first_april = labels[end + 1]
    assert scores.loc[first_april, "complete"] == pytest.approx(
        prices.iloc[end - 21, 0] / prices.iloc[end - 252, 0] - 1
    )
    assert scores.loc[labels[months == pd.Period("2025-04")], "missing"].isna().all()
    assert scores.loc[labels[months == pd.Period("2025-02")], "missing"].notna().all()
    pd.testing.assert_frame_equal(monthly_momentum(prices.iloc[: end + 2]), scores.iloc[: end + 2])


def test_momentum_freeze_excludes_unwarmed_missing_and_nonmember_rows(frozen):
    sessions = pd.bdate_range("2024-01-02", "2025-06-30")
    labels = sessions.as_unit("ms").asi8
    frozen.identities = {"native-a": {"symbol": "A"}, "native-b": {"symbol": "B"}}
    close = np.arange(len(labels), dtype=float) + 100
    bars = pd.concat([
        pd.DataFrame({"label": labels, "closeAt": labels + 7 * 3600 * 1000,
                      "column": s, "close": close, "isMember": s == "A"})
        for s in ("A", "B")
    ], ignore_index=True)
    bars.loc[(bars.label == labels[5]) & (bars.column == "A"), "close"] = np.nan
    rows = freeze_signals(frozen, bars)
    assert set(rows.instrument) == {"native-a"}
    assert rows.ts_event.min() > labels[252] * 10**6
    assert rows.value.notna().all()
    assert rows.ts_init.gt(rows.ts_event).all()
