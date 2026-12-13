# 多策略荐股系统｜M3-A #8 独立日频选股榜交付报告

2026-12-13 · 依据 M3-A 任务要求与 `docs/strategy-recommendation-implementation-v1.md`（G06、G07、G08、G10）实施 · 状态：**M3-A 完成，停止等待独立验收**。

本轮严格在**隔离历史 replay** 边界内完成：**零修改** Quant、Market、Host、SDK 及任何已跟踪文件（`git diff HEAD --stat` 为空）；**零修改** #8 原策略源码、输入钉版 `ver-5165bcf4042e` 与历史运行 `run-33d4c144c9af46a9b674ed26229548e5`；**零重启**生产服务 `talyx.service`；**零网络 / 零行情补采**（所有 Market 调用强制 `fill="none"`，`baostock-quota.json` 前后 sha256 一致）；未安装调度器、未接券商、未提交或推送。

---

## 1. 结论摘要

1. **首批用户可读真实日榜已交付**：基于 #8 中证 500 低波动策略冻结因子定义建立独立、有版本、可追溯的日频配方 **`lowvol-daily-v1`**（`v1.0.0`，`recipeDigest = 66003cd80d8ebbe902567a756334723cdab31de0e1df55796053a3feb8194b5f`），在**真实多进程隔离平台**（Host + Market + Quant + Recommendation 驱动进程，全部走 `MarketClient(ctx)` 公开只读接口 + `fill="none"`）上完成 **12 个真实历史交易日**（涵盖指数成分半年度调整日、月末与跨月日、7 个连续普通交易日及 1 个真实 499/500 数据缺口日）的隔离历史回放，产出完整 JSON、Markdown 观察榜与可查 SQLite 仓库，并配套只读 CLI `scripts/daily_watch.py`。
2. **与 Quant 原生因子计算逐股核对通过**：
   - `2026-12-07`（原生因子 run `run-b8b4b31b3d2f4fb0990566f3dfa90cd4` 的锚定末日）：全部 **499/499** 有效成分股的原始 `Std($close/Ref($close,1)-1, 250)` 与原生 `cross/input-1.npy`（float32）**100% 精确位匹配**（`exactFloat32Matches = 499/499`，`maxAbsDiff = 3.24e-9`，`median = 5.38e-10`）。
   - `2026-12-01`（预处理核对）：将 `2026-11-30` 日频原始波动率送入本模块 `mad3 → zscore(ddof=1) → neutralize(industry+size)` 并使用 `2026-12-01` 时点行业/股本，与真实 `ver-5165bcf4042e` 499 只股票 float64 发布分值比对：**499/499 全榜排序 100% 一致、Top20 100% 一致**（中位绝对误差 `9.07e-8`，最大误差 `2.38e-5` 源自单只标的 `600483.SH` 12-01 后除息引起的 4 位小数复权舍入差）。
   - **严格证明日榜 ≠ 月榜**：`2026-12-01` 日榜 Top 20 与 #8 原月频决策 Top 20 重叠 19/20（`601717.SH` 仅在日榜、`688188.SH` 仅在月榜）；`2026-11-30` 重叠 17/20；`2026-06-15` 成分调整日重叠 13/20。绝非复制月度信号伪装日频推荐。
3. **十项验收与回归全部通过**：
   - 原有 **397 项**回归测试语义未变，**397/397 全部通过**；
   - 新增 **12 项** M3-A 单元测试与真实多进程平台集成测试全部通过，合并 **409/409 passed**；
   - 隔离真实 CSI 500 历史回放（含 G07 未来数据扰动 0.0 零差异、G08 真实 `2026-12-11` 499/500 阻断、G10 故障不误报退出与跨缺口恢复、幂等复算与既有月度决策快照零干扰）全部通过；
   - `ruff check`、`scripts/contracts/generate.py --check`、`scripts/checks/check_i18n.py --owner recommendation --strict`、`tests/governance`、试点 `--audit` 全部通过。
4. **诚实声明（未完成与既有边界）**：
   - 本阶段仅做**隔离历史 replay**（`mode="replay"`, `validity="historical"`, `publication="research_only"`），未接入生产现场、未做前向 `forward` 自动调度、未开发完整 UI；
   - **M0 缺口 A2（停牌一等公开证据 / P3 提案未获批）仍在**：Baostock 落库时丢弃 `tradestatus=0` 行，Market 公开契约无停牌查询接口。本模块保持 `SUSPENSION_EVIDENCE_SOURCES = frozenset()`，**绝不从缺行猜停牌**——遇到真实停牌导致当日缺行时将诚实阻断（`unknown_missing` / `coverage_unexplained`），详见 §6。

---

## 2. #8 原始因子核实与日频配方说明（`lowvol-daily-v1`）

### 2.1 #8 冻结来源核实

