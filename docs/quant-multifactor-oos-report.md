# 多因子选股策略纯样本外评测报告（QAC-1212 / QAC-1214 Stage 2 · 复验修订版）

> **状态**：Stage 2 修复复验修订版（2026-12-23），待 `CORE-规划者1-pro` 独立复验。前版本地提交 `a580445` 因公司行为单位错配与缓冲带槽位缺陷被独立复验打回，本版在**清除全部失效缓存后**重跑全部阶段并更新本报告。
> **预登记口径**：`docs/quant-multifactor-preregistration.md` 的因子定义、模型超参、缓冲带参数与 G1–G8 门槛**一字未改**；本轮仅修复实现 bug，不是事后调参或放宽门槛。
> **纯样本外区间**：`2021-01-04 ~ 2026-12-21`（6 个完整自然年；`2018-01 ~ 2020-12` 仅作预热与首窗训练）。
> **原始产物**：`output/quant-multifactor-study-20261223/{results.json, daily_returns.csv, yearly.csv, monthly_holdings.json, latest_top20.json, ridge_baseline.json}`，缓存 `output/quant-multifactor-study-20261223/cache/`。

## 0. 一句话结论（诚实裁决）

**修复后 `C1`–`C6` 仍为 0/6 通过 G1–G8，`G8.selected = []`、`G8.count = 0`。** 按预登记 G8，**不进入 Stage 3、不接入荐股模块**，`modules/recommendation` 保持零改动。

- 修复后最优候选为 **`C4 (ML-CSI800-RankLGBM-WF)`**：净年化 **+5.27%**、超额同池等权 **+2.21%**、超额指数 **+8.62%**、Sharpe(0%) **0.419**、MaxDD **-22.27%**、换手 **7.06x**。它通过 G3/G6/G7，但仍失败于 **G1**（超额同池 +2.21% < +6%）、**G2**（Sharpe 0.419 < 0.90 且 < 底座最高 0.629）、**G4**（同池等权 4/6 < 5/6）、**G5**（与 `#8` 相关 0.603、`S3` 0.570 > 0.50）。
- 三条底座修复后仍全部为正：`#8` 净年化 **+6.58%**（Sharpe 0.456，MaxDD -24.89%）、`S3` **+5.28%**（Sharpe 0.421，MaxDD -18.37%）、`S7` **+11.65%**（Sharpe 0.629，MaxDD -26.96%）。候选 Sharpe 无一超过底座。
- 修复后公司行为真实生效（`5143/5564` 标的、35016 条动作；`mp != 1` 9,835,988 格、`mv != 1` 2,758,402 格），所有候选与底座共用相同真实撮合；G6（G07 + 全链路 lookahead）全部通过，因此失败不是前视泄漏或行情失真所致。
- **最大改善**：`C4` 从失真旧版的净 -1.58% 变为 **+5.27%**（Sharpe 0.419、MaxDD -22.27%），且缓冲带定槽位后候选平均持仓回到 19.8–20.0 只（旧版 23.6–26.8 只）；但即使如此仍不满足 G1/G2/G4/G5，不得放水接入。

### 本轮修复清单（对应复验阻断/主要项）

1. **公司行为解析修复（Blocking）**：`scripts/quant_multifactor_study.py` 新增 `_ms_to_day`、`_aggregate_action_rows`、`_parse_corporate_actions`，修正 `exDate`/`knownAt`/股本 `date` 的 ms→日转换；按 exDate 聚合时显式 `cash_dividend`/`stock_dividend`/`split` 优先并忽略同日 `factor`（避免送转平方），仅纯 `factor` 日回退用 ratio 与 dividendFactor；交易日对齐按 `max(ex_day, known_day)` 且 `open_times_ms >= known_ms` 填 `ex_session_id`/`ex_time_ns`；`load_iids` 末尾硬断言公司行为标的 >3000 且 mp/mv 非 1 格数 >0；现金分红异常保护显式记录（本轮实测 `cashAnomalies=0`）。
2. **缓冲带定槽位（Blocking）**：`scripts/quant_multifactor_study.py` 与 `scripts/register_quant_multifactor_objects.py` 的 `BufferedSignalStrategy` 同步改为固定 `top_n` 槽位：在 `ranked[:top_n+buffer]` 内按当前排名保留已持仓（上限 `top_n`），不足 `top_n` 再按排名补买未持仓；不再无条件同时买满 Top20 又保留 21–50 旧仓。
3. **完整链路 lookahead（Major）**：`--phase g07` 的 lookahead 改为执行各候选完整链路（C1/C2/C5：10 因子 + HARD_FILTER + N1/N2 + `generate_multi_factor`，C5 额外乘因果暴露；C6：7 因子 + NO_SIZE + `generate_multi_factor`；C3/C4：10 因子 + HARD_FILTER + `generate_tabular_ml(seed=42)`），并支持 `--g07-only perturb|C1..C6` 分步缓存；顺带修复 `SignalPanel.truncate()` 未同步裁剪 `delisted_last_bar` 导致截断面板 `forward_returns` 越界的问题。
4. **对象注册动态选优与单测（Minor）**：`scripts/register_quant_multifactor_objects.py` 改为从 `results.json` 动态取最优 `sharpe0` 候选并加载对应 `cache/wf_<best>.pkl`（本轮为 `C4`，记录 `run-qac1214-wf-c4`；旧 `run-qac1214-wf-c3` 自动软删除）；新增 `tests/unit/quant/test_quant_multifactor_stage2.py` 覆盖 LightGBM `max_depth`/`reg_lambda` 透传、公司行为聚合/ms→日/会话对齐、缓冲带定槽位与调仓间隔。

---

## 1. 口径与可复现执行

### 1.1 预登记口径核对

- **主研池**：CSI 800（`000300.SH ∪ 000905.SH`，时点成员 `panel.member`），`C1`–`C5` 共用；`C6` 为 `ALL.SH` 流动性池（无 `shares`/`financials` 依赖，仅 A+B 因子）；底座 `#8`/`S7` 在中证 500 池，`S3` 在沪深 300 池。
- **行情与公司行为**：本地 Market 只读 raw 行情；公司行为由 `_parse_corporate_actions` 转为 `CorporateAction` 并计算 `mp`/`mv`，面板前复权/复权收益与 `ClockEngine` 的现金分红、送转/拆股调仓同时生效（初始资金 100 万 CNY、`nextOpen`、T+1、涨跌停拒单、停牌保留原价、100/200 股整手、双边佣金 3bp 最低 5 元 + 滑点 5bp + 历史真实印花税 10bp/5bp）。
- **主测**：固定预登记缓冲带 `top_n=20, buffer=30`（定槽位：Top20 满仓、跌出 Top50 卖出、空位按排名补齐）、`rebalance_every=10`、`invest=0.95`。
- **Walk-Forward 对照**：`run_walk_forward(window_type="rolling", train_months=24, test_months=6, top_n∈{15,20}, buffer∈{20,30}, pick_by="sharpe", handoff="continuous_carry")`，12 窗。
- **指数对照口径**：`C1`–`C6` 统一用本地 `000906.SH`（中证 800；本地无 ALL.SH 指数日线，`C6` 亦以 000906 作统一市场参照）；`#8`/`S7` 用 `000905.SH`（中证 500），`S3` 用 `000300.SH`（沪深 300）。
- **红线**：全程只读本地 Market（`fill="none"`）、无 Baostock/外网下载、无 `git push`、无重启 `talyx.service`、无第二实例、`modules/recommendation` 零改动。

### 1.2 清除失效缓存后的分阶段复跑命令

