# 多因子选股策略预登记方案与免费数据覆盖审计（QAC-1212 / QAC-1215）

> **状态**：实验前定稿（2026-12-23）。本文档只记录数据覆盖审计、预登记因子/策略口径与写死的晋级门槛，**不包含任何样本外回测结果**。后续 Stage 2 必须严格按本文件执行，不得看结果后调整因子定义、窗口、股票池或放宽 G1–G8 门槛。

## 1. 本地免费数据覆盖审计（截至 2026-12-23 实测）

仅使用本地 Market 库（`fill="none"`）与免费公开数据源，不采购付费数据、不调用 Baostock/外部网络做实验。覆盖率为本地已有数据在对应股票池历史成分上的可用比例。

| 股票池 | 历史 / 最新成分 | bars | actions | classification | shares | financials | cn-st | 定位 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CSI 300 (`000300.SH`) | 549 / 300 | 100% | 100% | 100% | 100% | 100% | 98.7% | 对照/基准成分 |
| CSI 500 (`000905.SH`) | 1,142 / 500 | 99.9% | 99.9% | 100% | 99.9% | 99.9% | 98.1% | 对照/基准成分 |
| **CSI 800** (`000300.SH ∪ 000905.SH`) | **1,365 / 800** | **99.9%** | **99.9%** | **100%** | **99.9%** | **99.9%** | **97.9%** | **主研池** |
| **ALL.SH 流动性池** | **5,466 / 5,224** | **100%** | **100%** | **99.9%** | 26.1% | 27.4% | 25.6% | **探索对照池** |

补充说明：

- **CSI 800 主研池**：本地已有 `000906.SH`（中证 800）指数日线，区间 2010–2026-12-21，可用于指数基准与市场状态判断。
- **CSI 800 已知幸存者缺口**：73 / 1,500（4.9%）已退市历史成分在本地东财业绩报表中无财报行，新鲜财报覆盖率为 93.8%–94.4%。东财业绩报表为最新重述值 + 原公告日 `knownAt` 口径；该偏差在报告中必须如实披露，不得用未来重述数据冒充原始公告值。
- **ALL.SH 探索池**：历史 5,466 / 最新 5,224，其中 343 只为已退市（`until != None`）历史成分，价格幸存者偏差极低。但 `shares`/`financials`/`cn-st` 仅覆盖中证 800 范围（约 26%–27%），因此探索池**只运行纯量价微结构 + 行业强弱候选**（不依赖 `shares`/`financials`）。股票过滤口径：剔除北交所 `*.BJ`、上市不足 120 交易日、停牌/零成交、20 日中位成交额后 40% 尾部；ST 剔除优先使用 `cn-st`（有记录者），无记录者用低价（`< 2` 元）及 5% 涨跌停代理并明确披露其局限。
- **免费日内数据审计**：`modules/market/backend/sources/tencent.py` 仅提供最近 1 个交易日（`P1D`）的分笔/分钟数据，本地 `series/` 中历史 A 股日内 K 线为 0 条。因此历史样本外研究采用**日线量价微结构代理**，不假装拥有历史逐笔/分钟数据。

## 2. 预登记因子清单

所有因子严格因果：任意观测日 `t` 只使用 `close_time[t]` 及之前已知的数据；财报/ST 以原始 `knownAt` 逐日门控 `knownAt <= close_time[t]`，窗口内不使用任何未来公告、未来重述或全样本统计量。横截面标准化 `z(·)` 均在每个交易日内独立计算（`ddof=1`，零波动行记 0，缺失保持 NaN）。

### A 组：日线量价微结构代理（6 个）

| 因子 | 定义 | 窗口/最小样本 |
| --- | --- | --- |
| `F_OVN_INTRA` | `z(sum_20d(log(open / prev_close))) - z(sum_20d(log(close / open)))`，隔夜与日内收益拆解 | 20d，min 20 |
| `F_IVOL` | 60 日特质波动率：对同池等权日收益做因果滚动 OLS（含截距），取残差标准差之负 `-std(resid)` | 60d，min 40 |
| `F_VP_CORR` | `-0.5*z(corr_20d(close, log(vol+1))) - 0.5*z(std_20d(log(amount+1)))` | 20d，min 15 |
| `F_HIGH52` | `close / max_250d(high)`，52 周新高距离 | 250d，min 125 |
| `F_ABNORM_TURN` | `-log(mean_20d(amount) / mean_120d(amount))`，异常成交额变化（区别于静态低换手底座 S3） | 20d/120d，长窗 min 60 |
| `F_SKEW` | `-skew_60d(ret)`，60 日负收益偏度 | 60d，min 40 |