核实对象：策略 #8 对象 `eee4c390-00c0-40c4-b8d1-bdebdadcb27f`（`run-33d4c144c9af46a9b674ed26229548e5`，冻结 `strategy.py`）、原因子对象 `ab6c9480-ef31-4ce9-b919-feb9fb007960`（`run-b8b4b31b3d2f4fb0990566f3dfa90cd4`）、钉版 `ver-5165bcf4042e`（`中证500低波动(月)` v1），以及 Quant 原生实现 `modules/quant/native/formula.py`、`factor_work.py`、`library_publish.py` 和研究环境中的 `qlib.data.ops.{Ref, Std, Rolling}`。

| 核实维度 | #8 原始冻结规格（月频） | `lowvol-daily-v1`（日频配方） | 分类 |
|---|---|---|---|
| **因子公式** | `TResample(Std($close/Ref($close,1)-1, 250), "1m")` | `Std($close/Ref($close,1)-1, 250)`（移除外层 `TResample(..., "1m")`） | 核心表达式**直接复用**；移除月采样属**日频派生** |
| **收益率与滚动标准差** | 交易所日历网格对齐，`Ref(1)=shift(1)` 不跳过停牌压密日期；Qlib `Std(250)=rolling(250, min_periods=1).std(ddof=1)` | 完全一致 | **直接复用** |
| **回看与热身窗口** | 250 日收益率窗口 + `formula.warmed` 热身掩码 `_back=250`（首根有效 `$close` 起满 251 交易日才出值） | 完全一致（Market 只读加载 251 + 25 缓冲交易日并核对 `listedFrom`） | **直接复用** |
| **复权方式** | `$close` 为 `split_dividend`（总回报复权）；市值规模用 `rawClose × outstanding shares` | 同为 `split_dividend` 总回报复权 + `rawClose × outstanding shares`；但复权通过 `read_series(raw)` + `read_research(factors, asOf=cutoff_D, end=D)` **严格锚定于观测日 D** | 复权口径**复用**；时点锚定 D 属**G07 防前视派生** |
| **成分股选择** | 中证 500（`000905.SH`）时点成分股（`knownAt <= cutoff`） | `market.read_research(data="members", index={symbol:"000905.SH", at:D}, asOf=cutoff_D, fill="none")` | **直接复用**（并修正 Quant `index_universe` 8 小时 UTC/CST 偏移，见 §4.3） |
| **预处理与过滤** | `leaveOut={halted:true, newListings:true(60d), illiquid:false}` → `extremes=mad3(1.4826×MAD×3)` → `scale=zscore(ddof=1)` → `neutralize=industry+size`（CSRC 行业哑变量 + `ln(rawClose×shares)` Frisch-Waugh OLS 残差） | 完全一致；但前置严格 G08 覆盖门禁，未知缺行一律阻断不静默标 `halted?` | 清洗与中性化**直接复用**；未知缺口阻断属**G08 门禁增强** |
| **排名方向** | `strategy.py:156-157`: `scores = -item.value`, `sorted(key=(-scores[name], name))` → **按发布分值升序**，取前 20 | 完全一致：预处理低波分值由低到高排全榜，取前 20 观察名单 | **直接复用** |
| **同分排序** | 原生 ID 升序（如 `000009_SZ-CN-...`）；单一成分行业中性化残差恒为精确 `0.0`，96 期实存 1,299 对自然同分（日截面实测 16 对） | `(score ASC, symbol ASC, instrumentId ASC)`（A 股 6 位代码+市场后缀升序与原生 ID 前缀顺序严格一致） | **直接复用（等价确定性规则）** |
| **信号可用时间** | `EDGE["factor"]="close"` → 交易日 D 收盘（`15:00:00+08:00`） | `dataCutoffAt = D 15:00:00+08:00`（`replay` 标 `historical`；未来 `forward` 另需入库与服务端发布时钟校验） | **直接复用** |
| **原策略专有（日榜明确剥离）** | 月度锁 `rebalanced_month`、等权 4.75% 目标权重、5% 现金、`nextOpen`/整手/涨跌停撮合、回测年化 6.82%/Sharpe 0.24、因子 IC 评估参数 `holding=20/delay=1/grouping=5` | **全部剥离**：`weight=null`、`targetCashWeight=null`、`positionsFabricated=false`、`monthlyReturnsAttributed=false` | **严格隔离** |

### 2.2 配方版本与多策略配置化设计

- 配方注册于 `modules/recommendation/backend/recipes.py`（`DailyWatchRecipe` 不可变配置 + `recipeDigest = sha256(canonical_json(spec))`），可由 CLI `.venv/bin/python -B scripts/daily_watch.py recipes --recipe-id lowvol-daily-v1` 查看完整 JSON 规格。
- 未来接入同模板策略（如 #4 反转 `return_reversal`, `window=20`, `rank_direction="desc"`, `top_n=10`）只需新增配置条目，**复用同一套只读数据采集、G08 就绪门禁、预处理、排名、日间差异与 SQLite 存储链路**。

---

## 3. 真实历史日榜总览、样例与日期间差异

