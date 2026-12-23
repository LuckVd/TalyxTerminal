# 选项 B 策略预登记方案：低相关底座组合配权 + 低换手降频多因子

> **状态**：实验前定稿（2026-12-23，QAC-1226 / QAC-1229 Stage 1）。
> 本文档在运行任何选项 B 样本外实验之前写死候选清单、口径、资金、模型参数与晋级门槛；
> **不包含任何选项 B 样本外回测结果**。Stage 2 必须严格按本文执行，禁止看结果后调参、改窗口、换股票池或放宽任何门槛。

## 1. 目标与红线

- 数据：仅使用本地免费 Market 库（只读 `fill="none"`），不调用 Baostock、不访问外部网络、不新增采集。
- 执行竞价：复用 Quant `v0.3.90` `ClockEngine` + `run_walk_forward(handoff="continuous_carry")` 与
  `scripts/quant_multifactor_study.py` 已验证的公司行为解析（`_parse_corporate_actions`）。
- 安全边界：只做研究/回测/静态验证；不改动 `modules/recommendation`，不修改现有 3 条荐股底座
  （`lowvol-daily-v1`、`csi300-low-turnover-v1`、`csi500-high-250-v1`）及其 `digest()`，
  不修改/删除已有 3 个 Quant 归档信号对象与 `output/quant-store-backup-qac1212/`，
  不 `git push`、不重启 `talyx.service`、不启动第二实例。

## 2. 统一评测与真实撮合口径

### 2.1 样本区间

- **纯样本外（OOS）区间**：`2021-01-04 ~ 2026-12-21`（6 个完整自然年，2021–2026）。
- **预热与首窗训练**：`2018-01 ~ 2020-12` 仅用于指标预热、协方差估计与首窗训练，**不计入 OOS 门禁统计**。
- 所有候选与单腿基线必须在**完全相同**的 OOS 区间、相同真实撮合引擎下重跑对照。

### 2.2 真实 A 股撮合口径

- 引擎：Quant `v0.3.90` `ClockEngine`；连续持仓回放 `run_walk_forward(handoff="continuous_carry")`。
- 成交：调仓信号于 `t` 日收盘生成，`nextOpen` 成交。
- 公司行为：复用 `_parse_corporate_actions` 的真实分红/送转/拆股解析（显式现金分红/送转优先，纯 `factor`
  回退仅用于无显式动作日；现金分红以 `cash_dividend`、送转以 `split_ratio` 进入撮合），禁止同日 `factor` 与送转相乘。
- 约束：真实 A 股 T+1；停牌按原价保留且不可成交；涨跌停拒单（主板 10%、ST 5%、
  创业板/科创板 20%，上市初期无涨跌停按研究脚本已验证数组）；整手（主板/创业板 100 股整数倍，
  科创板 200 股起 + 1 股步长；零股卖出沿用引擎规则）。
- 费用：双边佣金 3bp（每笔最低 5 元）+ 滑点 5bp + 历史真实印花税（2023-08-28 前卖出 10bp，
  2023-08-28 起卖出 5bp）。
- 层间实现差：赛道一同时输出 Quant 原生 Allocation 腿收益层与真实个股层聚合撮合，
  **所有晋级门槛严格按真实个股层净结果裁决**。

### 2.3 资金口径

| 用途 | 初始资金 |
| --- | --- |
| 赛道一主测（`P1`–`P6`） | **3,000,000 CNY**（对应每条底座 100 万，保持单股名义资金与单腿 100 万基准 1:1 可比，避免 50–70 只持仓被整手门槛截断） |
| 赛道一强制整手敏感性对照 | **1,000,000 CNY**（完整披露实现差） |
| 赛道二（`M1`–`M5`） | **1,000,000 CNY** |
| 单腿基线（`#8`/`S3`/`S7`/`A4`） | **1,000,000 CNY** |

### 2.4 单腿基线复现口径（固定，不参与调参）

