# 多策略荐股系统｜M2-C 真实 #8 历史数据端到端验收报告

2026-12-13 · 经用户明确授权后执行真实 #8（`run-33d4c144c9af46a9b674ed26229548e5`）端到端验收 · 状态：完成，**停止等待独立验收**。本轮**零修改**业务代码与既有测试（`modules/`、`tests/`、`scripts/`、`host/`、`sdk/` 零字节改动，`git diff HEAD` 为空）；**不放宽任何验证规则、不硬编码绕过**；未读取或修改生产 SQLite、未修改原始策略/绑定/历史运行、未重启生产服务、未触发行情补采、未重新运行原策略、未进入 M3、未做 UI/调度/实盘、未提交/推送/reset/clean。

---

## 0. 结论摘要

使用 M2-B.5 已验收的正式推荐证据验证与历史记录链路（`QuantEvidenceSource` → 公开 `quant.list_runs(scope="workspace", state="completed")` → 公开 `quant.read_run_materials` → `evidence.consume_materials(extract=True)` + 注册基线 `PILOT8` → `RankedHistoryAdapter` → `record_run_history_async` → 隔离 `Store`），在**真实三进程隔离平台（Market + Quant + ModuleProcess 驱动进程）**上对获准只读导出的真实 #8 **33 件冻结产物（34,523,265 字节）**完成端到端验收：

- **正式验证一次全绿（零兼容缺陷、零代码改动）**：`verdict == "passed"`，**50/50 项检查全部通过**（`structure: 23 passed / 0 failed / 0 notRun`，`content: 27 passed / 0 failed / 0 notRun`）；绑定注册基线 `pilot8-csi500-lowvol-monthly`（`source="registered"`, `complete=true`, `missing=[]`）；`consumedReferences`（14 件）⊆ `returnedReferences`（33 件），14 件消化文件 sha256 与导出清单逐件一致，应答零机器路径泄漏。
- **96 截面全量逐行核对零差异**：从隔离 `Store` 经 `history_detail` 逐一回读全部 192 条快照（96 `decision` + 96 `simulation`），与原始 33 件冻结产物逐截面、逐行、逐字段比对：**96/96 接受时点**、**47,319/47,319 排名行**（原生 ID / 稳定 `vi2_` ID / 展示代码 / 排名 / 冻结信号分值 / 权重 / 时点成分全等，分值最大误差 `0.0`）、**1,920/1,920 正目标与 `snapshot_items`**（每期 20 × `0.0475`，最大误差 `0.0`）、**96/96 期现金 `0.05`**（最大误差 `4.16e-17`）、**1,851/1,851 订单**（`1,844 Filled / 7 Rejected`）、**1,844 成交**、**375 交易**，**差异计数 `mismatchesCount == 0`**；且与 4 份既有试点样张（`2019-01-11` / `2019-05-06` / `2024-01-02` / `2026-12-01`）逐字段 bit-exact 一致。
- **G02 黄金样例（2019-05-06 `600277.SH`）全部四项独立事实通过**：排名第 17、目标权重 `0.0475` 保留未替换、账本 22 单（21 Filled / 1 Rejected，`600277.SH` 拒单 `filled=0.0` 且 `unfilled` 含引擎原文）、事后 `actualWeights["600277.SH"] == 0.0`。
- **历史写入、查询、跨工作区隔离、幂等与冲突阻断全部通过**：首发写入 192 快照 / 192 槽位 / 192 清单 / 1,920 items / 1,947 events（96 决策 + 1,851 订单）/ 0 outbox / 0 forward 槽位；重复执行幂等复用全部 192 个 `snapshotId`（`revision_no` 最大保持 1，审计 `snapshot_reused=192`、`manifest_reused=192`）；跨工作区在 `list_runs` 归属阶段即拒绝（`materialsReads=0`，SQLite 零写入）；真实 96 期全量同键异果测试（保持 50 项校验仍全绿但微调首期 rank-1 分值 `-1e-6`）触发 Store `nondeterministic` 冲突阻断，原 192 快照原封不动。
- **真实 #8 隔离副本上的 14 项 G09 / G04 异常反例 14/14 拒绝且零写入**（`snapshots = attempts = day_slots = manifests = 0`）。
- **原始数据零变更证实**：生产 `qruns/run-33d4c144...` 下全部 33 件源文件导出前与验收后逐件 `size / mtimeNs / inode / sha256` **33/33 完全一致**；试点 `--audit` 前后输出完全一致；既有 **397 项测试**全部通过。