全部 12 个真实交易日通过 `output/recommendation-m3a/run_m3a_replay.py` 在隔离多进程平台上实跑生成，完整 JSON/Markdown 存档于 `output/recommendation-m3a/`，并写入独立可查 SQLite `output/recommendation-m3a/recommendation-m3a-replay.sqlite3`。

### 3.1 12 个真实交易日回放总览表

| 交易日 | 场景类型 | 状态 | 股票池 / 有效 / 排除 | 排除标的（全部可解释或阻断明细） | 同分对 | 较上一有效日变动（进 / 出 / 留） | Rank 1 标的（分值） |
|---|---|---|---:|---|---:|---|---|
| `2026-06-12` | 成分调整前日（首次观察） | `selected` | 500 / 498 / 2 | `001221.SZ`, `603049.SH`（上市 `<251d`） | 16 | **首次观察**（不记全新增） | `002032.SZ` 苏泊尔 (`-1.8956`) |
| `2026-06-15` | **中证500半年度成分调整日**（50 调入 / 50 调出） | `selected` | 500 / 494 / 6 | `001221.SZ`, `001386.SZ`, `601112.SH`, `603049.SH`, `603092.SH`, `603175.SH`（均 `<251d`） | 16 | **+6 / -6 / 14**（4 只新调入进 Top20；`000958.SZ` 因调出成分 `left_universe`） | `002032.SZ` 苏泊尔 (`-1.9154`) |
| `2026-11-30` | **月末交易日** | `selected` | 500 / 499 / 1 | `601112.SH` 振石股份（上市 `2026-01-29`，201日 `<251d`） | 16 | +8 / -8 / 12（跨间隔对比 `2026-06-15`） | `688235.SH` 百济神州 (`-1.8437`) |
| `2026-12-01` | **跨月首个交易日**（兼 #8 第 96 次月度调仓日） | `selected` | 500 / 499 / 1 | `601112.SH`（202日 `<251d`） | 16 | **+2 / -2 / 18**（基准 `2026-11-30`） | `688235.SH` 百济神州 (`-1.8104`) |
| `2026-12-02` | 普通交易日 #1 | `selected` | 500 / 499 / 1 | `601112.SH`（203日 `<251d`） | 16 | +1 / -1 / 19（基准 `2026-12-01`） | `688235.SH` 百济神州 (`-1.8852`) |
| `2026-12-03` | 普通交易日 #2 | `selected` | 500 / 499 / 1 | `601112.SH`（204日 `<251d`） | 16 | +1 / -1 / 19（基准 `2026-12-02`） | `688235.SH` 百济神州 (`-1.8931`) |
| `2026-12-04` | 普通交易日 #3 | `selected` | 500 / 499 / 1 | `601112.SH`（205日 `<251d`） | 16 | +1 / -1 / 19（基准 `2026-12-03`） | `002032.SZ` 苏泊尔 (`-1.8378`) |
| `2026-12-07` | 普通交易日 #4（原生因子末日） | `selected` | 500 / 499 / 1 | `601112.SH`（206日 `<251d`） | 16 | +1 / -1 / 19（基准 `2026-12-04`） | `002032.SZ` 苏泊尔 (`-1.8361`) |
| `2026-12-08` | 超出 `ver-5165bcf4042e` 新交易日 | `selected` | 500 / 499 / 1 | `601112.SH`（207日 `<251d`） | 16 | +0 / -0 / 20（基准 `2026-12-07`） | `002032.SZ` 苏泊尔 (`-1.8368`) |
| `2026-12-09` | 超出 `ver-5165bcf4042e` 新交易日 | `selected` | 500 / 499 / 1 | `601112.SH`（208日 `<251d`） | 16 | +1 / -1 / 19（基准 `2026-12-08`） | `002032.SZ` 苏泊尔 (`-1.8179`) |
| `2026-12-10` | 最新 500/500 完整日线日 | `selected` | 500 / 499 / 1 | `601112.SH`（209日 `<251d`） | 16 | +0 / -0 / 20（基准 `2026-12-09`） | `002032.SZ` 苏泊尔 (`-1.8109`) |
| `2026-12-11` | **真实 499/500 未知缺口日** | **`blocked`** | 500 / 498 / 2 | **`301611.SZ` 珂玛科技 `unknown_missing` (`bar_gap_not_fetched`)**；`601112.SH` `<251d` | — | **阻断未发快照、零误报退出**（只读引用 `2026-12-10`） | — |

### 3.2 真实样例 1：`2026-12-01` 跨月日完整 Top 20（含与上日 `2026-11-30` 差异）

元信息：`mode=replay` / `validity=historical` / `publication=research_only` · 数据截止 `2026-12-01T15:00:00+08:00` · 配方 `lowvol-daily-v1` v`1.0.0` (`66003cd80d8e`) · 股票池 500 / 有效排名 499 / 排除 1（`601112.SH` 振石股份，上市日 `2026-01-29`，可用 202 日不足 251 日窗口）· 数据质量 `passed` / 证据状态 `verified` · 快照 `9d1ae5e6d24a` / 清单 `88ab9a7fe5e4`。