```bash
rm -f output/quant-multifactor-study-20261223/cache/*.pkl
.venv/bin/python -m scripts.quant_multifactor_study --phase main
for n in C1 C2 C3 C4 C5 C6 BASE8 BASE_S3 BASE_S7; do
  .venv/bin/python -m scripts.quant_multifactor_study --phase wf --wf-only "$n"
done
.venv/bin/python -m scripts.quant_multifactor_study --phase g07 --g07-only perturb
for n in C1 C2 C3 C4 C5 C6; do
  .venv/bin/python -m scripts.quant_multifactor_study --phase g07 --g07-only "$n"
done
.venv/bin/python -m scripts.quant_multifactor_study --phase ridge
.venv/bin/python -m scripts.quant_multifactor_study --phase assemble
# 默认一键（all）与 --phase g07（不带 --g07-only）仍保留完整复现能力
.venv/bin/python scripts/register_quant_multifactor_objects.py --dry-run
.venv/bin/python scripts/register_quant_multifactor_objects.py
```

---

## 2. 总览与 G1–G8 门禁裁决表

### 2.1 纯样本外主测指标总览（2021-01-04 ~ 2026-12-21）


| 策略 | 池/对手 | 净年化 | 毛年化 | 超额同池等权 | 超额指数 | Sharpe(0%) | Sharpe(2%) | Sortino | MaxDD | Calmar | 年化单边换手 | 涨跌停拒单/订单(占比) | 跑赢同池/指数(年) | 平均持仓 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | CSI 800 / 000906.SH | -1.22% | +0.63% | -4.27% | +2.13% | 0.040 | -0.060 | 0.038 | -37.86% | -0.03 | 7.77x | 3/2950 (0.10%) | 2/6 · 5/6 | 19.86 |
| C2 MF-CSI800-IndNeut-ICIR | CSI 800 / 000906.SH | -3.03% | -1.30% | -6.09% | +0.32% | -0.077 | -0.187 | -0.075 | -39.50% | -0.08 | 7.72x | 1/2747 (0.04%) | 3/6 · 3/6 | 19.91 |
| C3 ML-CSI800-LGBM-WF | CSI 800 / 000906.SH | +1.31% | +3.64% | -1.75% | +4.65% | 0.178 | 0.101 | 0.187 | -44.80% | 0.03 | 9.13x | 3/3086 (0.10%) | 2/6 · 3/6 | 19.98 |
| C4 ML-CSI800-RankLGBM-WF | CSI 800 / 000906.SH | +5.27% | +6.73% | +2.21% | +8.62% | 0.419 | 0.285 | 0.412 | -22.27% | 0.24 | 7.06x | 0/2819 (0.00%) | 4/6 · 5/6 | 20.00 |
| C5 MF-CSI800-RiskCtrl | CSI 800 / 000906.SH | -2.86% | -1.17% | -5.91% | +0.49% | -0.087 | -0.205 | -0.082 | -30.24% | -0.09 | 6.96x | 5/3221 (0.16%) | 3/6 · 4/6 | 19.83 |
| C6 MF-ALL-Liquid-PV | ALL.SH / 000906.SH | -6.99% | -4.24% | -9.30% | -3.64% | -0.173 | -0.254 | -0.161 | -48.22% | -0.14 | 11.80x | 9/3593 (0.25%) | 2/6 · 2/6 | 19.83 |
| #8 lowvol-daily-v1 (中证500) | 中证500 / 000905.SH | +6.58% | +6.91% | +1.70% | +6.03% | 0.456 | 0.340 | 0.459 | -24.89% | 0.26 | 1.21x | 2/1864 (0.11%) | 4/6 · 4/6 | 19.99 |
| S3 csi300-low-turnover-v1 | 沪深300 / 000300.SH | +5.28% | +5.65% | +5.53% | +9.83% | 0.421 | 0.286 | 0.449 | -18.37% | 0.29 | 1.52x | 0/1663 (0.00%) | 4/6 · 5/6 | 20.00 |
| S7 csi500-high-250-v1 | 中证500 / 000905.SH | +11.65% | +12.68% | +6.76% | +11.09% | 0.629 | 0.534 | 0.631 | -26.96% | 0.43 | 5.15x | 7/2569 (0.27%) | 5/6 · 5/6 | 19.95 |


> 涨跌停细项：C1 涨停拒 3 / 跌停拒 0；C2 1/0；C3 1/2；C4 0/0；C5 4/1；C6 6/3；#8 1/1；S3 0/0；S7 7/0。全部候选 `bankrupt=false`，无退化空仓；定槽位后候选平均持仓 19.83–20.00 只，`meanGrossExposure` 0.698–0.939。

### 2.2 G1–G8 逐条门禁表（写死门槛，不得放宽）

门槛：G1 超额同池等权 ≥ +6.0% 且超额指数 ≥ +6.0%；G2 Sharpe(0%) ≥ 0.90 且明显高于 3 条底座（本轮底座最高 Sharpe = 0.629）；G3 MaxDD ≥ -30.0%（C5 带控仓要求 ≥ -20.0%）；G4 分年度跑赢同池等权与指数均 ≥ 5/6 年；G5 与 3 条底座月度持仓重合均 ≤ 25% 且日超额相关均 ≤ 0.50；G6 G07 bit-exact 且 `check_signal_lookahead == "clean"`；G7 年化单边换手 ≤ 12x 且无爆仓/退化空仓；G8 最多接入前 2 条过关策略，0 条过关则不接入。


| 候选 | G1 超额≥+6% | G2 Sharpe≥0.90且>底座 | G3 MaxDD | G4 ≥5/6年 | G5 去重 | G6 防前视 | G7 换手/退化 | G8/总评 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | **FAIL** (EW -4.27%, 指数 +2.13%) | **FAIL** (Sh 0.040; 底座max 0.629) | **FAIL** (MDD -37.86%; 阈值 -30%) | **FAIL** (EW 2/6, 指数 5/6) | **PASS** (重合max 4.8%, 相关max 0.269) | **PASS** (G07 True, lookahead clean) | **PASS** (换手 7.77x, 退化 否) | **FAIL** |
| C2 MF-CSI800-IndNeut-ICIR | **FAIL** (EW -6.09%, 指数 +0.32%) | **FAIL** (Sh -0.077; 底座max 0.629) | **FAIL** (MDD -39.50%; 阈值 -30%) | **FAIL** (EW 3/6, 指数 3/6) | **PASS** (重合max 5.9%, 相关max 0.301) | **PASS** (G07 True, lookahead clean) | **PASS** (换手 7.72x, 退化 否) | **FAIL** |
| C3 ML-CSI800-LGBM-WF | **FAIL** (EW -1.75%, 指数 +4.65%) | **FAIL** (Sh 0.178; 底座max 0.629) | **FAIL** (MDD -44.80%; 阈值 -30%) | **FAIL** (EW 2/6, 指数 3/6) | **PASS** (重合max 1.6%, 相关max -0.040) | **PASS** (G07 True, lookahead clean) | **PASS** (换手 9.13x, 退化 否) | **FAIL** |
| C4 ML-CSI800-RankLGBM-WF | **FAIL** (EW +2.21%, 指数 +8.62%) | **FAIL** (Sh 0.419; 底座max 0.629) | **PASS** (MDD -22.27%; 阈值 -30%) | **FAIL** (EW 4/6, 指数 5/6) | **FAIL** (重合max 7.3%, 相关max 0.603) | **PASS** (G07 True, lookahead clean) | **PASS** (换手 7.06x, 退化 否) | **FAIL** |
| C5 MF-CSI800-RiskCtrl | **FAIL** (EW -5.91%, 指数 +0.49%) | **FAIL** (Sh -0.087; 底座max 0.629) | **FAIL** (MDD -30.24%; 阈值 -20%) | **FAIL** (EW 3/6, 指数 4/6) | **PASS** (重合max 4.7%, 相关max 0.315) | **PASS** (G07 True, lookahead clean) | **PASS** (换手 6.96x, 退化 否) | **FAIL** |
| C6 MF-ALL-Liquid-PV | **FAIL** (EW -9.30%, 指数 -3.64%) | **FAIL** (Sh -0.173; 底座max 0.629) | **FAIL** (MDD -48.22%; 阈值 -30%) | **FAIL** (EW 2/6, 指数 2/6) | **PASS** (重合max 1.4%, 相关max 0.277) | **PASS** (G07 True, lookahead clean) | **PASS** (换手 11.80x, 退化 否) | **FAIL** |