| 代号 | 策略 | 池 | 固定槽位与参数 |
| --- | --- | --- | --- |
| `#8` | `lowvol-daily-v1` | CSI 500 | `top_n=20, buffer=30, rebalance_every=10, invest=0.95` |
| `S3` | `csi300-low-turnover-v1` | CSI 300 | `top_n=20, buffer=30, rebalance_every=10, invest=0.95` |
| `S7` | `csi500-high-250-v1` | CSI 500 | `top_n=20, buffer=30, rebalance_every=10, invest=0.95` |
| `A4` | `csi300-frog-pan-250-v1`（路径平滑动量，CSI 300） | CSI 300 | `top_n=15, buffer=20, rebalance_every=20, invest=0.95` |

`A4` 信号定义（严格因果）：`Ret(t-20, t-250) * PosDaysRatio(t-250..t-20)`，
其中 `Ret(t-20, t-250) = close[t-20]/close[t-250] - 1`，
`PosDaysRatio` 为 `t-250..t-20` 窗口内日收益为正的占比；
随后截面 MAD3 缩尾 → Zscore → 行业 + ln 市值（CSRC 行业哑变量与 `ln(raw_close * shares)`）N1 中性化。
预登记门槛中引用的固定基线参照仅为 QAC-1212 既有 `S7` Sharpe 0.629（用于 `+0.10` 相对门槛校验），
不是本轮选项 B 实验的结果；本轮所有基线必须在同一引擎、同一 OOS 区间重跑后再裁决。

## 3. 赛道一：低相关底座组合配权（`P1`–`P6`）

### 3.1 双层核验与聚合规则

- **层 A（腿收益层）**：Quant 原生 Allocation / 同口径因果配权，以单腿日收益为输入，输出腿权轨迹与净值指标。
- **层 B（真实个股层，主裁决）**：`MultiLegPortfolioStrategy` on `ClockEngine`，真实整手/税费/涨跌停撮合。
- 聚合与防微调规则：
  - 腿权每 **20 交易日（月度）** 评估一次；
  - 仅当任一腿权漂移 `|W_actual - W_target| > 0.03`、组合总仓位变动 `> 0.05`，
    或任一成分腿触发内部换仓时下发调仓；
  - 个股层汇总目标权重 `w_i(t) = sum_k W_k(t) * w_{k,i}(t)`，跨腿重合标的自动净额抵消；
  - 非清仓个股权重变动 `< 0.0025`（25bp 死区）跳过，以免无谓整手抖动；清仓标的始终执行。
  - 所有腿权仅使用 `<= t` 已结算历史收益计算，禁止未来信息。

### 3.2 预登记候选

| 编号 | 名称 | 成分腿 | 配权与控仓规则（全部严格因果） |
| --- | --- | --- | --- |
| `P1` | `Port-3Base-EW` | `#8 + S3 + S7` | 等权 1/3 each，总仓位 0.95，月度 + 3% 漂移阈值 |
| `P2` | `Port-3Base-InvVol60` | `#8 + S3 + S7` | 因果 60 日滚动倒数波动率加权，单腿权 `[0.15, 0.55]`，总仓位 0.95，月度 + 3% 漂移阈值 |
| `P3` | `Port-3Base-RP120` | `#8 + S3 + S7` | 因果 120 日 Ledoit-Wolf 收缩协方差风险平价（Quant 原生 `risk_parity` + `ledoit_wolf`），单腿权 `[0.15, 0.55]`，总仓位 0.95，月度 + 3% 漂移阈值 |
| `P4` | `Port-3Base-InvVol-VT12` | `#8 + S3 + S7` | `P2` 基础 + 因果 12% 目标波动率控仓：基于截至 `t` 日已实现 20 日腿收益协方差计算当前目标权重组合年化波动 `sigma_20(t)`，暴露 `invest(t)=clip(0.12/sigma_20(t), 0.35, 0.95)`，5% 暴露变动死区，余留现金 |
| `P5` | `Port-3Base-SatA4-RP120` | `#8 + S3 + S7 + A4` | 因果 120 日 Ledoit-Wolf 风险平价；卫星腿 `A4` 权重硬限制 `[0.05, 0.20]`，三底座各 `[0.15, 0.50]`，总仓位 0.95 |
| `P6` | `Port-3Base-SatA4-InvVol-VT12` | `#8 + S3 + S7 + A4` | 因果 60 日倒数波动率加权（`A4` 限 `[0.05, 0.20]`，三底座 `[0.15, 0.50]`）+ 因果 12% 目标波动率控仓（暴露 `[0.35, 0.95]`） |