| 排名 | 股票代码 | 股票名称 | CSRC 行业 | 因子分值 | 原始250日波动率 | 上日排名 | 排名变化 | 留榜状态 |
|---:|---|---|---|---:|---:|---:|---:|---|
| 1 | `688235.SH` | 百济神州 | 医药制造业 | -1.810429 | 0.029514 | 1 | 0 | 继续留榜 |
| 2 | `002032.SZ` | 苏泊尔 | 电气机械和器材制造业 | -1.799975 | 0.014008 | 2 | 0 | 继续留榜 |
| 3 | `688538.SH` | 和辉光电 | 计算机、通信和其他电子设备制造业 | -1.780302 | 0.017467 | 3 | 0 | 继续留榜 |
| 4 | `600060.SH` | 海信视像 | 计算机、通信和其他电子设备制造业 | -1.713282 | 0.020717 | 4 | 0 | 继续留榜 |
| 5 | `600582.SH` | 天地科技 | 专用设备制造业 | -1.597164 | 0.013941 | 5 | 0 | 继续留榜 |
| 6 | `688425.SH` | 铁建重工 | 专用设备制造业 | -1.553633 | 0.014055 | 7 | +1 | 继续留榜 |
| 7 | `688475.SH` | 萤石网络 | 计算机、通信和其他电子设备制造业 | -1.538654 | 0.019249 | 6 | -1 | 继续留榜 |
| 8 | `000800.SZ` | 一汽解放 | 汽车制造业 | -1.487690 | 0.013488 | 8 | 0 | 继续留榜 |
| 9 | `600153.SH` | 建发股份 | 商务服务业 | -1.394584 | 0.017110 | 9 | 0 | 继续留榜 |
| 10 | `002223.SZ` | 鱼跃医疗 | 专用设备制造业 | -1.338409 | 0.019170 | 11 | +1 | 继续留榜 |
| 11 | `600511.SH` | 国药股份 | 批发业 | -1.330942 | 0.009948 | 10 | -1 | 继续留榜 |
| 12 | `600332.SH` | 白云山 | 医药制造业 | -1.296225 | 0.011280 | 13 | +1 | 继续留榜 |
| 13 | `601216.SH` | 君正集团 | 化学原料和化学制品制造业 | -1.285091 | 0.020997 | 12 | -1 | 继续留榜 |
| 14 | `603659.SH` | 璞泰来 | 计算机、通信和其他电子设备制造业 | -1.263314 | 0.026986 | 18 | +4 | 继续留榜 |
| 15 | `603298.SH` | 杭叉集团 | 通用设备制造业 | -1.263081 | 0.023035 | 19 | +4 | 继续留榜 |
| 16 | `002152.SZ` | 广电运通 | 计算机、通信和其他电子设备制造业 | -1.259839 | 0.021457 | 15 | -1 | 继续留榜 |
| 17 | `002414.SZ` | 高德红外 | 计算机、通信和其他电子设备制造业 | -1.251478 | 0.028509 | 14 | -3 | 继续留榜 |
| 18 | `600642.SH` | 申能股份 | 电力、热力生产和供应业 | -1.239308 | 0.015345 | 20 | +2 | 继续留榜 |
| 19 | `600704.SH` | 物产中大 | 批发业 | -1.225823 | 0.012834 | 21 | +2 | **新进入** |
| 20 | `601717.SH` | 中创智领 | 专用设备制造业 | -1.224726 | 0.020546 | 23 | +3 | **新进入** |

- **较 `2026-11-30` 变动**：新进入 2 只（`600704.SH` #21→#19、`601717.SH` #23→#20，均从全榜精确追溯上日排名）；退出 2 只（`600801.SH` 华新建材 #16→#21、`688188.SH` 柏楚电子 #17→#23，原因均为 `dropped_below_top_n`）；继续留榜 18 只。
- **与 #8 原月频 `2026-12-01` 决策榜对照**（`run-33d4c144...-1796108400000000000`）：
  - 重叠 19/20，不相等（`identical=false`）；
  - 仅在日榜：`601717.SH` 中创智领（#20，因纳入 `2026-12-01` 当日收盘收益更新波动率）；
  - 仅在月度决策：`688188.SH` 柏楚电子（#20，月频仍冻结使用 `2026-11-30` 上月值，且月频第 14–16 位次为 `002152/603298/603659`，日榜已变动为 `603659/603298/002152`）。

### 3.3 真实样例 2：`2026-06-15` 中证 500 成分调整日差异摘要（完整表见 `output/recommendation-m3a/watch-2026-06-15.md`）

