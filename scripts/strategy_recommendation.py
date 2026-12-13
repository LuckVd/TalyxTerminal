#!/usr/bin/env python
"""Build local research slips from completed #8 Quant runs, without running a strategy."""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import fsum, isclose, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
SHANGHAI = ZoneInfo("Asia/Shanghai")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
STRATEGY_ID = "eee4c390-00c0-40c4-b8d1-bdebdadcb27f"
BASELINE = "run-33d4c144c9af46a9b674ed26229548e5"
PINNED = "ver-5165bcf4042e"
CODE_HASH = "7e7280535f93f6731630e7db187f575900916d24ddda066dce06aacd139eb1ef"
PARAMS_HASH = "e2e8cae2b4903db787033f13d8b2cc6a1405bc19be36559218d85dd7ffc096d7"
SLUG = re.compile(r"run-[0-9a-f]{32}")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def json_read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def instant(ns):
    return (EPOCH + timedelta(microseconds=ns // 1000)).astimezone(SHANGHAI)


def iso(ns):
    return instant(ns).isoformat()


def to_ns(dt):
    delta = dt - EPOCH
    return (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def weights_match(a, b, tol=1e-8):
    return a.keys() == b.keys() and all(isclose(a[k], b[k], abs_tol=tol, rel_tol=0) for k in a)


class FrozenRun:
    def __init__(self, root, run_id):
        require(SLUG.fullmatch(run_id), "runId 必须是完整的 Quant run ID")
        self.run_id = run_id
        self.path = root / run_id
        inv = self.inv = json_read(self.path / "invocation.json")
        self.output = self.path / "output"
        index = self.index = json_read(self.output / "result-index.json")
        require(index["runId"] == inv["runId"] == run_id and index["status"] == "completed"
                and index["operation"] == inv["operation"] == "strategy.backtest", "不是指定的已完成策略运行")
        self.code_hash = sha256((self.path / "source/strategy.py").read_bytes()).hexdigest()
        self.params_hash = digest(inv["params"])
        market = inv["index"]["selection"]["instrument"]
        require(self.code_hash == CODE_HASH and self.params_hash == PARAMS_HASH
                and market["symbol"] == "000905.SH", "与 #8 冻结策略、参数或市场不一致")
        libraries = inv["libraryValues"]["items"]
        require(len(libraries) == 1 and libraries[0]["name"] == inv["params"]["signal"], "无法唯一确定冻结因子")
        require(run_id != BASELINE or libraries[0]["versionId"] == PINNED, "原基线因子钉版不匹配")
        self.library = libraries[0]
        self.decisions = self.report("Signal rebalances")
        self.ranking = defaultdict(list)
        for row in self.report("Signal ranking"):
            self.ranking[int(row["ts_available"])].append(row)
        self.rebalances = {}
        for row in pq.read_table(self.output / "strategy/rebalances.parquet").to_pylist():
            require(row["at"] not in self.rebalances, "同一时点存在多笔目标记录")
            self.rebalances[row["at"]] = row
        self.identities = {s["nativeInstrument"]: s["instrument"] for s in json_read(self.path / "info.json")["sources"]}
        self.members = inv["index"]["members"]
        accepted = [int(r["ts_available"]) for r in self.decisions if r["state"] == "rebalanced"]
        require(len(accepted) == len(set(accepted)) == len({instant(a).strftime("%Y-%m") for a in accepted})
                and set(accepted) == self.ranking.keys()
                and {a // 1_000_000 for a in accepted} == self.rebalances.keys(), "策略接受、目标或排名事件不匹配")
        require(all(r["state"] in {"rebalanced", "skipped"} for r in self.decisions), "未知的策略状态")
        require(all(r["version"] == self.library["version"] for r in self.decisions), "策略事件引用的因子版本与冻结配置不同")

    def report(self, title):
        paths = [r["name"] for r in self.index["artifacts"] if r.get("title") == title and r.get("kind") == "table"]
        require(len(paths) == 1, f"缺少唯一原始报表：{title}")
        path = (self.output / paths[0]).resolve()
        require(path.is_relative_to(self.output.resolve()), "报表不在冻结输出目录内")
        return pq.read_table(path).to_pylist()

    def base(self, period):
        previous = date.fromisoformat(period + "-01") - timedelta(days=1)
        return dict(schemaVersion=1, strategyId=STRATEGY_ID, strategyVersion="sha256:" + self.code_hash,
                    strategyName=self.inv["title"], paramsDigest=self.params_hash, market="000905.SH",
                    decisionPeriod=period, signalPeriod=previous.strftime("%Y-%m"),
                    signalAvailableAt=None, dataAsOf=None, decisionAt=None, generatedAt=datetime.now(SHANGHAI).isoformat(),
                    factorVersionId=self.library["versionId"], sourceRunId=self.run_id,
                    priceBasis=self.inv["backtest"]["priceBasis"], engineVersion=self.index["engineVersion"],
                    indexRevision=self.inv["index"].get("research", {}).get("revisions"),
                    positionsSource="simulation", coverage=None, targets=[], targetCashWeight=None,
                    reasonCodes=[], publication="research_only")

    def select(self, period, *, as_of=None):
        record = self.base(period)
        cutoff = to_ns(as_of) if as_of else None
        attempts = sorted(
            ((int(r["ts_available"]), r) for r in self.decisions
             if instant(int(r["ts_available"])).strftime("%Y-%m") == period
             and (cutoff is None or int(r["ts_available"]) <= cutoff)),
            key=lambda attempt: attempt[0],
        )
        record["attempts"] = [{"signalAvailableAt": iso(at), "state": r["state"], "reason": r["reason"]} for at, r in attempts]
        for at, row in attempts:
            if row["state"] == "rebalanced":
                return record | self.accepted(at)
        if attempts:
            at, row = attempts[-1]
            return record | dict(status="skipped", decisionId=None, signalAvailableAt=iso(at),
                                 reasonCodes=["strategy_skipped_simulation"], detail=row["reason"])
        return record | dict(status="no_rebalance", decisionId=None, reasonCodes=["no_recorded_attempt"],
                             detail="该冻结运行在所选范围内没有记录；不代表当时行情或信号已齐。")

    def accepted(self, at):
        report = self.rebalances[at // 1_000_000]
        weight_by_symbol = json.loads(report["targets"])
        actual = json.loads(report["actual"])
        orders = json.loads(report["orders"])
        unfilled = json.loads(report["unfilled"])
        require(all(isfinite(v) and 0 <= v <= 1 for v in weight_by_symbol.values())
                and len(orders) == report["count"] and report["skipped"] is None, "原调仓记录不完整或不一致")
        members = {m["instrumentId"] for m in self.members
                   if m["knownAt"] <= at // 10**6 and m["effectiveTime"] <= at // 10**6 <= m["effectiveUntil"]}
        ranking = sorted(self.ranking[at], key=lambda r: r["rank"])
        require([r["rank"] for r in ranking] == list(range(1, 1 + len(ranking)))
                and len(ranking) == len({r["instrument"] for r in ranking}), "原排名缺失或重复")
        events = pq.read_table(self.path / "library-values.parquet",
                               filters=[("ts_init", "=", at), ("name", "=", self.library["name"]),
                                        ("field", "=", self.library["fields"][0])]).to_pylist()
        by_id = {r["instrument"]: r for r in events}
        require(len(by_id) == len(events), "同一信号截面有重复标的")
        targets = []
        labels = set()
        for row in ranking:
            native = row["instrument"]
            event = by_id[native]
            instrument = self.identities[native]
            require(isfinite(row["value"]) and isfinite(row["weight"]) and row["weight"] >= 0
                    and event["value"] == row["value"] and event["version"] == self.library["version"]
                    and event["ts_event"] <= at and instrument["instrumentId"] in members, "原排名与冻结信号或成分不符")
            labels.add(event["ts_event"])
            if row["weight"] > 0:
                targets.append(dict(instrumentId=instrument["instrumentId"], symbol=instrument["displaySymbol"],
                                    name=instrument["name"], rank=row["rank"], signalValue=row["value"],
                                    targetWeight=row["weight"], reasonCode="ranked_lowest_published_score"))
        total = fsum(t["targetWeight"] for t in targets)
        params = self.inv["params"]
        count, budget = params["top_n"], params["invest_fraction"]
        require(len(labels) == 1 and [r["rank"] for r in targets] == list(range(1, count + 1))
                and len({r["instrumentId"] for r in targets}) == count
                and all(isclose(r["targetWeight"], budget / count, abs_tol=1e-8, rel_tol=0) for r in targets)
                and weights_match({t["symbol"]: t["targetWeight"] for t in targets},
                                  {k: v for k, v in weight_by_symbol.items() if v > 0}), "权重不完整或两个原报表目标不一致")
        n = len(ranking)
        return dict(status="decided", decisionId=f"{self.run_id}-{at}", decisionAt=iso(at),
                    signalAvailableAt=iso(at), signalEventLabel=iso(next(iter(labels))), dataAsOf=iso(at),
                    coverage=dict(poolTotal=len(members), ranked=n, notRanked=len(members) - n,
                                  inputBatchCount=len(events), detail="未参与排序可能是信号缺口或原策略可用性排除，未逐只归因。"),
                    targets=targets, targetCashWeight=1 - total,
                    simulation=dict(orders=orders, orderStatusCounts=dict(Counter(o["status"] for o in orders)),
                                    unfilled=unfilled, postOrderMarkedWeights={k: v for k, v in sorted(actual.items()) if v},
                                    explicitZeroTargetSymbols=sorted(k for k, v in weight_by_symbol.items() if not v)))

    def observation(self, as_of):
        """The initial pin is an engineering anchor, not an approved rolling signal."""
        period = as_of.strftime("%Y-%m")
        anchor = self.select(period, as_of=as_of)
        same_period = anchor["status"] == "decided"
        return self.base(period) | dict(status="waiting_data", decisionId=None, sourceRunId=None,
                    factorVersionId=None, indexRevision=None, priceBasis=None, engineVersion=None,
                    positionsSource="none", observedAt=as_of.isoformat(),
                    reasonCodes=["no_verified_rolling_signal_version"],
                    detail="尚无经核验的滚动信号；不发布新的目标。历史锚点仅为事后模拟。",
                    historicalAnchor={"sourceRunId": self.run_id, "decisionId": anchor["decisionId"],
                                      "decisionAt": anchor["decisionAt"], "factorVersionId": self.library["versionId"]}
                    if same_period else None)


def cell(value):
    return str(value or "—").replace("\\", "\\\\").replace("|", "\\|").replace("*", "\\*").replace("\n", " ")


def markdown(record):
    sim = record.get("simulation")
    lines = [f"# {record['strategyName']} · {record['decisionPeriod']}", "",
             "**仅供研究，不是实盘订单、真实账户持仓或成交承诺。**", "",
             f"- 状态：`{record['status']}` · " + ("冻结历史回放" if record["sourceRunId"] else "当期检查"),
             f"- 信号归属月：{record['signalPeriod']}；可用时点：{record['signalAvailableAt'] or '—'}",
             f"- 决策时间：{record['decisionAt'] or '—'}；输入事件截断：{record['dataAsOf'] or '—'}",
             f"- 生成时间：{record['generatedAt']}；持仓来源：`{record['positionsSource']}`",
             f"- 冻结运行：`{record['sourceRunId'] or '—'}`；因子版本：`{record['factorVersionId'] or '—'}`"]
    if record.get("observedAt"):
        lines.append(f"- 检查时点：{record['observedAt']}")
    if record.get("detail"):
        lines += ["", record["detail"]]
    if record.get("historicalAnchor"):
        a = record["historicalAnchor"]
        lines += [f"本月历史锚点：{a['decisionAt']}，`{a['decisionId']}`；不是新决策。"]
    if sim:
        c = record["coverage"]
        lines += [f"- 成分 {c['poolTotal']}，参与排名 {c['ranked']}，未参与 {c['notRanked']}。目标现金 {record['targetCashWeight']:.2%}。", "",
                  "## 策略撮合前目标", "",
                  "按冻结策略的因子库分值从低到高选入。分值不是原始波动率，负值不代表负波动率。", "",
                  "| 排名 | 代码 | 冻结名称 | 原分值 | 目标权重 |", "|---:|---|---|---:|---:|"]
        lines += [f"| {r['rank']} | {r['symbol']} | {cell(r['name'])} | {r['signalValue']:.6f} | {r['targetWeight']:.2%} |" for r in record["targets"]]
        lines += ["", "## 模拟订单和事后持仓", "",
                  f"订单状态：{', '.join(f'{s} {n}' for s, n in sorted(sim['orderStatusCounts'].items())) or '无订单'}。",
                  "持仓权重是 Quant 调仓报表按模拟订单事后估值的结果，不是决定当时的持仓，也不用于反推目标。", "",
                  "| 代码 | 目标 | 模拟事后持仓 | 未完成原因（引擎原文） |", "|---|---:|---:|---|"]
        targets = {r["symbol"]: r["targetWeight"] for r in record["targets"]}
        actual = sim["postOrderMarkedWeights"]
        issues = defaultdict(list)
        for r in sim["unfilled"]:
            issues[r["name"]].append(r["reason"])
        for symbol in sorted(targets.keys() | actual.keys() | issues.keys()):
            aim = targets.get(symbol, 0.0 if symbol in sim["explicitZeroTargetSymbols"] else None)
            lines.append(f"| {cell(symbol)} | {f'{aim:.2%}' if aim is not None else '—'} | {actual.get(symbol, 0):.2%} | {cell('; '.join(issues[symbol]))} |")
    return "\n".join(lines) + "\n"


def publish(record, directory):
    root = directory.resolve()
    require(root.is_relative_to((ROOT / "output").resolve()), "调仓单仅写入仓库忽略的 output/ 目录")
    key = record["decisionId"] or f"{record['decisionPeriod']}-{record['status']}-{digest({k: v for k, v in record.items() if k != 'generatedAt'})[:16]}"
    directory = root / key
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix=".staging-") as staging:
        temp = Path(staging) / "slip"
        temp.mkdir()
        (temp / "decision.json").write_text(json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (temp / "decision.md").write_text(markdown(record), encoding="utf-8")
        try:
            temp.rename(directory)
        except OSError:
            if directory.is_symlink() or not directory.is_dir():
                raise
            saved = json_read(directory / "decision.json")
            same = saved | {"generatedAt": record["generatedAt"]}
            require(same == record and (directory / "decision.md").read_text(encoding="utf-8") == markdown(saved),
                    "同一标识已有不同出单内容或文件不完整，未覆盖已有单据")
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    view = parser.add_mutually_exclusive_group(required=True)
    view.add_argument("--period", help="选择历史月份 YYYY-MM")
    view.add_argument("--observe-at", type=datetime.fromisoformat, help="当期检查，使用带时区的 ISO 8601")
    view.add_argument("--audit", action="store_true", help="核对运行中的全部月度目标，不写文件")
    parser.add_argument("--out", type=Path, default=ROOT / "output/strategy-recommendations")
    args = parser.parse_args()
    try:
        run = FrozenRun(ROOT / "data/store/modules/quant/qruns", args.run_id)
        if args.audit:
            accepted = [run.accepted(at) for at in sorted(run.ranking)]
            require(accepted, "没有接受过调仓")
            print(json.dumps({"runId": run.run_id, "decisions": len(accepted), "targets": sum(len(r["targets"]) for r in accepted),
                              "first": accepted[0]["decisionAt"], "last": accepted[-1]["decisionAt"]}, ensure_ascii=False))
            return 0
        if args.period:
            require(re.fullmatch(r"\d{4}-\d{2}", args.period), "月份格式须为 YYYY-MM")
            report = run.select(args.period)
        else:
            require(args.run_id == BASELINE, "当期检查的历史锚点必须为已核验的 #8 基线")
            require(args.observe_at.utcoffset() is not None, "当期检查时间必须带时区")
            as_of = args.observe_at.astimezone(SHANGHAI)
            require(as_of <= datetime.now(SHANGHAI), "不能把未来时点当作当期证据")
            report = run.observation(as_of)
        print(publish(report, args.out))
        return 0
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(f"未发布调仓单：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