---

## 1. 授权范围、只读导出与隔离条件

| 项目 | 实测事实 |
|---|---|
| 闭合导出清单 | `output/recommendation-m2a3/export-manifest-plan.json`（`fileCount=33, closed=true, wildcards=[]`） |
| 只读归档路径（仓库外） | `/tmp/talyx-m2c-pilot8-readonly/pilot8-33files.tar`（权限 `0444`，`34,590,720` B，sha256 `82c78e33cf1b4f5ef2423ace231c5c5729c9e879871e9d6c5654ccafac5c9e14`） |
| 导出元数据与前后指纹 | `/tmp/talyx-m2c-pilot8-readonly/manifest.sha256.json`（`0444`，33 件合计 `34,523,265` B）、`pre-export-source-fingerprint.json`（`0444`） |
| 明确未导出 / 未触碰 | `bars.parquet`、`prices.parquet`、`stock-sessions.parquet`、`extras/**`、`named/`、`source/`、`common/` 及生产 `work-records.sqlite3` / `library.sqlite3` |
| 隔离运行方式 | 每次执行均在独立 `TemporaryDirectory` 内从只读 tar 解包并逐件校验 33 件 `size + sha256`，隔离 Quant `work-records.sqlite3` 仅由 33 件冻结产物与已归档 `output/recommendation-m2a/probe-answer.json` 构造 2 条元数据记录（**零生产 SQLite 读取**）；推荐历史落入独立临时 `recommendation.sqlite3`；运行结束自动删除全部临时解包目录 |
| 导出包清理命令（验收后） | 当前保留 `/tmp/talyx-m2c-pilot8-readonly/` 供独立验收复跑；独立验收结束后可执行 `rm -rf /tmp/talyx-m2c-pilot8-readonly` 彻底清除 |

---

## 2. 真实 #8 数据对照表（逐项与逐截面）

### 2.1 核心指标总对照表

| 验收指标 | 预期基线 | 正式链路 `gold`（隔离三进程） | 隔离 `Store` 落库与全量逐行回读核对 | 差异 |
|---|---:|---:|---:|---|
| 基准运行 ID | `run-33d4c144c9af46a9b674ed26229548e5` | 一致 | 一致（192/192 快照） | 0 |
| 策略对象 / 钉版 | `eee4c390-…` / `ver-5165bcf4042e` (v1) | `signal_pin` passed | `signalPins` + 192 manifest 一致 | 0 |
| 接受调仓时点 | 96 | 96（`accepted=96, skipped=0`） | 96 `decision` 快照，2019-01..2026-12 连续 96 个自然月每月唯一 | 0 |
| 完整排名记录 | 47,319 | 47,319（`signalLinkedRows=47,319`） | 47,319/47,319 逐行核对（ID/symbol/rank/score/weight/成分全等） | 0 |
| 正权重目标 | 1,920（96 × 20） | 1,920（每期 20 × `0.0475`） | 1,920 payload targets & 1,920 `snapshot_items`，`max(|w-0.0475|)=0.0` | 0 |
| 目标现金 | 每期 5%（`0.05`） | `targets_structure` / `targets_ledger_agree` passed | 96/96 期 `0.05`（`cashSource="derived"`，`max(|c-0.05|)=4.16e-17`） | 0 |
| 原生订单 | 1,851 | `ordersRows=1,851`（`report-3`） | `report-3`=1,851、`strategy/orders.parquet`=1,851、96 期账本与 `simulation` 事件合计=1,851 | 0 |
| 成交 | 1,844 | `order_fillsRows=1,844`, `fillsRows=1,844` | `report-4`=1,844、`report-5`=1,844、`strategy/fills.parquet`=1,844、账本 `Filled`=1,844 | 0 |
| 拒单 | 7 | 7（`Rejected`） | `report-3`=7、`strategy/orders`=7、账本 `Rejected`=7（逐单明细见 §3.2） | 0 |
| 交易 | 375 | `positionsRows=375`（`report-6`） | `report-6`=375、`strategy/trades.parquet`=375 | 0 |
| 首次决策 | `2019-01-11` | `2019-01-11T07:00:00+00:00` | `2019-01-11T15:00:00+08:00`（`1547190000000000000` ns） | 0 |
| 最后决策 | `2026-12-01` | `2026-12-01T07:00:00+00:00` | `2026-12-01T15:00:00+08:00`（`1796108400000000000` ns） | 0 |
| 冻结信号 / 成分区间 / 剔除 / 标的映射 | 948,056 / 1,360 / 460 / 1,180 | 948,056 / 1,360 / 460 / 1,180 | 逐项核对一致（`info.sources=1,180` 双向一一） | 0 |
| G03 静态绩效与费用（33 件内） | 年化 6.82%、Sharpe +0.24、回撤 -28.0% | 初始 `1,000,000.00` → 期末 `1,804,951.74278` CNY（+80.50%），CAGR `6.8204%`，Sharpe `+0.2392`，MDD `-27.9818%`，日收益 `2,165`（`report-2`）/ 权益快照 `12,106`（`report-0`）；毛利 `913,711.07471` − 费用 `40,295.46` − 价差 `43,300.020275` − 冲击 `25,163.851655` = 净利 `804,951.74278` | 与文档基线一致 | 0 |