- 成分变化：`2026-06-12` → `2026-06-15` 半年度调样（50 只调入、50 只调出，总池保持 500）。
- Top 20 日间变动：**新进入 6 只 / 退出 6 只 / 继续留榜 14 只**：
  - 新进入中 4 只为当日新调入中证 500 成分（`000800.SZ` 一汽解放 → #3、`000786.SZ` 北新建材 → #4、`002252.SZ` 上海莱士 → #7、`601808.SH` 中海油服 → #19，上日排名诚实标为 `未知/新入池`）；另 2 只由全榜排名上升进入（`600998.SH` 九州通 #37→#15/+22、`600663.SH` 陆家嘴 #26→#18/+8）。
  - 退出中 `000958.SZ` 电投产融（原 #6）因调出中证 500 准确归因为 `left_universe`（不误报排名下跌）；其余 5 只（`002007.SZ` #14→#27、`002152.SZ` #16→#22、`688475.SH` #17→#26、`600038.SH` #18→#32、`600535.SH` #20→#34）准确归因为 `dropped_below_top_n`。
  - 6 只排除标的均为可解释的上市历史不足 251 个交易日（`001221.SZ` 211日、`001386.SZ` 157日、`601112.SH` 88日、`603049.SH` 250日、`603092.SH` 145日、`603175.SH` 155日）。

### 3.4 真实样例 3：`2026-12-11` 499/500 未知数据缺口阻断（完整表见 `output/recommendation-m3a/watch-2026-12-11-blocked.md`）

- 触发事实：本地中证 500 当日 499/500 有日线，**`301611.SZ` 珂玛科技**最新日线停留在 `2026-12-10` 且 Market 报告 `not_fetched` 缺口；同时 `601112.SH` 振石股份被准确区分为可解释排除（`insufficient_window_under_251d`，可用 210 日）。
- 门禁行为：`status="blocked"`, `jobState="blocked"`, `blockingCodes=["signal_stale", "coverage_unexplained"]`, `snapshotId=null`, `published=false`, `falseExitsReported=false`，仅在 `attempts` 表记录阻断尝试，并在报告中以只读方式引用上一有效日榜 `2026-12-10`（快照 `3ff3b3a59a37`），绝不误报 20 只整榜退出。

---

## 4. 原生因子数值核对与 10 项验收对照

### 4.1 与 Quant 原生 #8 因子 run (`run-b8b4b31b3d2f4fb0990566f3dfa90cd4`) 的逐股核对

| 核对日期 | 比对标的数 | 原始 `Std(250)` 最大绝对差 vs 原生 float32 | 中位绝对差 | 精确 float32 匹配数 | 排除清单一致 | 日榜 vs 原月榜 Top20 重叠 |
|---|---:|---:|---:|---:|---|---:|
| `2026-06-12` | 498 | `5.95e-7` | `1.54e-8` | 193 / 498（因避开了 2026 夏秋未来分红） | 一致 (2) | 18 / 20（不等） |
| `2026-06-15` | 494 | `6.52e-7` | `1.44e-8` | 189 / 494 | 见 §4.3 说明 | 13 / 20（不等） |
| `2026-11-30` | 499 | `3.45e-7` | `5.01e-10` | 489 / 499 | 一致 (1) | 17 / 20（不等） |
| `2026-12-01` | 499 | `3.50e-7` | `5.13e-10` | 493 / 499 | 一致 (1) | 19 / 20（不等） |
| `2026-12-02` | 499 | `3.37e-7` | `5.79e-10` | 493 / 499 | 一致 (1) | 19 / 20（不等） |
| `2026-12-03` | 499 | `3.23e-7` | `5.68e-10` | 495 / 499 | 一致 (1) | 19 / 20（不等） |
| `2026-12-04` | 499 | `3.19e-7` | `5.14e-10` | 496 / 499 | 一致 (1) | 19 / 20（不等） |
| **`2026-12-07`** | **499** | **`3.24e-9`** | **`5.38e-10`** | **499 / 499 (100%)** | **一致 (1)** | 20 / 20（排名次序不同） |

### 4.2 10 项验收要求逐条实证

