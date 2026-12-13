#!/usr/bin/env python
"""Stage the independent 12–1 momentum study for the offline Quant worker."""

import argparse
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from scripts.strategy_recommendation import BASELINE, ROOT, FrozenRun, require

SIGNAL = "中证500 12–1 动量（月） · 离线研究"


def monthly_momentum(close):
    """Use exact trading-session endpoints from the preceding finished month."""
    sessions = pd.to_datetime(close.index, unit="ms")
    require(sessions.is_unique and sessions.is_monotonic_increasing, "交易日序列必须严格递增")
    months = sessions.to_period("M")
    positive = close.where(close > 0)
    ratio = positive.shift(21) / positive.shift(252) - 1
    last = ~months.duplicated(keep="last")
    end_scores = ratio.loc[last].set_axis(months[last])
    return end_scores.reindex(months - 1).set_axis(close.index).replace([np.inf, -np.inf], np.nan)


def freeze_signals(run, bars):
    labels = bars.groupby("label")["closeAt"].agg(["min", "max"])
    require(labels["min"].eq(labels["max"]).all(), "同一个 A 股交易日的收盘时间不一致")
    close = bars.pivot(index="label", columns="column", values="close").sort_index()
    members = bars.pivot(index="label", columns="column", values="isMember").eq(True)
    native = {source["symbol"]: key for key, source in run.identities.items()}
    require(set(close.columns) == native.keys(), "动量物料与冻结策略股票 ID 不一致")
    scores = monthly_momentum(close).where(members).stack().dropna().rename("value").reset_index()
    scores["instrument"] = scores["column"].map(native)
    scores["ts_event"] = scores["label"] * 10**6
    scores["ts_init"] = scores["label"].map(labels["max"]) * 10**6
    scores["version"], scores["name"], scores["field"] = 1, SIGNAL, "value"
    require(len(scores) and scores["label"].min() > close.index[252] and np.isfinite(scores["value"]).all()
            and scores.ts_event.le(scores.ts_init).all(), "动量信号缺少热身或可靠的时点")
    return scores[["name", "instrument", "field", "value", "version", "ts_event", "ts_init"]]


def stage(run, bars_path, destination):
    require(destination.resolve().is_relative_to((ROOT / "output").resolve()), "只允许在 output/ 下创建研究目录")
    require(str(bars_path.resolve()).startswith(str((ROOT / "data/store/modules/quant/factor-data").resolve()) + "/"), "仅使用已有 Quant 冻结因子行情")
    bars = pd.read_parquet(bars_path, columns=["label", "closeAt", "column", "close", "isMember"])
    backtest_closes = pd.read_parquet(run.path / "bars.parquet", columns=["ts_event"])["ts_event"]
    require(set(bars.closeAt.unique()) == {int(ts) // 10**6 for ts in backtest_closes.unique()}, "因子行情与模拟账户交易日集合不同")
    values = freeze_signals(run, bars)
    original = (run.path / "source/strategy.py").read_text(encoding="utf-8")
    old = "# Lower volatility is a better long signal.\n        scores = {name: -item.value for name, item in section.items()}"
    require(original.count(old) == 1, "未找到唯一的策略方向定义")
    changed = original.replace(old, "# Higher prior 12–1 return is a better long signal.\n        scores = {name: item.value for name, item in section.items()}")
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "source").mkdir()
    (destination / "output").mkdir()
    (destination / "tmp").mkdir()
    (destination / "source/strategy.py").write_text(changed, encoding="utf-8")
    material = destination / "library-values.parquet"
    values.to_parquet(material, index=False)
    run_id = "run-" + uuid4().hex
    invocation = run.inv | {"runId": run_id, "recipeRef": run_id, "title": SIGNAL,
                            "source": str(destination / "source"), "output": str(destination / "output"),
                            "params": run.inv["params"] | {"signal": SIGNAL},
                            "backtest": run.inv["backtest"] | {"name": SIGNAL},
                            "libraryValues": {"path": str(material), "items": [{"name": SIGNAL, "fields": ["value"],
                                "versionId": "offline-momentum-study", "version": 1, "rows": len(values)}]}}
    (destination / "invocation.json").write_text(json.dumps(invocation, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return run_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen-bars", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run = FrozenRun(ROOT / "data/store/modules/quant/qruns", BASELINE)
    print(stage(run, args.frozen_bars, args.out.resolve()))


if __name__ == "__main__":
    main()