**G8 裁决**：`gates.G8 = {"selected": [], "count": 0}`。**0 条候选过关，不接入荐股模块**。

### 2.3 Ridge 线性基线对照（`ridge_baseline.json`，同特征/同切分/同主测）

`generate_tabular_ml` 自带 Ridge（`alpha=100`）基线，与 C3/C4 使用完全相同的 10 因子、`trainBars=500/valBars=60/testBars=60` 严格 purge 滚动切分与主测缓冲带参数：


| 基线 | 净年化 | 毛年化 | 超额同池等权 | 超额指数 | Sharpe(0%) | Sharpe(2%) | MaxDD | 换手 | 拒单/订单 | 跑赢年数 | 平均持仓 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| RIDGE_C3 (回归目标) | -5.12% | -3.43% | -8.18% | -1.78% | -0.121 | -0.209 | -45.55% | 6.22x | 1/2454 | 1/6 · 3/6 | 19.93 |
| RIDGE_C4 (排序目标) | +0.73% | +2.33% | -2.33% | +4.08% | 0.127 | 0.008 | -31.51% | 6.91x | 1/2804 | 3/6 · 3/6 | 19.92 |


---

## 3. 逐年分年度明细（2021–2026）

注：各策略指数基准按其池口径（`C1`–`C6` 为 `000906.SH`，`#8`/`S7` 为 `000905.SH`，`S3` 为 `000300.SH`）；`C6` 同池等权为 `ALL.SH` 池，其余候选为 CSI 800 池。


### 2021 年


| 策略 | 策略净收益 | 同池等权 | 指数基准 | 超额同池等权 | 超额指数 | 年内最大回撤 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | +3.06% | +14.11% | -0.76% | -11.05% | +3.82% | -21.05% |
| C2 MF-CSI800-IndNeut-ICIR | -6.66% | +14.11% | -0.76% | -20.77% | -5.90% | -16.99% |
| C3 ML-CSI800-LGBM-WF | +38.72% | +14.11% | -0.76% | +24.60% | +39.47% | -12.61% |
| C4 ML-CSI800-RankLGBM-WF | +3.13% | +14.11% | -0.76% | -10.98% | +3.89% | -15.18% |
| C5 MF-CSI800-RiskCtrl | -4.82% | +14.11% | -0.76% | -18.94% | -4.07% | -21.61% |
| C6 MF-ALL-Liquid-PV | -11.70% | +21.82% | -0.76% | -33.53% | -10.94% | -22.58% |
| #8 lowvol-daily-v1 (中证500) | +9.18% | +21.15% | +15.58% | -11.97% | -6.40% | -11.68% |
| S3 csi300-low-turnover-v1 | -1.51% | +3.12% | -5.20% | -4.62% | +3.69% | -12.84% |
| S7 csi500-high-250-v1 | +43.28% | +21.15% | +15.58% | +22.14% | +27.70% | -10.04% |


### 2022 年


| 策略 | 策略净收益 | 同池等权 | 指数基准 | 超额同池等权 | 超额指数 | 年内最大回撤 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | -19.27% | -15.28% | -21.32% | -3.99% | +2.04% | -24.99% |
| C2 MF-CSI800-IndNeut-ICIR | -25.02% | -15.28% | -21.32% | -9.74% | -3.71% | -31.30% |
| C3 ML-CSI800-LGBM-WF | -9.95% | -15.28% | -21.32% | +5.33% | +11.36% | -19.96% |
| C4 ML-CSI800-RankLGBM-WF | -7.16% | -15.28% | -21.32% | +8.12% | +14.15% | -14.59% |
| C5 MF-CSI800-RiskCtrl | -14.65% | -15.28% | -21.32% | +0.63% | +6.67% | -16.82% |
| C6 MF-ALL-Liquid-PV | -19.41% | -17.86% | -21.32% | -1.54% | +1.91% | -29.85% |
| #8 lowvol-daily-v1 (中证500) | +0.57% | -14.15% | -20.31% | +14.72% | +20.88% | -16.78% |
| S3 csi300-low-turnover-v1 | -4.52% | -17.39% | -21.63% | +12.87% | +17.11% | -13.85% |
| S7 csi500-high-250-v1 | -4.62% | -14.15% | -20.31% | +9.53% | +15.69% | -16.43% |


### 2023 年


| 策略 | 策略净收益 | 同池等权 | 指数基准 | 超额同池等权 | 超额指数 | 年内最大回撤 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | +2.88% | -4.34% | -10.37% | +7.22% | +13.25% | -11.97% |
| C2 MF-CSI800-IndNeut-ICIR | +3.73% | -4.34% | -10.37% | +8.07% | +14.10% | -11.01% |
| C3 ML-CSI800-LGBM-WF | -8.09% | -4.34% | -10.37% | -3.74% | +2.29% | -29.53% |
| C4 ML-CSI800-RankLGBM-WF | +5.52% | -4.34% | -10.37% | +9.87% | +15.90% | -9.86% |
| C5 MF-CSI800-RiskCtrl | +5.11% | -4.34% | -10.37% | +9.45% | +15.48% | -7.57% |
| C6 MF-ALL-Liquid-PV | -13.32% | -0.36% | -10.37% | -12.96% | -2.94% | -25.51% |
| #8 lowvol-daily-v1 (中证500) | +4.48% | -2.67% | -7.42% | +7.15% | +11.91% | -12.98% |
| S3 csi300-low-turnover-v1 | +10.52% | -7.28% | -11.38% | +17.80% | +21.90% | -13.76% |
| S7 csi500-high-250-v1 | -8.84% | -2.67% | -7.42% | -6.17% | -1.42% | -19.46% |


### 2024 年


| 策略 | 策略净收益 | 同池等权 | 指数基准 | 超额同池等权 | 超额指数 | 年内最大回撤 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | +22.00% | +10.22% | +12.20% | +11.77% | +9.80% | -10.76% |
| C2 MF-CSI800-IndNeut-ICIR | +12.38% | +10.22% | +12.20% | +2.16% | +0.18% | -16.92% |
| C3 ML-CSI800-LGBM-WF | -1.97% | +10.22% | +12.20% | -12.19% | -14.17% | -28.77% |
| C4 ML-CSI800-RankLGBM-WF | +27.11% | +10.22% | +12.20% | +16.89% | +14.91% | -8.21% |
| C5 MF-CSI800-RiskCtrl | +13.53% | +10.22% | +12.20% | +3.31% | +1.33% | -10.73% |
| C6 MF-ALL-Liquid-PV | +8.09% | +2.44% | +12.20% | +5.65% | -4.11% | -18.51% |
| #8 lowvol-daily-v1 (中证500) | +6.78% | +6.77% | +5.46% | +0.01% | +1.32% | -16.13% |
| S3 csi300-low-turnover-v1 | +24.69% | +15.68% | +14.68% | +9.01% | +10.01% | -13.92% |
| S7 csi500-high-250-v1 | +11.63% | +6.77% | +5.46% | +4.86% | +6.17% | -20.10% |


### 2025 年


| 策略 | 策略净收益 | 同池等权 | 指数基准 | 超额同池等权 | 超额指数 | 年内最大回撤 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | +2.42% | +25.95% | +20.89% | -23.54% | -18.47% | -15.17% |
| C2 MF-CSI800-IndNeut-ICIR | +4.64% | +25.95% | +20.89% | -21.31% | -16.24% | -12.77% |
| C3 ML-CSI800-LGBM-WF | +18.73% | +25.95% | +20.89% | -7.23% | -2.16% | -9.11% |
| C4 ML-CSI800-RankLGBM-WF | +6.13% | +25.95% | +20.89% | -19.83% | -14.76% | -8.41% |
| C5 MF-CSI800-RiskCtrl | -3.10% | +25.95% | +20.89% | -29.05% | -23.99% | -15.13% |
| C6 MF-ALL-Liquid-PV | +12.68% | +30.59% | +20.89% | -17.91% | -8.20% | -16.24% |
| #8 lowvol-daily-v1 (中证500) | +19.02% | +30.38% | +30.39% | -11.36% | -11.36% | -9.50% |
| S3 csi300-low-turnover-v1 | +4.77% | +18.71% | +17.66% | -13.94% | -12.89% | -9.35% |
| S7 csi500-high-250-v1 | +30.69% | +30.38% | +30.39% | +0.31% | +0.31% | -13.33% |