| # | 验收要求 | 规格 | 实测证据 | 结论 |
|---:|---|---|---|---|
| 1 | 至少三个普通交易日 | G06 | 真实 CSI 500 连续验证 `2026-12-02/03/04/07/08/09/10`（7 日）+ 合成单测 | **通过** |
| 2 | 月末及跨月交易日 | G06 | 真实 CSI 500 `2026-11-30`（月末）→ `2026-12-01`（跨月首日），+2/-2/18 留榜，且与原月度决策独立 | **通过** |
| 3 | 指数成分调整日 | G06 | 真实 CSI 500 `2026-06-12` → `2026-06-15`（50 调入 / 50 调出），4 只新调入进 Top20、`000958.SZ` 准确标 `left_universe` | **通过** |
| 4 | 扰动未来数据不影响历史日榜 | G07 | 真实 CSI 500 隔离副本剧烈扰动 `2026-12-02..11` 行情（30 股 888.88）、注入 10 股 4:1 假拆股分红与假股本暴增：`2026-12-01` 与 `2026-11-30` 全榜 499 只 **`maxScoreAbsDiff == 0.0`**、逐行 bit-exact 全等；单测与平台测同步覆盖 | **通过** |
| 5 | 499/500 未知数据缺口必须阻断 | G08 | ① 真实 `2026-12-11`（`301611.SZ` `not_fetched`）阻断；② 真实隔离副本删去 `2026-12-03` 1 只成分股日线（499/500 无缺口标记且无停牌证据）阻断；③ 合成 500 股 499/500 单测与 24/25 平台测阻断 | **通过** |
| 6 | 停牌、新股、过期数据等可解释排除 | G08 | 真实 `601112.SH`/`001221.SZ`/`603049.SH` 等 `<251d` 窗口不足可解释排除；单测覆盖 `<60d` 新股排除、受信任停牌证据排除（默认空集合拒绝未授信/裸停牌猜测）、过期行情阻断、Market 部分失败任务阻断与无关失败放行 | **通过** |
| 7 | 明确区分首次观察、正常空榜、数据失败 | G10 | 真实 `2026-06-12` 标 `first_observation`（不记全新增）；单测覆盖全池可解释排除产出 `outcome="empty"`（正常空榜）与 `status="blocked"`（数据失败无快照） | **通过** |
| 8 | 数据失败不得导致整榜误报退出 | G10 | 真实隔离副本 `2026-12-02`（成功）→ `2026-12-03`（删去 `688235.SH` 触发阻断，`snapshotId=null`, `falseExitsReported=false`, 只读引用 `12-02`）→ `2026-12-04`（自动以 `2026-12-02` 为基准，`historyGap=true`, `gapTradingDays=["2026-12-03"]`）；单测与平台测同步验证 | **通过** |
| 9 | 相同输入重复计算结果一致 | G06/G11 | 真实 `2026-12-01` 与 `2026-12-04` 重复执行均 `reused=true`、返回原 `snapshotId`、全榜 499 行与 `resultDigest` 完全一致；单测另验证历史复权修订正确追加修订 `#2`（保留 `#1` 不覆盖） | **通过** |
| 10 | 不影响原月度决策和既有历史快照 | G06 | 同一隔离 `Store` 中预置 `2026-12-01` `decision` 快照后执行全部日榜，原 `decision` 快照字节一致、`outbox=0`；生产 `pilot8 --audit`、`work.json` sha256、`baostock-quota.json` sha256 全程零变更 | **通过** |

### 4.3 真实数据核对发现（如实记录）

- **2026-06-15 成分切换日 8 小时边界观察**：Market 原始成分文档为 `from = 2026-06-15T00:00:00+08:00`（`001386.SZ` 等 50 只调入）、`until = 2026-06-15T00:00:00+08:00`（`000958.SZ` 等 50 只调出），故 Market 公开 `read_research(members, at="2026-06-15")` 准确在 `2026-06-15` 切换为新成分（6 只新上市成分因不足 251 日被可解释排除）。而 Quant 原因子 run `run-b8b4b31b` 中 `index_universe.py:130` 将日期字符串按 UTC 午夜（`08:00+08:00`）解析，导致其在 `2026-06-15` 仍沿用旧成分、延后 1 日至 `2026-06-16` 才切换（`2026-06-16` 上同样将 `001386.SZ`/`601112.SH` 等标为 code 5）。本模块严格遵循 Market 公开时点接口，在 `2026-06-15` 当日即准确反映调样，且不改动 Quant 代码。

---

## 5. 数据覆盖现状与既有缺口说明

### 5.1 本地 CSI 500 行情覆盖实测（只读）

| 数据类 | 本地覆盖范围与状态 | 公开只读接口（`fill="none"`） |
|---|---|---|
| 交易所日历 (`XSHG`) | `verified`，覆盖至 `2027-12-31` | `market.calendar.sessions` |
| 指数历史成分 (`000905.SH`) | `2016-11-28` 起，`revision=190`；`2026-06-12/15`、`2026-11-30..12-11` 均为 **500/500 已映射**（`2026-10-30` 有 1 只 `601198.SH` 未映射） | `market.read_research(data="members", fill="none")` |
| 原始日线 (`ohlcv 1d raw`) | `2026-06-12/15` 与 `2026-11-27..2026-12-10` 全部 **500/500 完整**；`2026-12-11` 为 **499/500**（`301611.SZ` 缺当日行且含 `not_fetched` 缺口） | `market.read_series(fill="none")` |
| 复权因子 (`factors`) | 全部 552 活跃成分已缓存，支持 `asOf=cutoff_D` 严格时点过滤 | `market.read_research(data="factors", fill="none")` |
| CSRC 行业分类 | 39 期季度全市场快照已缓存至 `2026-09-30`（5,556 只 A 股），CSI 500 **500/500 完整** | `market.read_research(data="classification", fill="none")` |
| 总股本 (`shares`) | CSI 500 **500/500 完整**，带 `knownAt` 披露时点 | `market.read_research(data="shares", fill="none")` |
| **停牌一等证据** | **缺失（M0 缺口 A2 / P3 未获批）** | **无公开查询** |