### 3.3 不可放宽晋级门槛（`T1-G1`–`T1-G6`，按真实个股层 3M 净结果裁决）

- **`T1-G1`**：Sharpe（`rf=0%`）**≥ 0.75**，且高于 3 条单腿底座最高值至少 `+0.10`
  （固定基线最高 `S7` 0.629，因此门槛实际要求 ≥ 0.75 且至少高于同期重跑底座最高值 +0.10）。
- **`T1-G2`**：MaxDD **≥ -20.0%**。
- **`T1-G3`**：净年化 **≥ +7.5%**，且分年度跑赢 `000906.SH` **≥ 5/6 年**、
  跑赢 CSI 800 等权池 **≥ 4/6 年**。
- **`T1-G4`**：真实个股层年化单边换手 **≤ 4.0x**，无爆仓/退化空仓，完整披露涨跌停拒单与 3M vs 1M 敏感性。
- **`T1-G5`**：全部腿信号与组合权重通过 G07 扰动 bit-exact 校验及因果/lookahead 校验。
- **`T1-G6`**：最多入选 1 套主推组合（按 Sharpe 优先、Calmar 次之）；0 条过关则不接入。

## 4. 赛道二：低换手降频多因子（`M1`–`M5`，CSI 800 主研池）

### 4.1 主研池与前置过滤

- 主研池：CSI 800（时点成员 `000300.SH ∪ 000905.SH`，`panel.member`），流动性/停牌/新股过滤沿用
  `filter_mask(filter_halted=True, new_listing_days=60, illiquid_percentile=0.0)`。
- 前置硬排雷：复用 `HARD_FILTER`（时点 `knownAt <= close_time[t]`、最新报告期 ≤ 270 天；
  ST 剔除、连续亏损 `PARENT_NETPROFIT_TTM<0 且 PARENT_NETPROFIT<0`、
  经营现金流恶化 `PARENT_NETPROFIT_TTM>0 且 (MGJYXJJE_TTM<0 连续两期或 MGJYXJJE_TTM < -0.5*|BASIC_EPS_TTM|)`）；
  缺记录不静默视为优质，必须披露覆盖诊断。

### 4.2 慢变量特征集 `SLOW_V2`（8 个严格因果特征）

| 因子 | 定义 | 窗口/最小样本 |
| --- | --- | --- |
| `S_IVOL_120` | 120 日特质波动率：对 CSI 800 等权日收益做因果滚动 OLS 残差标准差，取负 `-std(resid)` | 120d，min 80d |
| `S_HIGH52_SMOOTH` | `close / max_250d(high)` 的 20 日指数平滑（`ewm(span=20, adjust=False)`） | 250d，min 125d |
| `S_MOM_12_1` | 250d-skip-20d 风险调整动量 `(close[t-20]/close[t-250]-1) / std_230d(ret)` | 230d，min 115d |
| `S_TURN_TREND` | `-log(mean_60d(amount) / mean_240d(amount))` | 60d/240d，长窗 min 120d |
| `S_SKEW_120` | `-skew_120d(ret)` | 120d，min 80d |
| `S_IND_MOM_SLOW` | CSRC 行业留一 120d/240d 混合相对动量：`0.5*ret_120d + 0.5*ret_240d` 减池等权混合动量 | 120d/240d |
| `S_ROE_QUAL` | 时点财报 `0.5*z(WEIGHTAVG_ROE_TTM) + 0.5*z(WEIGHTAVG_ROE_TTM(t)-WEIGHTAVG_ROE_TTM(t-4q))` | 新鲜度 ≤ 270 天，`knownAt <= close_time[t]` |
| `S_CFO_ACCEL` | 时点财报 `0.5*z(YOYOR(t)-YOYOR(prev_q)) + 0.5*z((MGJYXJJE_TTM-BASIC_EPS_TTM)/max(abs(BPS),1.0))` | 新鲜度 ≤ 270 天，复用 `BPS` 分母下限 1.0 |

### 4.3 标签与调仓口径

- 标签周期：`holding=20` 交易日、`next_open_to_next_open` 前瞻收益，目标为截面秩-Zscore；
- 严格 purge：`settlement_times <= next_decision`（`generate_tabular_ml` 的 `build_rolling_splits` 硬校验）；
- 主测固定缓冲带：固定 Top-20 槽位、`buffer` 为保留/卖出带宽（跌出 `Top(20+buffer)` 卖出，空位按排名补齐），
  初始资金 1M CNY、`invest=0.95`。