### 2026 年


| 策略 | 策略净收益 | 同池等权 | 指数基准 | 超额同池等权 | 超额指数 | 年内最大回撤 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | -12.84% | -7.43% | -13.35% | -5.41% | +0.51% | -28.27% |
| C2 MF-CSI800-IndNeut-ICIR | -1.83% | -7.43% | -13.35% | +5.60% | +11.52% | -18.30% |
| C3 ML-CSI800-LGBM-WF | -19.37% | -7.43% | -13.35% | -11.94% | -6.02% | -34.56% |
| C4 ML-CSI800-RankLGBM-WF | -1.49% | -7.43% | -13.35% | +5.95% | +11.86% | -17.36% |
| C5 MF-CSI800-RiskCtrl | -9.87% | -7.43% | -13.35% | -2.44% | +3.48% | -24.53% |
| C6 MF-ALL-Liquid-PV | -12.17% | -14.53% | -13.35% | +2.35% | +1.18% | -33.48% |
| #8 lowvol-daily-v1 (中证500) | -1.12% | -6.69% | -11.97% | +5.57% | +10.85% | -19.86% |
| S3 csi300-low-turnover-v1 | -1.08% | -9.12% | -13.88% | +8.04% | +12.80% | -13.14% |
| S7 csi500-high-250-v1 | +3.53% | -6.69% | -11.97% | +10.23% | +15.50% | -25.56% |



> 分年度胜负汇总（同池等权 / 指数）：C1 2/6、5/6；C2 3/6、3/6；C3 2/6、3/6；C4 4/6、5/6；C5 3/6、4/6；C6 2/6、2/6；底座 #8 4/6、4/6；S3 4/6、5/6；S7 5/6、5/6。

---

## 4. 消融、机制与 Walk-Forward 对照分析


### 4.1 行业中性化（C2 N1）vs 行业倾斜（C1 N2）


| 对比项 | C1 (N2 仅市值中性化 + 0.25 行业倾斜) | C2 (N1 严格行业+市值中性化) | 结论 |
| --- | --- | --- | --- |
| 净年化 | -1.22% | -3.03% | 本轮 N2 相对 N1 +1.81%，均远低于 +6% 超额门槛 |
| 毛年化 | +0.63% | -1.30% | 毛端 C1 略好，均接近 0 |
| 超额同池等权 | -4.27% | -6.09% | 均负；N2 略好但仍失败 |
| Sharpe(0%) | 0.040 | -0.077 | 均远低于 0.90 且为低位 |
| MaxDD | -37.86% | -39.50% | 均远劣于 -30%；N1 回撤略小 |
| 换手 | 7.77x | 7.72x | 相近，均低于 12x |
| 因子相关矩阵 maxAbs / meanAbs | 0.769 (F_IND_MOM–F_NP_ACCEL) / 0.217 | 0.558 (F_HIGH52–F_IND_MOM) / 0.110 | N1 降低因子间相关，但未转化为可用正收益 |


**消融结论**：修复公司行为与槽位后，N2 行业倾斜（C1）在净年化/Sharpe 上小幅好于 N1（C2），但两者毛年化均在 0 附近、净超额为负，均失败；N1 仅在 MaxDD 上略小（-39.50% vs -37.86%）。行业倾斜未构成有效的稳定 alpha，且两种中性化均未解决换手成本与选股信息不足。

### 4.2 `multi_factor`（C1/C2/C5）vs `tabular_ml`（C3/C4）vs Ridge 基线


| 模型 | 净年化 | 超额同池等权 | Sharpe(0%) | MaxDD | 换手 |
| --- | --- | --- | --- | --- | --- |
| C1 multi_factor Rolling ICIR (N2) | -1.22% | -4.27% | 0.040 | -37.86% | 7.77x |
| C2 multi_factor Rolling ICIR (N1) | -3.03% | -6.09% | -0.077 | -39.50% | 7.72x |
| C5 multi_factor + 市场宽度控仓 | -2.86% | -5.91% | -0.087 | -30.24% | 6.96x |
| C3 tabular_ml LGBM 回归目标 | +1.31% | -1.75% | 0.178 | -44.80% | 9.13x |
| C4 tabular_ml LGBM 排序目标 | +5.27% | +2.21% | 0.419 | -22.27% | 7.06x |
| Ridge 基线（C3 回归目标） | -5.12% | -8.18% | -0.121 | -45.55% | 6.22x |
| Ridge 基线（C4 排序目标） | +0.73% | -2.33% | 0.127 | -31.51% | 6.91x |


- 修复后 `tabular_ml` 相对 `multi_factor` 优势明显：C4 净年化 +5.27%（Sharpe 0.419，MaxDD -22.27%）显著好于 C1 -1.22%、C2 -3.03%、C5 -2.86%；但 `C4` 超额同池等权仅 +2.21%（门槛 +6%），Sharpe 0.419 仍低于 0.90 且低于底座最高 0.629。
- 与同特征 Ridge 基线相比：C3 相对 Ridge-C3 净年化 +6.43%（Sharpe +0.299）；C4 相对 Ridge-C4 净年化 +4.54%（Sharpe +0.292）。非线性模型确实优于线性 Ridge，但改善幅度仍不足以通过 G1/G2。
- **特征重要性**：C3 回归目标前 5 为 `F_IND_MOM` 17.56%、`F_HIGH52` 16.20%、`F_ABNORM_TURN` 15.61%、`F_IVOL` 11.18%、`F_SKEW` 10.27%；C4 排序目标前 5 为 `F_IVOL` 18.24%、`F_ABNORM_TURN` 14.41%、`F_IND_MOM` 13.64%、`F_HIGH52` 10.50%、`F_VP_CORR` 10.50%。两套目标均仍以量价微结构（IVOL/ABNORM_TURN/52 周新高）与行业动量为主；基本面边际因子（`F_NP_ACCEL`、`F_REV_CFO`）贡献靠后，说明本轮边际基本面未能提供稳定增量。
- **浅层 LGBM 的并列分数**：C3/C4 使用预登记 `max_depth=3, num_leaves=7`，最新截面 C4 第 6–20 名分数同为 0.009705、C3 第 2–20 名同为 0.01034，横截面排序粒度仍然偏粗；属预登记模型容量限制，未事后改超参。
- **multi_factor 权重**：C1 Rolling ICIR 最新权重主要集中于 `F_VP_CORR` 0.361、`F_IVOL` 0.293、`F_OVN_INTRA` 0.228，其余 ≤0.055；C2 主要在 `F_VP_CORR` 0.278、`F_OVN_INTRA` 0.250、`F_IVOL` 0.208、`F_SKEW` 0.087、`F_ABNORM_TURN` 0.064、`F_HIGH52` 0.060、`F_IND_MOM` 0.053；基本面三因子权重合计接近 0（C1 仅 `F_REV_CFO` 0.041，C2 为 0）。
- ML 滚动窗口数：C3/C4 各 30 个有效窗口（`settlement <= next_decision` purge）。

### 4.3 无控仓（C1）vs 市场宽度控仓（C5）


| 指标 | C1 | C5 | 差异/结论 |
| --- | --- | --- | --- |
| 净年化 | -1.22% | -2.86% | 控制仓位后 -1.64%，反而更差 |
| 超额同池等权 | -4.27% | -5.91% | -1.64% |
| Sharpe(0%) | 0.040 | -0.087 | Sharpe -0.127，风险调整收益下降 |
| MaxDD | -37.86% | -30.24% | 回撤收窄 7.62pp，但仍远未达到 C5 的 -20% G3 门槛 |
| 平均股票仓位 | 92.9% | 69.8% | 控仓规则确实触发降档（0.40/0.95 两档） |
| 换手 | 7.77x | 6.96x | 略降换手 |