### 2.2 全部 96 截面分布与关键代表截面对照

完整 96 期逐截面汇总表存档于 `output/recommendation-m2c/m2c-96-sections.json`（每期均逐行核对完毕，`mismatchesCount == 0`）：

- **96 期分布范围**：成分池 `poolTotal ∈ [499, 500]`；参与排名 `ranked ∈ [447, 500]`（合计 `47,319`）；正目标每期恒为 `20`（合计 `1,920`）；账本显式零目标 `explicitZeros ∈ [953, 1,108]`（全部属于冻结宇宙且与正目标互斥）；每期订单 `orders ∈ [12, 27]`（合计 `1,851`，其中 `1,844 Filled + 7 Rejected`，无零订单截面，故 96 期均有 `decision` 与 `simulation` 双通道快照）。
- **关键代表截面明细**（其中 4 期与 `output/strategy-recommendations/v1/` 既有试点样张逐字段 bit-exact 核对全等）：

| 期次 | 决策日期 | 成分 / 排名 | 正目标 × 单重 + 现金（来源） | 显式零目标 | 订单（成/拒） | Rank 1 标的（分值） | Rank 20 标的（分值） | 与试点样张逐字段比对 |
|---:|---|---|---|---:|---|---|---|---|
| #1（首次） | `2019-01-11` | 499 / 459 | 20 × 4.75% + 5.00% (`derived`) | 953 | 20 (20/0) | `600545.SH` (`-2.410371`) | `000623.SZ` (`-1.317857`) | targets/cash/coverage/orders/unfilled/zeros 全等 |
| #5（G02） | `2019-05-06` | 500 / 488 | 20 × 4.75% + 5.00% (`derived`) | 967 | 22 (21/1) | `600545.SH` (`-2.378863`) | `002818.SZ` (`-1.302435`) | targets/cash/coverage/orders/unfilled/zeros 全等 |
| #61（G04 月界） | `2024-01-02` | 500 / 494 | 20 × 4.75% + 5.00% (`derived`) | 1,106 | 23 (23/0) | `688538.SH` (`-2.523222`) | `300296.SZ` (`-1.141879`) | targets/cash/coverage/orders/unfilled/zeros 全等 |
| #96（末次） | `2026-12-01` | 500 / 499 | 20 × 4.75% + 5.00% (`derived`) | 1,105 | 19 (19/0) | `688235.SH` (`-1.805089`) | `688188.SH` (`-1.224334`) | targets/cash/coverage/orders/unfilled/zeros 全等 |

---

## 3. G02 黄金样例（2019-05-06 `600277.SH`）与全部 7 笔拒单明细

### 3.1 2019-05-06 `600277.SH` 黄金样例（隔离 Store 回读实证）