### 5.2 停牌缺口（M0 缺口 A2）与最小兼容方案

- **现状**：Baostock 拉取日线时将 `tradestatus="0"`（停牌日）过滤丢弃（`modules/market/backend/sources/baostock.py:446`），Market 公开契约尚无停牌状态查询接口。
- **当前处理（严格守门）**：`SUSPENSION_EVIDENCE_SOURCES` 保持空集合，绝不以“缺日线且 `gaps=[]`”或 ST 文本猜测停牌。遇到无日线标的时按 `unknown_missing` 阻断；在 `2026-06-12/15` 及 `2026-11-27..12-10`（500/500 全有成交）可完整产出日榜，而在存在真实停牌股的交易日上需待 P3 落地后方可自动将停牌股归类为 `confirmed_suspended` 排除。
- **最小兼容提案（沿用 M0 P3，待裁决后再独立实施，本轮未修改 Market）**：在 Market 采集 `query_history_k_data_plus` 时将 `tradestatus=="0"` 的日期区间持久化为只读 `suspensions` 研究文档，并通过 `market.read_research(data="suspensions", fill="none")` 返回 `(instrumentId, start, end, knownAt, sourceId, receipt)`；获批后将 `"market.suspensions"` 加入 `SUSPENSION_EVIDENCE_SOURCES` 即可无缝生效，不破坏任何现有契约。

---

## 6. 实际改动文件、公共面变化与 CLI 使用方式

### 6.1 改动文件清单

- **已跟踪文件改动**：**零**（`git diff HEAD --stat` 为空；Quant / Market / Host / SDK 零字节改动，公开契约零变化）。
- **新增 / 更新的推荐模块代码（均位于既有未跟踪模块 `modules/recommendation/` 内）**：
  - `modules/recommendation/backend/recipes.py`（新增）：版本化日频配方注册表与 `#8` `lowvol-daily-v1` 完整规格
  - `modules/recommendation/backend/watch_engine.py`（新增）：纯函数 G08 就绪门禁、G07 时点复权、因子计算/预处理、确定性排名、G10 日间差异与载荷构建
  - `modules/recommendation/backend/providers/market_watch.py`（新增）：只读 `MarketWatchSource`（仅调用生成客户端 `MarketClient(ctx)` 且强制 `fill="none"`）
  - `modules/recommendation/backend/watch.py`（新增）：日频观察榜服务编排、阻塞/发布落库与用户可读 Markdown 渲染器
  - `modules/recommendation/backend/store.py`（增量追加 2 个只读辅助查询：`latest_watch_snapshot_before`、`list_slot_attempts`，零 schema 变更，零改动既有方法）
- **用户可读 CLI（未跟踪）**：
  - `scripts/daily_watch.py`（薄查看/渲染 CLI：`recipes` / `list` / `show` / `render`，无独立业务逻辑）
- **新增自动化测试（未跟踪）**：
  - `tests/unit/test_recommendation_m3a.py`（11 项单元测试：配方、G06、G07、G08、G10、幂等与非干扰）
  - `tests/platform/test_recommendation_m3a_platform.py`（1 项真实多进程平台端到端测试：Host + Market + Quant + Recommendation `MarketClient` 链路 + 未来数据扰动零差异）
- **隔离回放脚本与真实样例产物（git 忽略目录 `output/recommendation-m3a/`）**：
  - `output/recommendation-m3a/run_m3a_replay.py`
  - `output/recommendation-m3a/m3a-acceptance-summary.json`
  - `output/recommendation-m3a/recommendation-m3a-replay.sqlite3`
  - `output/recommendation-m3a/watch-{2026-06-12,2026-06-15,2026-11-30,2026-12-01..10}.{json,md}` 与 `watch-2026-12-11-blocked.{json,md}`
- **阶段报告（未跟踪）**：
  - `docs/strategy-recommendation-m3a-report.md`（本报告）

### 6.2 CLI 查看命令示例

```sh
# 查看已注册日频配方规格与复用/派生差异
.venv/bin/python -B scripts/daily_watch.py recipes --recipe-id lowvol-daily-v1

# 列出隔离回放库中的全部日榜快照
.venv/bin/python -B scripts/daily_watch.py list \
  --db output/recommendation-m3a/recommendation-m3a-replay.sqlite3 \
  --workspace 9a4c0ce486054eea9a0a5224a4f565e5

# 查看指定交易日完整 Markdown 观察榜（或 --format json）
.venv/bin/python -B scripts/daily_watch.py show \
  --db output/recommendation-m3a/recommendation-m3a-replay.sqlite3 \
  --workspace 9a4c0ce486054eea9a0a5224a4f565e5 --date 2026-12-01
```

---

## 7. 实际执行命令与测试结果