**结论**：修复后 C5 的市场宽度控仓确实把 MaxDD 从 -37.86% 压到 -30.24%（收窄 7.62pp），但代价是净年化从 -1.22% 降至 -2.86%、Sharpe 从 0.040 降至 -0.087，仍明显不达 C5 的 G3 -20% 要求与 G1/G2。

### 4.4 CSI 800（C1）vs ALL.SH 流动性池（C6）


| 指标 | C1 (CSI800) | C6 (ALL.SH) | 结论 |
| --- | --- | --- | --- |
| 净年化 | -1.22% | -6.99% | 扩池 -5.77% |
| 超额同池等权 | -4.27% | -9.30% | C6 严重跑输自身全 A 等权池 |
| 超额指数 | +2.13% | -3.64% | C6 与 C1 差 -5.77% |
| Sharpe(0%) | 0.040 | -0.173 | 扩池后更差 |
| MaxDD | -37.86% | -48.22% | C6 回撤多 10.36pp |
| 换手 | 7.77x | 11.80x | C6 换手显著更高（修复定槽位后 11.80x，未超 12x） |
| 分年度跑赢指数 | 5/6 | 2/6 | C6 全样本外仅 2 年跑赢指数 |
| 拒单/订单(占比) | 3/2950 (0.10%) | 9/3593 (0.25%) | 全 A 池略高但仍低 |


**结论**：ALL.SH 流动性池（仅 A+B 纯量价，无基本面/股本）在修复复权与槽位后仍全面弱于 CSI 800，净年化 -6.99% vs -1.22%，MaxDD -48.22%，超额同池 -9.30%；扩池没有带来收益或分散增量，反而放大尾部与换手风险。

### 4.5 Walk-Forward 选参对照（12 窗滚动，train=24m/test=6m，`handoff=continuous_carry`）


| 策略 | WF净年化 | WF超额等权 | WF超额指数 | WF Sharpe(0%) | WF MaxDD | WF换手 | WF效率 | 窗口数 | 交接成本 | 最常选参(top_n/buffer) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | -4.31% | -7.37% | -0.97% | -0.120 | -44.74% | 8.46x | -0.537 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 20} |
| C2 MF-CSI800-IndNeut-ICIR | +3.57% | +0.51% | +6.91% | 0.280 | -36.05% | 8.08x | 0.970 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 15, 'buffer': 20} |
| C3 ML-CSI800-LGBM-WF | +1.47% | -1.59% | +4.82% | 0.186 | -44.43% | 9.99x | 0.731 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 20} |
| C4 ML-CSI800-RankLGBM-WF | +2.75% | -0.30% | +6.10% | 0.253 | -29.93% | 7.69x | 0.489 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 30} |
| C5 MF-CSI800-RiskCtrl | -4.94% | -7.99% | -1.59% | -0.218 | -35.24% | 7.64x | -2.670 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 30} |
| C6 MF-ALL-Liquid-PV | -6.30% | -8.61% | -2.96% | -0.137 | -49.64% | 12.68x | -0.543 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 20} |
| #8 lowvol-daily-v1 (中证500) | +4.99% | +0.10% | +4.44% | 0.368 | -25.87% | 1.39x | 0.673 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 30} |
| S3 csi300-low-turnover-v1 | +5.74% | +5.99% | +10.30% | 0.451 | -21.40% | 1.84x | 0.714 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 15, 'buffer': 20} |
| S7 csi500-high-250-v1 | +13.44% | +8.56% | +12.89% | 0.707 | -29.96% | 5.58x | 0.921 | 12 | handoff=continuous_carry, closeCost=0.0 | {'top_n': 20, 'buffer': 30} |


- Walk-Forward 选参后候选表现：C2 WF 净 +3.57%（Sharpe 0.280，效率 0.970）、C4 +2.75%（Sharpe 0.253，MaxDD -29.93%，效率 0.489）、C3 +1.47%（Sharpe 0.186）；但 C1/C5/C6 转负，且所有候选 WF 均未达到 G1（超额 ≥+6%）与 G2（Sharpe ≥0.90 且>底座）。
- 底座 WF 保持正收益且更强：`#8` +4.99%（Sharpe 0.368，效率 0.673）、`S3` +5.74%（0.451，效率 0.714）、`S7` +13.44%（0.707，效率 0.921）；候选无一超过底座 Sharpe（#8/S3/S7 最高 0.707）。
- 所有 WF 记录为 `handoff="continuous_carry"`，`totalHandoffCloseCost=0.0`（连续持仓交接，无强制清仓）。

---

## 5. 去重与分散增量矩阵（与 `#8`、`S3`、`S7`）

### 5.1 月度持仓重合度矩阵（9×9，按月末持仓交集 / max(|A|,|B|) 月均值）


|  | C1 | C2 | C3 | C4 | C5 | C6 | BASE8 | BASE_S3 | BASE_S7 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C1 | 100.0% | 29.8% | 5.1% | 7.6% | 99.8% | 17.5% | 2.2% | 4.8% | 0.6% |
| C2 | 29.8% | 100.0% | 3.9% | 4.4% | 29.8% | 6.2% | 5.9% | 4.0% | 3.3% |
| C3 | 5.1% | 3.9% | 100.0% | 7.9% | 5.1% | 1.7% | 1.2% | 1.6% | 1.6% |
| C4 | 7.6% | 4.4% | 7.9% | 100.0% | 7.6% | 2.7% | 4.4% | 7.3% | 3.2% |
| C5 | 99.8% | 29.8% | 5.1% | 7.6% | 100.0% | 17.5% | 2.2% | 4.7% | 0.6% |
| C6 | 17.5% | 6.2% | 1.7% | 2.7% | 17.5% | 100.0% | 0.6% | 1.4% | 0.0% |
| BASE8 | 2.2% | 5.9% | 1.2% | 4.4% | 2.2% | 0.6% | 100.0% | 0.0% | 16.0% |
| BASE_S3 | 4.8% | 4.0% | 1.6% | 7.3% | 4.7% | 1.4% | 0.0% | 100.0% | 0.0% |
| BASE_S7 | 0.6% | 3.3% | 1.6% | 3.2% | 0.6% | 0.0% | 16.0% | 0.0% | 100.0% |


### 5.2 日超额收益相关矩阵（策略日收益 − 同池等权日收益，9×9 Pearson）


|  | C1 | C2 | C3 | C4 | C5 | C6 | BASE8 | BASE_S3 | BASE_S7 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C1 | 1.000 | 0.271 | -0.135 | 0.436 | 0.896 | 0.620 | 0.228 | 0.176 | 0.269 |
| C2 | 0.271 | 1.000 | -0.149 | 0.356 | 0.274 | 0.212 | 0.301 | 0.248 | 0.055 |
| C3 | -0.135 | -0.149 | 1.000 | -0.101 | -0.144 | -0.142 | -0.136 | -0.040 | -0.118 |
| C4 | 0.436 | 0.356 | -0.101 | 1.000 | 0.511 | 0.395 | 0.603 | 0.570 | 0.245 |
| C5 | 0.896 | 0.274 | -0.144 | 0.511 | 1.000 | 0.569 | 0.315 | 0.305 | 0.306 |
| C6 | 0.620 | 0.212 | -0.142 | 0.395 | 0.569 | 1.000 | 0.277 | 0.196 | 0.156 |
| BASE8 | 0.228 | 0.301 | -0.136 | 0.603 | 0.315 | 0.277 | 1.000 | 0.614 | 0.190 |
| BASE_S3 | 0.176 | 0.248 | -0.040 | 0.570 | 0.305 | 0.196 | 0.614 | 1.000 | 0.130 |
| BASE_S7 | 0.269 | 0.055 | -0.118 | 0.245 | 0.306 | 0.156 | 0.190 | 0.130 | 1.000 |