- 决策标识：`run-33d4c144c9af46a9b674ed26229548e5-1557126000000000000`
- 样例快照 ID：`decision = e616cc24755246f6a14ed3b780bd41a0`，`simulation = 22095d8ed8d046f7819ee57779e5d5f7`
- **事实 1（撮合前排名与目标保留）**：`600277.SH`（原生 `600277_SH-CN-edd0994a.SIM_CNY`，稳定 ID `vi2_1856682bb48949ab899aa18ca7000881`）在 `decision.payload.ranking`、`decision.payload.targets` 与 `snapshot_items` 中均为 `rank = 17`、`score = -1.3350071735701656`、`weight = 0.0475`、`selected = true`；全期 20 只目标全为 `0.0475`、现金 `0.05`（`derived`），未被替换为第 21 名。
- **事实 2（执行拒单）**：`simulation` 通道 `ordersCount = 22`（`Filled: 21, Rejected: 1`）；`600277.SH` 订单 `side="Buy", qty=8896.0, filled=0.0, price=null, status="Rejected", reason="No bar: halted or not trading, the position is kept."`，同时出现在 `unfilled` 列表。
- **事实 3（成交为 0）**：`filled == 0.0`、`price is None`。
- **事实 4（事后持仓显式 0 证据）**：`simulation.actualWeights["600277.SH"] == 0.0`（非零实际持仓共 19 只）。
- **时间诚实性**：`executionTimes` 明确标为 `orderAt="unknown", fillAt="unknown", evidence="ledger_row_instant_only"`，未将决策时点冒充为订单/成交时间。

### 3.2 真实 #8 全部 7 笔拒单明细（从隔离 Store 96 期 simulation 快照汇总）

| 决策日期 | 标的 | 方向 | 数量 | 成交 | 状态 | 引擎拒单原因原文 | 目标权重 | 事后 `actualWeight` |
|---|---|---|---:|---:|---|---|---:|---:|
| `2019-05-06` | `600277.SH` | Buy | 8,896 | 0 | Rejected | `No bar: halted or not trading, the position is kept.` | 0.0475 | `0.0`（G02 黄金样例） |
| `2019-09-02` | `600545.SH` | Buy | 100 | 0 | Rejected | `No market for 600545_SH-CN-b36189b5.SIM_CNY` | 0.0475 | `0.051141`（既有持仓保留） |
| `2020-06-01` | `603868.SH` | Sell | 238 | 0 | Rejected | `Quantity 238 violates minimum 117 / increment 117` | 0.0475 | `0.055695`（既有持仓保留） |
| `2020-12-01` | `600755.SH` | Sell | 572 | 0 | Rejected | `No bar: halted or not trading, the position is kept.` | 0.0475 | `0.049755`（既有持仓保留） |
| `2021-08-02` | `601139.SH` | Buy | 9,856 | 0 | Rejected | `No market for 601139_SH-CN-1680c78b.SIM_CNY` | 0.0475 | `0.0` |
| `2021-10-08` | `600881.SH` | Buy | 22,700 | 0 | Rejected | `No market for 600881_SH-CN-cfb4221c.SIM_CNY` | 0.0475 | `0.0` |
| `2022-12-01` | `600663.SH` | Sell | 107 | 0 | Rejected | `No bar: halted or not trading, the position is kept.` | 0.0475 | `0.048457`（既有持仓保留） |

归因分布：停牌无 bar 3 笔 + 涨停/无开盘市场拒买 3 笔 + 最小交易单位 1 笔 = 7 笔，与原始运行审计记录完全吻合。

---

## 4. G01–G04 与 G09 证据验证结果

### 4.1 G01–G04 对照

| 用例 | M2-C 边界内实测验证结论 | 边界/缺口说明 |
|---|---|---|
| **G01**（#8 全历史） | **通过（实测）**：96 接受时点、47,319 排名行、1,920 正目标、首 `2019-01-11`、末 `2026-12-01`，全部 96 期逐行 ID/排序/分值/权重/现金/成分与原件零差异 | 无 |
| **G02**（2019-05-06） | **通过（实测）**：20 × 4.75% + 5% 现金、22 单 21 完成 1 拒绝、`600277.SH` rank 17 保留未替换、拒单 0 成交、事后持仓显式 `0.0` | 无 |
| **G03**（基线不变） | **静态部分通过（实测）**：1,851 订单、1,844 成交、375 交易、净值/收益/费用静态原件全等；原 33 件源文件前后 `stat+sha256` 33/33 零变更；试点 `--audit` 前后一致 | **重跑对照未执行**（执行边界 5 禁止重跑原策略，见 §7） |
| **G04**（月界与迟发） | **部分通过（实测）**：`2024-01-02` 月界截面通过、96 期每月唯一接受无重复、`2026-12-01` 末截面全部落库为 `mode=replay / validity=historical / publication=research_only` 且 `forward_slots=0, outbox=0`；隔离副本 `2024-01-02` 翻转为 `skipped` 变异反例被拒绝且零写入 | ①真实 #8 本身 `skipped=0`（无原生跳过正例）；②`ver-5165bcf4042e` 实际发布时点 `1796781967154`（`2026-12-09T02:06:07.154Z`）及 `recordedAt` 不存于 33 件冻结产物，本轮遵循方案 A 未读生产 `library.sqlite3`，沿用 M2-A 归档公开证据（`output/recommendation-m2a/probe-answer.json` L6655–6830） |