| 检查项 | 实际执行命令 | 结果 |
|---|---|---|
| 原 397 项回归测试（原集合逐一复跑） | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_{domain,evidence,m11,m12,m1_final,m2a1,m2b,m2b1,m2b2,m2b3,m2b4,m2b5,probe_safety,store}.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **397 passed** (16.65s, exit 0) |
| 新增 M3-A 单测 + 真实平台集成测 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_m3a.py tests/platform/test_recommendation_m3a_platform.py -o addopts='' -q` | **12 passed** (6.54s, exit 0) |
| 合并全量推荐/治理/平台回归 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_*.py -o addopts='' -q` | **409 passed** (22.59s, exit 0) |
| 真实 CSI 500 12 日隔离多进程回放 + G07/G08/G10 + 原生核对 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B output/recommendation-m3a/run_m3a_replay.py` | **exit 0** (118.42s；11 日发布 + 1 日真实 499/500 阻断；`2026-12-07` 499/499 精确 float32 匹配；G07 未来扰动 `0.0` 差异；生产零改动) |
| 2026-12-01 499 股 float64 预处理核对 | 独立只读比对 `watch-2026-11-30/12-01` vs 真实 `ver-5165bcf4042e` | **499/499 全榜排序 100% 一致**，Top20 100% 一致（中位差 `9.07e-8`） |
| 代码规范检查 | `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ scripts/daily_watch.py tests/unit/test_recommendation_m3a.py tests/platform/test_recommendation_m3a_platform.py` | **All checks passed!** (exit 0) |
| 公开契约未变更检查 | `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0** |
| i18n 严格检查 | `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused` (exit 0) |
| 回测基线保护检查 | `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00` (exit 0) |
| 生产保护检查 | `git diff HEAD --stat` & `systemctl is-active talyx.service` & `baostock-quota.json` sha256 | 已跟踪文件零改动、`talyx.service` 保持 `active` 未重启、Baostock 配额零消耗 |

---

## 8. 交接状态与停止点

当前 `git status --short`（无任何已跟踪文件修改，均为 M0–M3-A 未跟踪文件）：

```text
?? STRATEGY-RECOMMENDATION-PLAN.md
?? docs/handover-recommendation-reviewer.md
?? docs/handover-strategy-recommendation.md
?? docs/strategy-recommendation-implementation-v1.md
?? docs/strategy-recommendation-m0-audit.md
?? docs/strategy-recommendation-m1-final-report.md
?? docs/strategy-recommendation-m1-report.md
?? docs/strategy-recommendation-m11-report.md
?? docs/strategy-recommendation-m12-report.md
?? docs/strategy-recommendation-m2a-report.md
?? docs/strategy-recommendation-m2a1-report.md
?? docs/strategy-recommendation-m2a2-report.md
?? docs/strategy-recommendation-m2a3-report.md
?? docs/strategy-recommendation-m2b-report.md
?? docs/strategy-recommendation-m2b1-report.md
?? docs/strategy-recommendation-m2b2-report.md
?? docs/strategy-recommendation-m2b3-report.md
?? docs/strategy-recommendation-m2b4-report.md
?? docs/strategy-recommendation-m2b5-report.md
?? docs/strategy-recommendation-m2c-report.md
?? docs/strategy-recommendation-m3a-report.md
?? modules/recommendation/
?? scripts/csi500_momentum_study.py
?? scripts/daily_watch.py
?? scripts/strategy_recommendation.py
?? tests/platform/test_recommendation_m2a.py
?? tests/platform/test_recommendation_m3a_platform.py
?? tests/unit/recommendation_evidence_fixture.py
?? tests/unit/recommendation_fakes.py
?? tests/unit/test_recommendation_domain.py
?? tests/unit/test_recommendation_evidence.py
?? tests/unit/test_recommendation_m11.py
?? tests/unit/test_recommendation_m12.py
?? tests/unit/test_recommendation_m1_final.py
?? tests/unit/test_recommendation_m2a1.py
?? tests/unit/test_recommendation_m2b.py
?? tests/unit/test_recommendation_m2b1.py
?? tests/unit/test_recommendation_m2b2.py
?? tests/unit/test_recommendation_m2b3.py
?? tests/unit/test_recommendation_m2b4.py
?? tests/unit/test_recommendation_m2b5.py
?? tests/unit/test_recommendation_m3a.py
?? tests/unit/test_recommendation_probe_safety.py
?? tests/unit/test_recommendation_store.py
?? tests/unit/test_strategy_recommendation.py
```

**M3-A 已完成并在此停止，等待独立验收**：未接入生产现场、未修改公共契约、未重启服务、未安装调度器、未提交或推送。下一阶段需由用户/维护者裁决：① M3-A 独立验收结果；② 是否批准 M0 P3（Market 公开停牌证据查询）以支持真实停牌日的自动可解释排除；③ 是否进入 M3-B（实际当日盘后前向观察）或 M4（原策略连续运行）。