### 5.3 对 3 条底座的 G5 去重核对


| 候选 | 与#8重合 | 与S3重合 | 与S7重合 | 与#8日超额相关 | 与S3日超额相关 | 与S7日超额相关 | G5 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| C1 MF-CSI800-IndTilt-ICIR | 2.2% | 4.8% | 0.6% | 0.228 | 0.176 | 0.269 | **PASS** |
| C2 MF-CSI800-IndNeut-ICIR | 5.9% | 4.0% | 3.3% | 0.301 | 0.248 | 0.055 | **PASS** |
| C3 ML-CSI800-LGBM-WF | 1.2% | 1.6% | 1.6% | -0.136 | -0.040 | -0.118 | **PASS** |
| C4 ML-CSI800-RankLGBM-WF | 4.4% | 7.3% | 3.2% | 0.603 | 0.570 | 0.245 | **FAIL** (相关max 0.603) |
| C5 MF-CSI800-RiskCtrl | 2.2% | 4.7% | 0.6% | 0.315 | 0.305 | 0.306 | **PASS** |
| C6 MF-ALL-Liquid-PV | 0.6% | 1.4% | 0.0% | 0.277 | 0.196 | 0.156 | **PASS** |


**解读**：候选与三条底座的持仓重合度普遍很低（候选×底座 0.0%–7.3%），说明不是换皮；但 `C4` 与 `#8`/`S3` 日超额相关达 0.603/0.570，超过 G5 的 0.50 红线（此外 C5 与 C1 仓位 99.8% 相同、相关 0.896，属同一信号叠加控仓）。低重合本身不能替代 G1/G2 收益门槛。

---

## 6. 最新截面（2026-12-21）Top 20 抽查与偏差说明

完整 9 条策略 Top20 在 `output/quant-multifactor-study-20261223/latest_top20.json`。以下抽查本轮最优候选 `C4` 的完整 Top20 与其余候选摘要；所有分数为原始信号值（非预期收益）。

### 6.1 最优候选 `C4 ML-CSI800-RankLGBM-WF` 最新 Top 20


| 排名 | 代码 | 名称 | 所属行业 | 原始分数 |
| --- | --- | --- | --- | --- |
| 1 | 601567.SH | 三星电气 | 仪器仪表制造业 | 0.053419 |
| 2 | 300012.SZ | 华测检测 | 专业技术服务业 | 0.031990 |
| 3 | 002436.SZ | 兴森科技 | 计算机、通信和其他电子设备制造业 | 0.029907 |
| 4 | 688578.SH | 艾力斯 | 医药制造业 | 0.012418 |
| 5 | 603806.SH | 福斯特 | 橡胶和塑料制品业 | 0.010018 |
| 6 | 000155.SZ | 川能动力 | 电力、热力生产和供应业 | 0.009705 |
| 7 | 000688.SZ | 国城矿业 | 有色金属矿采选业 | 0.009705 |
| 8 | 000792.SZ | 盐湖股份 | 化学原料和化学制品制造业 | 0.009705 |
| 9 | 000959.SZ | 首钢股份 | 黑色金属冶炼和压延加工业 | 0.009705 |
| 10 | 000960.SZ | 锡业股份 | 有色金属冶炼和压延加工业 | 0.009705 |
| 11 | 000967.SZ | 盈峰环境 | 专用设备制造业 | 0.009705 |
| 12 | 002028.SZ | 思源电气 | 电气机械和器材制造业 | 0.009705 |
| 13 | 002138.SZ | 顺络电子 | 计算机、通信和其他电子设备制造业 | 0.009705 |
| 14 | 002156.SZ | 通富微电 | 计算机、通信和其他电子设备制造业 | 0.009705 |
| 15 | 002294.SZ | 信立泰 | 医药制造业 | 0.009705 |
| 16 | 002335.SZ | 科华数据 | 电气机械和器材制造业 | 0.009705 |
| 17 | 002353.SZ | 杰瑞股份 | 专用设备制造业 | 0.009705 |
| 18 | 002409.SZ | 雅克科技 | 化学原料和化学制品制造业 | 0.009705 |
| 19 | 002484.SZ | 江海股份 | 计算机、通信和其他电子设备制造业 | 0.009705 |
| 20 | 002602.SZ | 世纪华通 | 互联网和相关服务 | 0.009705 |


> 并列说明：C4 第 6–20 名原始分数同为 0.009705（C3 第 2–20 名同为 0.01034），同分内按代码字典序排列；这是浅层强正则 LGBM（`num_leaves=7, max_depth=3`）输出粒度粗的实证，本阶段不做事后规则修补。

### 6.2 其余候选 Top 20 摘要（完整列表见 JSON）


- **C1 MF-CSI800-IndTilt-ICIR**（前 10 / 20）：1.601139.SH 深圳燃气(1.401)、2.002142.SZ 宁波银行(1.21)、3.601825.SH 沪农商行(1.174)、4.601098.SH 中南传媒(1.114)、5.601997.SH 贵阳银行(1.103)、6.600521.SH 华海药业(1.091)、7.601128.SH 常熟银行(1.086)、8.601077.SH 渝农商行(1.077)、9.600919.SH 江苏银行(1.057)、10.601000.SH 唐山港(1.053) ……（第 11–20 名见 `latest_top20.json`）

- **C2 MF-CSI800-IndNeut-ICIR**（前 10 / 20）：1.600660.SH 福耀玻璃(1.362)、2.600406.SH 国电南瑞(1.159)、3.002415.SZ 海康威视(1.145)、4.600166.SH 福田汽车(1.142)、5.600519.SH 贵州茅台(1.127)、6.600208.SH 衢州发展(1.089)、7.600741.SH 华域汽车(1.054)、8.600875.SH 东方电气(1.042)、9.600801.SH 华新建材(1.003)、10.601877.SH 正泰电器(0.9759) ……（第 11–20 名见 `latest_top20.json`）

- **C3 ML-CSI800-LGBM-WF**（前 10 / 20）：1.002436.SZ 兴森科技(0.01355)、2.000060.SZ 中金岭南(0.01034)、3.000155.SZ 川能动力(0.01034)、4.000338.SZ 潍柴动力(0.01034)、5.000629.SZ 钒钛股份(0.01034)、6.000703.SZ 恒逸石化(0.01034)、7.000725.SZ 京东方A(0.01034)、8.000733.SZ 振华科技(0.01034)、9.000737.SZ 北方铜业(0.01034)、10.000830.SZ 鲁西化工(0.01034) ……（第 11–20 名见 `latest_top20.json`）

- **C5 MF-CSI800-RiskCtrl**（前 10 / 20）：1.601139.SH 深圳燃气(1.401)、2.002142.SZ 宁波银行(1.21)、3.601825.SH 沪农商行(1.174)、4.601098.SH 中南传媒(1.114)、5.601997.SH 贵阳银行(1.103)、6.600521.SH 华海药业(1.091)、7.601128.SH 常熟银行(1.086)、8.601077.SH 渝农商行(1.077)、9.600919.SH 江苏银行(1.057)、10.601000.SH 唐山港(1.053) ……（第 11–20 名见 `latest_top20.json`）

- **C6 MF-ALL-Liquid-PV**（前 10 / 20）：1.600257.SH 大湖股份(1.781)、2.300347.SZ 泰格医药(1.267)、3.002142.SZ 宁波银行(1.2)、4.601825.SH 沪农商行(1.195)、5.002458.SZ 益生股份(1.167)、6.300149.SZ 睿智医药(1.167)、7.002083.SZ 孚日股份(1.158)、8.605198.SH 安德利(1.14)、9.688238.SH 和元生物(1.128)、10.600000.SH 浦发银行(1.117) ……（第 11–20 名见 `latest_top20.json`）