### 4.2 G09（真实 #8 隔离副本异常反例，14/14 全部拒绝且零写入）

全部用例均从只读 tar 解包到独立隔离副本、走正式 `record_run_history` 链路与注册基线 `PILOT8` 执行，结果存档于 `output/recommendation-m2c/m2c-acceptance-summary.json` 与 `m2c-g03-and-extra.json`：

| 用例 ID | 在真实 #8 隔离副本上施加的异常 | 结果 | 稳定拒绝码（`failedCodes`） | SQLite 写入（snapshots/attempts/day_slots/manifests） |
|---|---|---|---|---|
| `G09-1-top10-summary` | 真实 `report-17` 截断为每期仅前 10 名 | 拒绝 | `index_row_mismatch`, `decisions_ranking_mismatch`, `targets_structure_mismatch`, `ledger_targets_mismatch`, `example_rank_mismatch`, `example_targets_mismatch`, `ranked_at_example_mismatch` | `0/0/0/0` |
| `G09-2-missing-ref` | 返回引用删去 `library-values.parquet`（文件仍在磁盘） | 拒绝 | `reference_missing` | `0/0/0/0` |
| `G09-3-duplicate-event` | 真实 `report-16` 复制 `2019-05-06` 决策行 | 拒绝 | `decisions_structure_mismatch`, `decisions_ranking_mismatch`, `index_row_mismatch`, `signal_linkage_failed`, `targets_structure_mismatch` | `0/0/0/0` |
| `G09-4-ms-collision` | `report-16` 注入纳秒不同（+100 ns）但同毫秒碰撞决策行 | 拒绝 | `decisions_structure_mismatch`, `decisions_ranking_mismatch`, `index_row_mismatch`, `ledger_targets_mismatch`, `targets_structure_mismatch` | `0/0/0/0` |
| `G09-4b-ledger-ms-duplicate` | 真实 `rebalances.parquet` 复制一行导致毫秒键碰撞 | 拒绝 | `ledger_duplicate_section` | `0/0/0/0` |
| `G09-5-path-traversal` | 真实 `result-index.json` 注入越界路径 `../../invocation.json` | 拒绝 | `reference_unsafe`（及下游示例失配） | `0/0/0/0` |
| `G09-6-nan-score` | 真实 `report-17` 首行分值改为 `NaN` | 拒绝 | `ranking_value_not_finite`, `signal_value_not_finite` | `0/0/0/0` |
| `G09-7-wrong-signal-version` | 真实 `invocation.json` 信号钉版改为 `ver-wrong0000000` | 拒绝 | `signal_pin_mismatch` | `0/0/0/0` |
| `G09-8-id-mismatch` | 真实 `report-17` 某行原生 ID 改为未知标的 | 拒绝 | `identity_mapping_gap`, `signal_not_available_at_section` | `0/0/0/0` |
| `G09-9-weight-mismatch` | 真实账本首期某只正目标权重改写 `0.0475 → 0.045` | 拒绝 | `ledger_targets_mismatch` | `0/0/0/0` |
| `G09-10-unicode-dup-key` | 真实 `2019-05-06` 账本 `targets` 注入 `\u003600277.SH` 重复键 | 拒绝 | `ledger_targets_duplicate_key`, `execution_targets_duplicate_key`, `example_execution_unreadable` | `0/0/0/0` |
| `G09-11-missing-actual-target` | 真实非黄金期 `2019-01-11` 账本 `actual` 删去一只正目标键 | 拒绝 | `execution_actual_missing_targets` | `0/0/0/0` |
| `G09-12-ranking-order-swap` | 真实 `report-17` 首期互换第 1/2 名 rank（分值与信号不变） | 拒绝 | `ranking_order_mismatch` | `0/0/0/0` |
| `G04-mut-skipped-section` | 真实 `report-16` 将 `2024-01-02` 翻转为 `skipped` | 拒绝 | `decisions_structure_mismatch`, `decisions_ranking_mismatch`, `ledger_section_for_skipped`, `targets_structure_mismatch` | `0/0/0/0` |