### B 组：行业/板块强弱（打破一律全行业中性化）

- **`F_IND_MOM`**：CSRC 行业 60d/120d 混合相对动量。个股混合动量为 `0.5 * ret_60d + 0.5 * ret_120d`；行业内等权收益采用**剔除自身**的留一均值（行业内有效成员数需 `> 1`，否则 NaN），再减去全池等权混合动量。
- **中性化对照**：
  - **`N1`**：严格行业 + 市值中性化（对行业哑变量与 `log(size)` 做截面回归取残差，Quant `formula.neutralize` 同口径）。
  - **`N2`**：仅市值中性化 + 行业强弱倾斜：`0.75 * z(size_neutralized_value) + 0.25 * z(F_IND_MOM)`（行业倾斜权重 0.25）。

### C 组：基本面边际变化 + 前置硬排雷（仅主研池 CSI 800）

- **`HARD_FILTER`（前置硬排雷）**：仅当存在时点有效记录（`knownAt <= close_time[t]` 且最新报告期距观测日 ≤ 270 天）并命中以下任一条件时剔除：
  1. `cn-st` 在当日为 ST/*ST（`panel.st` 为 `True`）；
  2. 连续亏损：`PARENT_NETPROFIT_TTM < 0` 且最新单期/YTD `PARENT_NETPROFIT < 0`；
  3. 经营现金流严重恶化：`PARENT_NETPROFIT_TTM > 0` 且（`MGJYXJJE_TTM < 0` 连续两期，或 `MGJYXJJE_TTM < -0.5 * abs(BASIC_EPS_TTM)`）。
  - **无记录不静默视作优质**：缺记录不触发剔除，但必须输出覆盖诊断（ST 已知格数、财报已知格数、两者皆缺格数、各条件剔除格数），并在报告中披露。
- **`F_NP_ACCEL`**：`YOYNI(t) - YOYNI(prev_qtr)`（最新报告期 ≤ 270 天；`prev_qtr` 为上一报告期）。
- **`F_ROE_DELTA`**：`WEIGHTAVG_ROE_TTM(t) - WEIGHTAVG_ROE_TTM(t - 4 qtr)`（同 `periodKind` 且报告期相隔约一年，容差 330–400 天）。
- **`F_REV_CFO`**：`0.5*z(YOYOR(t) - YOYOR(prev_qtr)) + 0.5*z((MGJYXJJE_TTM - BASIC_EPS_TTM) / max(abs(BPS), 1.0))`（用 `BPS` 做分母并设下限 1.0，修复路线 B 微利分母爆炸缺陷）。

## 3. 预登记候选策略（C1–C6）

| 编号 | 名称 | 池 | 信号/模型 | 关键口径 |
| --- | --- | --- | --- | --- |
| `C1` | `MF-CSI800-IndTilt-ICIR` | CSI 800 | Quant 原生 `multi_factor` | `rolling_icir`，`window=120`，`min_valid=40`，`clip_zero`，L1 归一；A+B（N2 行业倾斜/仅市值中性）+C（边际基本面 + 硬排雷） |
| `C2` | `MF-CSI800-IndNeut-ICIR` | CSI 800 | Quant 原生 `multi_factor` | 同 C1，但严格 `N1`（industry+size）中性化（消融对照） |
| `C3` | `ML-CSI800-LGBM-WF` | CSI 800 | Quant 原生 `tabular_ml` | 浅层强正则 LightGBM：`max_depth=3, num_leaves=7, min_child_samples=80, colsample_bytree=0.7, subsample=0.8, reg_lambda=5.0, learning_rate=0.03, n_estimators=100`；`trainBars=500, valBars=60, testBars=60`；严格 `settlement <= next_decision` purge；附自带 Ridge 对照 |
| `C4` | `ML-CSI800-RankLGBM-WF` | CSI 800 | Quant 原生 `tabular_ml` | 同 C3 切分与特征；预测目标改为截面标准化/排序超额收益（回归 vs 排序学习对照） |
| `C5` | `MF-CSI800-RiskCtrl` | CSI 800 | C1/C3 + 两档控仓 | `000906.SH < SMA_120` 且池内站上 `SMA_60` 占比 `< 35%` 时目标仓位降至 `0.40`；回升至 `000906.SH > SMA_60` 或宽度 `> 50%` 时恢复 `0.95` |
| `C6` | `MF-ALL-Liquid-PV` | ALL.SH 流动性池 | Quant 原生 `multi_factor` | 仅 A+B（不依赖 `shares`/`financials`），测试扩池收益增量；按第 1 节口径过滤 |

## 4. 统一评测口径与写死晋级门槛

### 4.1 样本区间与数据切分

- **纯样本外区间**：`2021-01-04 ~ 2026-12-21`（覆盖 6 个完整自然年）。
- **预热与首窗训练期**：`2018-01 ~ 2020-12` 仅用于滚动指标预热与首窗训练，不计入晋级门槛的纯样本外统计。
- 所有候选与 3 条现有底座对照（`#8 lowvol-daily-v1`、`S3 csi300-low-turnover-v1`、`S7 csi500-high-250-v1`）必须在**完全相同**的纯样本外区间与真实撮合引擎下重跑对照。

### 4.2 真实 A 股撮合语义

- 复用 Quant `ClockEngine` + `run_walk_forward`（`handoff="continuous_carry"`）：`nextOpen` 成交，初始资金 100 万 CNY；
- 主板/创业板 100 股整手，科创板 200 股起 + 1 股步长；T+1 约束；涨跌停拒单；停牌按原价持有；
- 双边佣金 3bp（最低 5 元）+ 滑点 5bp + 历史真实印花税（2023-08-28 前卖出 10bp / 后卖出 5bp）。
- **主测**：固定预登记缓冲带换仓 `top_n=20`，`buffer=30`（跌出 Top 50 卖出），`rebalance_every=10` 交易日，`invest=0.95`，零策略层自由度。
- **Walk-Forward 选参对照**：`run_walk_forward`（`window_type="rolling"`, `train_months=24, test_months=6`, `top_n ∈ {15, 20}`, `buffer ∈ {20, 30}`, `pick_by="sharpe"`, `handoff="continuous_carry"`）。

### 4.3 硬性晋级门槛（G1–G8，不得事后放宽）

| 门槛 | 判定标准 |
| --- | --- |
| `G1` | 纯样本外净年化超额同池等权 ≥ **+6.0%**，且超额对应指数 ≥ **+6.0%** |
| `G2` | 纯样本外 Sharpe（`rf=0%`）≥ **0.90**，且明显高于 3 条现有底座 |
| `G3` | 纯样本外最大回撤 ≥ **-30.0%**；带控仓 `C5` 要求 ≥ **-20.0%** |
| `G4` | 分年度跑赢同池等权与指数占比 ≥ **5/6 年（83.3% ≥ 70%）** |
| `G5` | 与 3 条现有底座月度持仓重合均 ≤ **25%**，且日超额收益相关均 ≤ **0.50** |
| `G6` | 严格通过 **G07 防前视校验**（行情 + 财报/ST 截止日后大幅扰动后，T 及之前因子值与排雷掩码 bit-exact 一致），且 Quant `check_signal_lookahead == "clean"` |
| `G7` | 年化单边换手 ≤ **12x**，无爆仓/退化空仓，完整披露涨跌停拒单统计 |
| `G8` | 最多接入前 2 条过关策略；若 0 条过关则不接入，如实交付负结果报告 |

### 4.4 数据通道与防前视要求

- Quant 原生 `financials` / `st` freeze extra 与 `SignalPanel` / `SignalCodeData` 只读属性（`data.financials`、`data.st`）必须按原始 `knownAt` 保留时点信息；`panel.truncate(cut)` 必须同步过滤 `knownAt <= close_time[cut-1]` 的财报与截断 ST；
- `scripts/quant_multifactor_lib.py` 提供全部 10 个因子、`HARD_FILTER`、N1/N2 处理与独立 G07 扰动校验函数；所有研究脚本只读本地 Market 库（`fill="none"`），不得触发下载或修改现有 3 条荐股底座及 3 个 Quant 归档信号对象。