**幸存者/重述偏差与数据局限披露**：
- CSI 800 历史成分中 73/1,500（4.9%）已退市历史成分缺少本地东财业绩报表行（新鲜财报覆盖约 93.8%–94.4%），基本面因子仍存在一定幸存者偏差；`ALL.SH` 虽有 343 只已退市历史成分且价格较完整，但 `shares`/`financials`/`cn-st` 仅覆盖中证 800 约 26%，因此 C6 仅用量价 A+B 因子。
- 东财业绩报表为最新重述值 + 原始公告日 `knownAt` 口径；G07 保证不使用未来 `knownAt` 公告，但不能消除重述值本身偏差；`cn-st` CSI 800 覆盖约 97.9%，缺失格不静默视作优质（见第 7 节覆盖诊断）。
- 2026-12-21 Top20 仅作截面抽查，不是实盘推荐；在候选未通过 G1–G8 前不接入荐股。

---

## 7. G07 防前视、完整链路 lookahead 与数据诊断

### 7.1 公司行为加载统计（本轮修复后实测）

- 本地 Market actions 读取原始行 `125,125` 条；解析合并后有效公司行为 `35,016` 条，覆盖 `5143/5564` 只标的（>3000 硬断言通过）；其中现金分红事件 33,634、送转/拆股事件 4,165。
- 复权/拆股倍率非 1 格数：`mp != 1` **9,835,988** 格，`mv != 1` **2,758,402** 格（原失效缓存均为 0）；现金分红异常（`cash_dividend >= prev_close`）记录数 **0**（如有会显式告警剥离现金腿并保留拆股腿，本轮为 0）。
- 公司行为按交易日对齐并填入 `ex_session_id` 与 `ex_time_ns = open_times_ms * 1e6`；同日显式事件优先于 `factor` 行（不重复乘算），仅纯 `factor` 行回退 ratio/dividendFactor；`shares` 对齐使用 `_ms_to_day` 修复。

### 7.2 G07 扰动 bit-exact 实测

- CSI 800（`panel_800`，10 因子 + `HARD_FILTER`）：`g07.csi800.passed = true`，截止日 `2024-06-28`，cutoff 之后 602 行行情/成交额/复权/公司行为/财报/ST/行业全部大幅扰动；10 个因子全部 `exact=true, mismatches=0, maxAbsDiff=0.0`，`hardFilter.exclude` 与原因掩码 bit-exact（`excludeMismatches=0, reasonsExact=true`）。
- ALL.SH（`panel_all`，7 个 A+B 因子，`include_hard_filter=false`）：`g07.all.passed = true`，截止日 `2024-06-28`，7 个因子全部 bit-exact（`mismatches=0, maxAbsDiff=0.0`）。

### 7.3 完整候选链路 `check_signal_lookahead` 实测

本轮不再使用 1–2 因子简化代理，改为执行各候选完整信号合成链路（因子 + HARD_FILTER + 中性化/NO_SIZE + 原生 generator；C5 暴露因果性一并纳入）：


| 候选 | 状态 | leaked | maxDiff(vs tol 1e-9) | 截断点 | 覆盖链路 |
| --- | --- | --- | --- | --- | --- |
| C1 | clean | False | 0.0 | 2022-03-09 (bar 1162), 2024-07-29 (bar 1742) | full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator) |
| C2 | clean | False | 0.0 | 2022-03-09 (bar 1162), 2024-07-29 (bar 1742) | full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator) |
| C3 | clean | False | 6.938893903907228e-18 | 2022-03-09 (bar 1162), 2024-07-29 (bar 1742) | full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator) |
| C4 | clean | False | 1.3877787807814457e-17 | 2022-03-09 (bar 1162), 2024-07-29 (bar 1742) | full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator) |
| C5 | clean | False | 0.0 | 2022-03-09 (bar 1162), 2024-07-29 (bar 1742) | full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator) |
| C6 | clean | False | 0.0 | 2022-03-09 (bar 1162) | full candidate chain (factors + HARD_FILTER + neutralization/NO_SIZE + generator) |


- 全 6 候选 `status="clean"`、`leaked=false`、`mismatchBars=0`；C3 `maxDiff=6.94e-18`、C4 `maxDiff=1.39e-17` 为浮点舍入误差（远小于 tol 1e-9）。
- 说明：C1–C5 使用 50%/75% 两个截断点；C6 全 A 5,000+ 列完整链路单次计算量大，使用 50% 单一截断点（`cutoffFractions=[0.5]`），仍覆盖完整 7 因子 + NO_SIZE + `generate_multi_factor`，并按 `--g07-only C6` 分步执行避免单步超过 10 分钟。
- 同时修复 `SignalPanel.truncate()` 未裁剪 `delisted_last_bar` 导致截断面板 `forward_returns` 越界的平台 bug（`modules/quant/native/signal_engine/panel.py`）。

### 7.4 `HARD_FILTER` 覆盖与剔除诊断（CSI 800）

- 全样本：`totalCells=3,542,575`；ST 已知 3,055,104（缺失 487,471）；财报已知 2,580,355（缺失 962,220）；两者皆缺 336,546；`excludedCells=493,839`。
- 纯样本外：`oosMemberCells=2,205,150`，成员有效格 `1,155,496`，`oosPoolBaseCells=1,154,256`，`oosStKnownCells=1,155,346`，`oosExcludedCells=156,553`。
- 样本外条件命中：ST 323 格、连续亏损 61,315 格、现金流恶化 95,010 格；限定 `pool_base` 内为 323 / 61,222 / 94,885（同格可多条件命中）。

---

## 8. Quant 对象沉淀（幂等注册）

脚本：`scripts/register_quant_multifactor_objects.py`（支持 `--dry-run`，通过 `object_store` / `SignalAdapter` / `StrategyAdapter` 公开 handler 创建/更新，幂等比对 mode/settings/code；不触碰原有归档对象）。

- 本轮重跑后第一次 `--dry-run`：`update=6`（6 个缓冲带 Strategy 同步定槽位代码）、`create=1`（新最优 `C4` 的 Walk-Forward 记录 `run-qac1214-wf-c4`）、`delete_stale=1`（旧 `run-qac1214-wf-c3` 软删除并清理目录）、`unchanged=6`（6 个 Signal 配置快照不变）；实跑结果相同（`updated=6, created=1, deleted_stale=1, unchanged=6`）。
- 再次 `--dry-run`：**`unchanged=13`**（6 Signals + 6 Strategies + 1 qrun），无重复对象、无版本继续递增；原有 3 个归档信号 `sig_50bef25b59d647 沪深300股息率(月)`、`sig_cdff5b11ca8e49 中证500低波动(月)`、`sig_ce8a9382e9f943 中证500反转(月)` 内容与目录哈希与基线完全一致（`archiveSignalsIntact=True`），`output/quant-store-backup-qac1212/` 保留未触碰。
- 对象清单（workspace `8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0`）：