---

## 5. 历史写入、查询、跨工作区隔离与幂等性实测

1. **隔离三进程正式写入（首发，耗时 `7.77s`）**：
   - `materialsReads == 1`；落库 `snapshots=192`（96 decision + 96 simulation）、`day_slots=192`（全部 `mode="replay"`，`forwardSlotsWritten=0`，`lingeringLeases=0`）、`manifests=192`、`attempts=192`、`snapshot_items=1,920`、`snapshot_events=1,947`（96 决策事件 + 1,851 订单事件）、`outbox=0`、`nonHistoricalSnapshots=0`。
2. **重复执行幂等性（二次运行，耗时 `7.98s`）**：
   - 全部 192 个 `snapshotId` 与首发逐一全等（`identicalSnapshotIdsAll192=true`）；
   - `snapshots=192`、`day_slots=192`、`manifests=192`、`items=1,920`、`events=1,947`、`outbox=0`、`maxRevisionNo=1` 全部不变；
   - 审计日志精确记录 `create_binding=1`、`ensure_slot=192`、`publish_snapshot=192`、`manifest_reused=192`、`snapshot_reused=192`。
3. **真实 96 期全量同键异果冲突阻断**：
   - 在已入库 192 条快照后，隔离副本同时微调 `2019-01-11` 第 1 名在 `report-17` 与 `library-values` 中的分值 `-1e-6`（`consume_materials` 50 项检查仍 `verdict="passed"`），重跑 `record_run_history` 触发 Store `nondeterministic` 冲突并整批回滚，前后计数 `192/192/192/192` 与原始首期 rank-1 分值完全未变。
4. **查询与跨工作区隔离**：
   - `query_history` 过滤实测：全量 `192`、按 `binding_id` `192`、按 `run_id` `192`、按错 `run_id` `0`、按 `channel=decision/simulation` 各 `96`、按 `outcome=decided/updated` 各 `96`、按 `mode=replay/forward` `192/0`、按单日 `2019-01-11`/`2019-05-06`/`2024-01-02`/`2026-12-01` 各 `2`、按 2024 全年 `24`。
   - 跨工作区 `other`：`verify_only` 与 `record_formal` 均在 `list_runs` 归属阶段拒绝（`materialsReads=0`，`snapshots/attempts/day_slots/manifests/items/events/outbox` 全为 `0`）；`query_history(other)` 返回 `0`；`history_detail(other, owner_snapshot_id)` 返回 `not_found`。

---

## 6. 差异明细与真实数据特征观察

- **逐期逐行核对差异数：`0`**（`mismatchesCount == 0`，未发现任何真实数据兼容性缺陷，未改动或放宽任何验证规则）。
- **值得记录的 3 项真实数据特征（全部与既有严格契约完全自洽）**：
  1. **账本现金行省略**：真实 #8 `output/strategy/rebalances.parquet` 全部 96 期 `targets` JSON 中均不含显式 `"CASH"` 键（`ledgerExplicitCashSections == 0`），全部 96 期经 `LongOnlyEqualBudget` 高精度推导为 `0.05`（`cashSource="derived"`，浮点误差 `4.16e-17`），印证了 M2-B.1 现金推导契约的必要性。
  2. **同分对自然存在**：真实 #8 全部 96 期共含 **1,299 对**相邻同分排名行，`_ranking_order` 按非递减单调核验全部通过且不发明 tie-break 规则。
  3. **拒单事后残仓分化**：7 笔真实拒单中 3 笔（含 G02 黄金样例 `2019-05-06 600277.SH`）事后持仓为 `0.0`，另 4 笔为既有持仓减仓/加仓被拒而保留 `4.85%–5.57%` 残仓，印证了 M2-B.3 仅在黄金样例期约束 `0.0`、不泛化到普通拒单的正确性。

---

## 7. 无法在 M2-C 边界内证明的项目（如实单列）