### 4.4 预登记候选

| 编号 | 名称 | 模型 / 合成 | 调仓与换手控制 |
| --- | --- | --- | --- |
| `M1` | `LT-CSI800-SlowICIR-20d` | Quant 原生 `multi_factor`：`rolling_icir, holding=20, window=240, min_valid=60, clip_zero`，L1 归一；`N2` 市值中性化 + 0.25 行业慢动量倾斜 | `rebalance_every=20, top_n=20, buffer=60` |
| `M2` | `LT-CSI800-ElasticNet-20d` | Quant 原生 `tabular_ml` 新增 `elasticnet`：`alpha=0.05, l1_ratio=0.5`，20d 截面秩-Zscore 目标，`train=500, val=0, test=60` 严格 purge；`N1` 行业+市值中性化特征 | `rebalance_every=20, top_n=20, buffer=60` |
| `M3` | `LT-CSI800-LGBMEns-20d` | 3-Seed（`42, 102, 202`）正则 LightGBM 集成：`num_leaves=23, max_depth=5, min_child_samples=120, reg_lambda=15.0, reg_alpha=1.0, colsample_bytree=0.75, subsample=0.8, learning_rate=0.025, n_estimators=150`，early stopping 20；20d 截面秩-Zscore 目标；`train=500, val=60, test=60` 严格 purge；同步输出 Ridge `alpha=300` 对照 | `rebalance_every=20, top_n=20, buffer=60` |
| `M4` | `LT-CSI800-LGBMEns-40d` | 同 `M3` 信号 | 双月频 `rebalance_every=40, top_n=20, buffer=60` |
| `M5` | `LT-CSI800-LGBMEns-Sticky20d` | 同 `M3` 信号 | `rebalance_every=20, top_n=20, buffer=40` + 已持仓温和粘性加分：对当前持仓且仍在有效池内的标的施加 `+0.35 * cs_std(score)` 后再定固定槽位排序 |

### 4.5 不可放宽晋级门槛（`T2-G1`–`T2-G7`）

- **`T2-G1`**：纯样本外净年化超额 CSI 800 等权池 **≥ +4.0%**，且超额 `000906.SH` **≥ +6.0%**。
- **`T2-G2`**：Sharpe（`rf=0%`）**≥ 0.80**，且严格高于 3 条单腿底座最高值。
- **`T2-G3`**：MaxDD **≥ -25.0%**。
- **`T2-G4`**：分年度跑赢 `000906.SH` **≥ 5/6 年**，且跑赢 CSI 800 等权池 **≥ 4/6 年**。
- **`T2-G5`**：年化单边换手 **≤ 5.0x**，无爆仓/退化空仓；最新截面及 OOS 各调仓日 Top-20
  中位唯一分值数 **≥ 18/20**（确证消除浅层树并列退化）。
- **`T2-G6`**：与 `#8`/`S3`/`S7` 月度持仓重合均 **≤ 25%**，日超额收益相关均 **≤ 0.50**。
- **`T2-G7`**：完整链路 G07 扰动 bit-exact 且 `check_signal_lookahead == "clean"`；
  最多入选前 2 条过关策略，0 条过关则不接入。

## 5. 预登记产物与执行纪律

- 本阶段（Stage 1）只落盘本预登记文档、实现 `scripts/quant_option_b_lib.py`、Quant `tabular_ml`
  向后兼容扩展（`elasticnet` 与 LightGBM `reg_alpha` 透传）与严格单测，**不运行全量样本外实验**。
- Stage 2 必须按本文件全量执行 `P1`–`P6`（双层，3M 主测 + 1M 敏感性）与 `M1`–`M5`
  （主测 + 12 窗滚动 Walk-Forward + Ridge 对照），完整披露正负结果与全部门槛逐条裁决；
  即使 0 条过关也如实交付负结果，绝不放水接入。
- 仅当至少 1 条方案严格通过 `T1-G1..G6` 或 `T2-G1..G7` 时，才进入 Stage 3 最小化接入评估，
  且上线/推送/重启服务一律交 owner 拍板。