| 类别 | 对象 ID | 名称 | 说明 |
| --- | --- | --- | --- |
| Signal | `sig_503fcc218e5548` | QAC-1214 C1 MF-CSI800-IndTilt-ICIR [multi_factor] | multi_factor 预登记配置（rolling_icir/window=120/minValid=40/clip_zero，10 因子名与 N2 备注）；本轮 unchanged |
| Signal | `sig_6c8aa2ed51d345` | QAC-1214 C2 MF-CSI800-IndNeut-ICIR [multi_factor] | 同上，N1 消融配置；unchanged |
| Signal | `sig_c8cbe32c61d047` | QAC-1214 C3 ML-CSI800-LGBM-WF [tabular_ml] | tabular_ml 配置（LightGBM 浅层强正则、500/60/60、seed=42）；unchanged |
| Signal | `sig_f8216ab058ab42` | QAC-1214 C4 ML-CSI800-RankLGBM-WF [tabular_ml] | 同上，排序目标；unchanged |
| Signal | `sig_dd9c0dbaf1a24b` | QAC-1214 C5 MF-CSI800-RiskCtrl [multi_factor] | multi_factor + 两档控仓参数；unchanged |
| Signal | `sig_b5a0e11869d048` | QAC-1214 C6 MF-ALL-Liquid-PV [multi_factor] | multi_factor + 7 个 A+B 因子；unchanged |
| Strategy | `str_84df72429bfe4a` | QAC-1214 C1 缓冲带策略 (Top20/Buf30/Reb10) | 定槽位缓冲带代码，top_n=20/buffer=30/rebalance_every=10/invest=0.95；v2 |
| Strategy | `str_3dbbde72338f47` | QAC-1214 C2 缓冲带策略 (Top20/Buf30/Reb10) | 同上；v2 |
| Strategy | `str_04f56c132c9b4f` | QAC-1214 C3 缓冲带策略 (Top20/Buf30/Reb10) | 同上；v2 |
| Strategy | `str_544a10eddb9541` | QAC-1214 C4 缓冲带策略 (Top20/Buf30/Reb10) | 同上；v2（当前最优 `C4` 的 Walk-Forward 记录挂载对象） |
| Strategy | `str_3cbac01a35c54a` | QAC-1214 C5 缓冲带策略 (Top20/Buf30/Reb10) | 同上，`use_exposure=true`；v2 |
| Strategy | `str_b9e68910d4a447` | QAC-1214 C6 缓冲带策略 (Top20/Buf30/Reb10) | 同上；v2 |
| Run (`qrun`) | `run-qac1214-wf-c4` | QAC-1214 C4 连续 Walk-Forward 对照（12 窗 rolling 24m/6m） | `walk_forward` / `completed`，挂载 `str_544a10eddb9541`，含 12 窗 `walk_forward.json`（1446 点拼接曲线）、`report.json`、`analyses/lookahead.json` |

> 注：6 个 Signal 仍是预登记配置/诊断快照（`inputs=[]`，未将数 GB 因子面板发布为 library snapshot），全量信号/回测复现以 `scripts/quant_multifactor_study.py` 及其缓存与报告为准。

---

## 9. 诚实结论与下一步建议

### 9.1 结论

1. **0/6 候选通过 G1–G8**，`G8.selected=[]`。修复公司行为与缓冲带定槽位后，结果从旧版“全候选负年化”修正为 **-6.99% ~ +5.27%**，其中 `C4` 达到净年化 +5.27%、Sharpe 0.419、MaxDD -22.27%；但 `C4` 仍不满足 **G1**（超额同池等权 +2.21% < +6%）、**G2**（Sharpe 0.419 < 0.90 且 < 底座最高 0.629）、**G4**（同池等权仅 4/6 < 5/6）、**G5**（与 #8/S3 日超额相关 0.603/0.570 > 0.50）。
2. 候选毛年化区间 **-4.24% ~ +6.73%**：C2/C5/C6 毛端仍为负；C1 毛端 +0.63% 但成本后转为 -1.22%；仅 C3（毛 +3.64%/净 +1.31%）与 C4（毛 +6.73%/净 +5.27%）毛净双正。C4 成本后 +5.27% 年化仍低于底座 `#8`/`S3`/`S7` `#8`/`S3`/`S7`（三者净年化 6.58%/5.28%/11.65%，底座最高 Sharpe `#8` 0.456、`S3` 0.421、`S7` 0.629），候选未显示出相对底座的稳健增量。
3. G07 全部 bit-exact 且 6 候选完整链路 lookahead 全 `clean`，说明实现修复后仍失败于**因子信息含量不足 + 换手成本（候选年化成本约 1.4%–2.8%）+ 浅层 LGBM 排序粒度粗**，不是前视/复权实现错误。
4. 旧版 `run-qac1214-wf-c3` 记录已按新最优动态更新为 `run-qac1214-wf-c4`；`modules/recommendation` 保持零改动，Stage 3 不应启动。

### 9.2 下一步建议（不得将本轮结果用于事后调参）

- **不启动 Stage 3 / 不接入荐股**：QAC-1213 保持 `backlog`，请规划者与负责人按 G8 接受负结果并留档/取消后续阶段；本单所有缓存与报告更新留在本地，不 push。
- 若负责人决定开新一轮研究，必须重新提交新的预登记文档与独立门槛；可参考本轮定量证据：
  1. **优先研究换手/成本**：候选 C4 换手 7.06x、年化成本 1.46%，虽比旧版已改善，但仍需进一步压缩；下一轮可预登记更长调仓周期或换手惩罚约束，但在本轮之后只能作为新假设，不得回改本轮参数。
  2. **因子方向**：C4 特征重要性集中在 `F_IVOL`、`F_ABNORM_TURN`、`F_IND_MOM`、`F_HIGH52`、`F_VP_CORR`，量价微结构主导；基本面边际因子贡献低。下一轮若继续免费数据路线，建议引入低相关的新数据源（如历史分钟/日内或产业链景气，注意本地历史日内覆盖为 0），并重新做因子正交化；同时改善浅层 LGBM 并列分数问题（在预登记阶段固定更细粒度输出）。
  3. **池子**：`ALL.SH` 扩池本轮全面较差（C6 净年化 -6.99%、MDD -48.22%、超额同池 -9.30%），下一轮优先深耕 CSI 800，或先补齐全 A 的 shares/financials/ST 数据覆盖后再评估扩池。
  4. **底座价值**：`#8`/`S3`/`S7` 在修复真实公司行为后仍保持正收益与较高 Sharpe（#8 0.456、S3 0.421、S7 0.629），本轮多因子组合未能稳定超越；若后续不开展新预登记，维持现有 3 条底座观察即可。

---

## 10. 验收与复跑记录（本次修复提交）

- 代码/文档变更：`scripts/quant_multifactor_study.py`（公司行为修复、定槽位策略、完整链路 lookahead + 分步缓存、Ridge 阶段）、`scripts/register_quant_multifactor_objects.py`（定槽位代码、动态选优/旧 run 清理）、`modules/quant/native/signal_engine/panel.py`（`truncate` 剪裁 delisted_last_bar）、`modules/quant/native/signal_engine/generators.py`（沿用 Stage 2 `max_depth`/`reg_lambda` 透传）、`tests/unit/quant/test_quant_multifactor_stage2.py`（新增单测）、`docs/quant-multifactor-oos-report.md`（本报告）。
- 必跑验证结果（全部通过）：
  - `.venv/bin/pytest tests/unit/quant/test_signal_financials_st.py tests/unit/test_quant_v039_core.py tests/unit/quant/test_quant_multifactor_stage2.py -q` → **44 passed**（仅 starlette TestClient DeprecationWarning）。
  - `.venv/bin/python scripts/contracts/generate.py --check` → exit 0（无契约差异）。
  - `.venv/bin/pytest tests/governance/test_private_parity.py -q` → **7 passed**。
  - `.venv/bin/python -m scripts.register_quant_multifactor_objects --dry-run` → **`unchanged=13`, `archived signals intact: True`**（见第 8 节）。
  - `ruff check` 对 `scripts/quant_multifactor_lib.py`、`scripts/quant_multifactor_study.py`、`scripts/register_quant_multifactor_objects.py`、`modules/quant/native/signal_engine/generators.py`、`modules/quant/native/signal_engine/panel.py`、`tests/unit/quant/test_quant_multifactor_stage2.py` 全部通过；`git diff --check` 通过。
- 复跑阶段耗时（均分步执行避免单步超过 10 分钟）：`main` 6m22s（清空缓存后完整重算 market/signals/9 主测）、9 条 `wf --wf-only` 各 19–95s、`g07 --g07-only perturb` 2m17s、lookahead C1 1m56s / C2 2m16s / C5 2m01s / C3 1m28s / C4 1m34s / C6 7m13s、`ridge` 1m03s、`assemble` 9s。
- 红线：全程本地只读 Market（`fill="none"`）；未 `git push`；未重启 `talyx.service`；未启第二实例；`modules/recommendation` 零改动；归档 3 信号与 `output/quant-store-backup-qac1212/` 未受触碰。