1. **G03 原生重跑等价对照**：执行边界第 5 条明确禁止重新运行原策略，故本轮仅核对 33 件静态原生产物中的 1,851 订单 / 1,844 成交 / 375 交易 / 账户权益与费用，**未执行重跑对照、不宣称重跑等价**。
2. **G04 真实 #8 中的 `skipped` / “首日跳过次日接受”原生正例**：真实 #8 `Signal rebalances` 全部 96 行为 `state="rebalanced"`、0 行 `skipped`；本轮仅在隔离副本上验证了 `skipped` 变异拒绝，不声称真实 #8 存在跳过事件。
3. **G04 因子库实际发布时点 `publishedAt=1796781967154`（`2026-12-09T02:06:07.154Z`）的本轮隔离实测**：33 件冻结产物不含该字段，按获批的边界确认 4 方案 A 本轮零读取生产 `library.sqlite3`，沿用 M2-A 归档公开实测（`output/recommendation-m2a/probe-answer.json` L6655–6830）。
4. **生产在线工作区记录本身的归属与生产数据库文件字节哈希**：按获批的必选 2 方案 A 与边界 3 方案 A，本轮零接触生产 SQLite（`work-records.sqlite3` / `library.sqlite3`），隔离实例上的 `workspaceId` 为新绑定测试工作区，仅证明正式链路机制与 33 件冻结产物零变更；不声称生产在线服务接入或生产工作区归属。

---

## 8. 实际执行命令与验收结果

| 命令 | 结果 |
|---|---|
| 导出前只读对照：`.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00`（exit 0） |
| 33 件只读导出 + tar 逐件回读校验（输出 `/tmp/talyx-m2c-pilot8-readonly/`） | `fileCount=33, totalBytes=34,523,265, tarBytes=34,590,720, tarVerified=true`（exit 0） |
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B output/recommendation-m2c/run_m2c_acceptance.py` | **exit 0**（113.13s）：50/50 checks passed；96 截面 / 47,319 排名 / 1,920 正目标 / 1,851 订单 / 1,844 成交 / 375 交易逐行零差异；192 快照幂等复用；跨工作区零写入；12 项 G09/G04 反例 + 96 期 `nondeterministic` 冲突全过 |
| G03 静态绩效费用 + 补充 G09（`ledger_duplicate_section` + `ranking_order_mismatch`）检查脚本 | **exit 0**：2/2 补充反例拒绝且零写入；G03 静态净值/收益/费用全核（存档 `output/recommendation-m2c/m2c-g03-and-extra.json`） |
| 验收后 33 件源文件完整性比对（`size/mtimeNs/inode/sha256`） | `filesChecked=33, diffsCount=0, all33IdenticalStatAndSha256=true`（存档 `output/recommendation-m2c/m2c-post-source-integrity.json`） |
| 验收后只读对照：`.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00`（exit 0，与导出前完全一致） |
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **397 passed**（16.47s，exit 0） |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | **All checks passed!**（exit 0） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0**（契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused`（exit 0） |
| `git diff HEAD --stat` | **空**（已跟踪文件零改动） |

---

## 9. 改动文件与停止点

- **代码与测试改动**：**零**（`modules/`、`tests/`、`scripts/`、`host/`、`sdk/` 零改动，已跟踪文件零改动）。
- **新增报告（未跟踪）**：`docs/strategy-recommendation-m2c-report.md`
- **验收脚本与证据存档（git 忽略目录 `output/recommendation-m2c/`）**：
  - `output/recommendation-m2c/run_m2c_acceptance.py`
  - `output/recommendation-m2c/m2c-acceptance-summary.json`
  - `output/recommendation-m2c/m2c-96-sections.json`
  - `output/recommendation-m2c/m2c-g03-and-extra.json`
  - `output/recommendation-m2c/m2c-post-source-integrity.json`
- **仓库外只读导出归档**：`/tmp/talyx-m2c-pilot8-readonly/{pilot8-33files.tar, manifest.sha256.json, pre-export-source-fingerprint.json}`（`0444`，独立验收完毕后可 `rm -rf /tmp/talyx-m2c-pilot8-readonly` 清理）。

M2-C 真实 #8 历史数据端到端验收已完成，**在此停止等待独立验收**：暂不进入 M3，不做 UI、调度或实盘，未提交/推送/reset/clean。
