# 多策略荐股系统｜M2-A.2 交付报告

2026-12-12 · 依据用户 M2-A.2 任务书（真实格式兼容、证据真实性校验、零修改 Quant 的来源归属验证）执行 · 状态：完成，**停止等待独立审阅**。本轮不进入 M2-B、不开发日榜、不开发 UI、不安装调度器、不做生产接入。未修改 Quant/Market/Host/SDK、未修改原策略/参数/因子/版本绑定/原始报表/历史运行、未运行真实回测、未触发补采、未发布因子、未改 autoUpdate、未重启生产服务、未启动指向生产目录的第二个 Host、未读取或复制生产私有 SQLite、未拼接生产 Quant 私有目录、未复制生产 run 文件夹、未调用上游私有 HTTP、未跨模块 import 私有实现、未提交/推送/reset/clean。`store.py` 本轮零改动（M1 正式验收通过，不重构）。

## 0. 结论摘要

六个问题（A–G 中的 A/B/C/D/E/F/G 七个整改点）全部按「先写失败回归、再最小修复」完成。修复前行为用**逐字重建的 M2-A.1 消费者**独立复现（存档 `output/recommendation-m2a2/prefix-repro/`），与审阅者实测一致；修复后同一组异常全部转为结构化 rejected（具体检查码见 §1）。规定验收命令全部通过：**267 passed**（基线 213 保持 + 新增 54）、契约零变化、i18n strict 通过、ruff 通过、试点 audit 与 #8 基线一致。来源归属经**真实三模块平台 + 生成客户端 `quant.list_runs`** 双工作区实测：属主工作区证明归属（内容通过后 verdict=`passed`）、跨工作区在归属阶段拒绝且**未读取任何材料**、模块调用方与 user caller 行为一致——**无需修改 Quant，无需新提案**。

**诚实声明**：真实 #8 经公开引用通道的完整黄金核对在本轮**仍未执行、不声称通过**（无获准的真实证据样本，见 §7/§8）。本轮对真实原件的使用仅限三类获准事实：(a) `scripts/strategy_recommendation.py` 同级别的本机只读勘察（`result-index.json`、`invocation.json`、`info.json` 三个 JSON 的结构元数据，无 SQLite、无复制）；(b) 上一轮已归档的公开引用名称（`output/recommendation-m2a/probe-answer.json`）；(c) 试点 `--audit` 只读对照。真实结构事实只用于构造合成 fixture，未把生产数据变成测试依赖。

## 1. 每个独立反例：修复前 → 修复后

修复前列来自重建的 M2-A.1 消费者实测（`output/recommendation-m2a2/prefix-repro/prefix-results.json`）；修复后列来自同一组异常施加到 M2-A.2 消费者（`postfix-results.json`），并各有一个常驻回归测试锁住（`tests/unit/test_recommendation_evidence.py`）。

| # | 反例 | 修复前（M2-A.1 实测） | 修复后（M2-A.2 实测） | 回归测试 |
|---|---|---|---|---|
| A | 真实引用键格式（索引相对名 `python/…/report-17.parquet` vs 返回键 `output/python/…/report-17.parquet`） | 全部报表 `reference_missing`（复现 11 张索引表全部不可解析），八张必需报表无一可消费 → rejected | 规范化匹配命中，八张必需报表 + 剔除表全部通过（fixture 即真实布局；正例全绿） | `test_A_fixture_carries_the_real_logical_layout` 等 A 组 7 项 |
| A-2 | 索引名与直接键名两种候选命中不同文件 | （无该机制）会按先命中者放行 | `reference_ambiguous` → rejected | `test_A_two_candidates_hitting_different_files_are_refused` |
| A-3 | 绝对名 / `..` / 反斜杠 / 盘符 / `.` 段引用 | `ReferenceSet` 只挡返回键，索引名不设防 | `reference_unsafe` → rejected（5 种形态参数化） | `test_A_unsafe_index_names_are_refused` |
| A-4 | 引用缺失但相邻真实文件在磁盘上 | 仅在恰好同名时才拒；索引名不匹配即 `reference_missing`（拒了但无法消费任何报表） | 精确 `reference_missing`，且该文件从未被打开；相邻文件不参与 | `test_A_a_missing_reference_rejects_even_when_the_file_sits_on_disk` |
| B | 索引含 `Account equity` 等四张同前缀表 | `report_title_ambiguous` → rejected（能拒但无法消费账户状态表） | 语义匹配命中 `Account · <account>`（精确标题/`Title · 限定符`/kind=table/列签名/声明一致性），`report:account` 通过 | `test_B_the_account_state_report_is_identified_by_semantics` |
| B-2 | 多账户歧义（两张 `Account · x`） | `report_title_ambiguous`（不区分语义） | `report_multi_account_unsupported` → rejected，不默认选第一张 | `test_B_multi_account_titles_are_refused_not_defaulted` |
| C1 | `materials.state` completed→failed | `verdict=degraded, failedChecks=none`（误放行） | `run_state_mismatch` → rejected | `test_C_materials_state_changed_to_failed_is_rejected` |
| C2 | `invocation.runId` 改成另一 runId | `verdict=degraded, failedChecks=none` | `invocation_identity: run_identity_mismatch` → rejected | `test_C_invocation_run_id_mismatch_is_rejected` |
| C3 | 一行 rebalanced 改为 skipped | `verdict=degraded, failedChecks=none` | `decisions_structure_mismatch`（接受数 1≠2）+ `decisions_ranking_mismatch` + `targets_structure_mismatch` + `ledger_section_for_skipped` → rejected；gold 记 accepted=1/skipped=1 | `test_C_a_rebalanced_event_flipped_to_skipped_is_rejected` |
| C4 | 冻结信号版本改错 | `verdict=degraded, failedChecks=none` | `signal_version_mismatch` → rejected；钉版层面 `signal_pin_mismatch` | `test_C_wrong_signal_version_on_a_row_is_rejected` / `test_C_signal_pin_mismatch_is_rejected` |
| C5 | 非样例截面一只股票改成不存在标的 | `verdict=degraded, failedChecks=none`（只核样例期） | `identity_mapping_gap` + `signal_not_available_at_section` → rejected，样例期检查保持通过 | `test_E_a_non_example_section_symbol_swap_is_rejected` |
| C6 | 一行排名分值改 -999（其余不变） | `verdict=degraded, failedChecks=none` | `signal_value_mismatch` → rejected | `test_C_a_rank_score_changed_to_minus_999_is_rejected` |
| C7 | 已返回的冻结信号文件实际丢失 | **未处理 `FileNotFoundError`（消息含机器绝对路径）** | `references_exist/reference_file_missing` + `artifact:signals/reference_file_missing` → 结构化 rejected，无异常、无路径泄漏 | `test_C_a_lost_returned_signal_file_is_a_structured_rejection` |
| C-附 | 读取期间文件被替换 / 损坏 parquet / 索引 status 改动 | 无对应检查 | `digest_unstable` / `reference_unreadable` / `index_status_mismatch` → rejected | 对应三个测试 |
| D | 旧合成正例本身：信号 `ts_init` 晚于决策 1 小时、36/40 行分值≠冻结分值、信号行 36 vs 排名行 40 | 正例全绿（消费者无任何信号联接检查，缺陷不可见） | fixture 重建为原生联接契约（见 §3），并对每种错误形态单独拒绝：未来信号 `signal_from_future`、错分 `signal_value_mismatch`、错版 `signal_version_mismatch`、重复信号 `signal_duplicate`、缺信号 `signal_not_available_at_section`、NaN/Inf `signal_value_not_finite`、重复排名 `ranking_duplicate_rank` | D 组 8 项 + `test_D_the_fixture_follows_the_native_signal_join_contract` |
| E | 历史成分只核样例期 | 首截面替换标的无任何失败（同 C5 修复前列） | **每个已接受截面**逐点核对 `knownAt ≤ decisionAt ≤ effectiveUntil`；未来加入/已退出/knownAt 未到/跨期错误成分 → `ranked_outside_constituents`；未知/重复映射 → `identity_mapping_gap`/`identity_mapping_conflict` | E 组 6 项 |

## 2. 真实索引元数据与合成 fixture 的结构对照

真实列为本轮获准只读勘察的事实（`result-index.json`/`invocation.json`/`info.json` 与上一轮公开引用存档）；合成列为重建 fixture 的事实。合成件**刻意不用真实数值**（隔离种子，不得复制生产数据），只对齐**结构与语义契约**。

| 维度 | 真实 #8（只读勘察） | 合成 fixture（M2-A.2） |
|---|---|---|
| 结果索引位置 | `output/result-index.json`，`status=completed`、`operation=strategy.backtest` | 相同（常量 `RESULT_INDEX_REFERENCE`） |
| 索引工件 `name` 口径 | 相对索引逻辑目录：`python/001---8---500----Top20---/report-17.parquet`、`data/index-exclusions.parquet` | `python/001---2a2---500----Top20---/report-*.parquet`、`data/index-exclusions.parquet` |
| `read_run_materials` 返回键口径 | run 根相对：`output/python/…/report-17.parquet`、顶层 `invocation.json`/`info.json`/`library-values.parquet`、`output/strategy/rebalances.parquet` | 相同口径（文件名刻意不叫 report-N，证明无编号硬编码） |
| 必需报表标题（8 张） | Signal rebalances / Signal ranking / Orders / Order fills / Fills / Positions / **Account · SIM_CNY** / Order events | 同 8 张（账号限定符为 `SIM_DEMO`，非生产名） |
| Account 同前缀家族 | `Account equity`(12,106 行)、`Account performance`(1)、`Account daily returns · SIM_CNY-001 · CNY`(2,165)、`Account · SIM_CNY`(1,845) | 同构 4 张：equity(2)、performance(1)、daily returns · SIM_DEMO-001 · CNY(2)、`Account · SIM_DEMO`(1) |
| 排名/决策列签名 | ranking：`index, ts_available(字符串纳秒), instrument, rank, value, weight`（47,319 行）；rebalances：`index, ts_available, state, reason, version`（96 行） | 同列签名；40 行 / 2 行 |
| 身份层次 | `display[]`(native→展示代码) → `info.sources[]`(native→`instrument.instrumentId`=`vi2_…`) → `index.members[].instrumentId`(`vi2_…`)；native ≠ instrumentId ≠ symbol | 同构三层（`vi2_<hash>` 稳定 id 与引擎 native id 不同字符串，`sources` 非空 24 项） |
| 成员区间字段 | `instrumentId, symbol, effectiveTime, effectiveUntil, knownAt`（1,360 区间） | 同字段（24 区间，含未生效/已退出组供反例） |
| 冻结信号 | `library-values.parquet` 948,056 行；`name/instrument/field/value/version/ts_event/ts_init`；`ts_init`(整数纳秒)==决策截面 `ts_available`；`ts_event ≤ ts_init`；`version`=整数 1；`versionId`=`ver-5165bcf4042e`（独立字段）；发布证据 `publishedAt=2026-12-09T02:06:07.154Z`（晚于末截面 2026-12-01） | 46 行（≠排名 40 行）；同七列；同联接契约；`version`=整数 1、`versionId`=`ver-2a2synthetic0001` 分开；`publishedAt=2019-06-01`（晚于两截面，即“历史反例”：实际发布晚于模拟决策，但模拟时钟本身不超前） |
| 剔除表 | 索引声明 `data/index-exclusions.parquet`（460 行，`assetId/instrumentId/symbol/since/until/kind/reason`） | 同名同列（2 行） |

## 3. 八张必需报表：引用匹配与列签名

匹配规则（M2-A.2 实现）：**精确标题 → `标题 · 限定符` 形式 → kind=table → 索引声明 rows/columns 与实际一致 → 本阶段最小列签名**，全部命中才通过；平台正例（真实三模块进程 + 生成客户端）八张全部 `passed`，单元正例与下表一致。真实 #8 的列签名为只读勘察的索引声明列（完整列过长，表中列的是本阶段声明的最小签名及其在真实索引声明列中的核对结论）。

| 索引 title | 真实 #8 | fixture | 最小列签名（消费者声明） | 真实索引声明列核对 | 匹配结果 |
|---|---|---|---|---|---|
| Signal rebalances | 96 行 | 2 行 | ts_available, state, version | ⊆ 真实声明列(index, ts_available, state, reason, version) | ✅ 引用键 `output/python/<unit>/report-rebalances` 规范化命中 |
| Signal ranking | 47,319 行 | 40 行 | ts_available, instrument, rank, value, weight | ⊆ 真实声明列 | ✅ |
| Orders | 1,851 行 | 5 行 | instrument_id, side, quantity, status, ts_init | ⊆（真实列含 32 列） | ✅ |
| Order fills | 1,844 行 | 4 行 | instrument_id, status, filled_qty, ts_init | ⊆ | ✅（与 Fills 分别识别、分别计数） |
| Fills | 1,844 行 | 4 行 | trade_id, last_qty, last_px, ts_event | ⊆（真实列含 commission/info 等，与 Order fills 列集不同） | ✅ |
| Positions | 375 行 | 2 行 | position_id, quantity, ts_opened | ⊆ | ✅ |
| Account（状态） | `Account · SIM_CNY` 1,845 行 | `Account · SIM_DEMO` 1 行 | account_id, currency, total, free, locked | ⊆ 真实声明列(index, total, locked, free, currency, account_id, account_type, margins, reported, info, base_currency) | ✅ 精确标题缺失时经 `标题 · 限定符` 唯一命中；`Account equity/performance/daily returns` 均未误选 |
| Order events | 5,553 行 | 5 行 | event_id, ts_event | ⊆ | ✅ |
| （索引工件）Excluded historical index members and periods | 460 行 | 2 行 | —（行数与 invocation 内联剔除交叉核对） | 同上机制解析 | ✅ 经同一规范化引用解析（问题 A.11） |

## 4. 逐截面身份、分值、信号时钟与成分核验

**消费者实现的核验（内容阶段，逐项检查码）**：

1. 身份链：`info.sources[]` 构造 native→`instrument.instrumentId` 映射（重复映射冲突 → `identity_mapping_conflict`）；排名行的 native 必须可映射（`identity_mapping_gap`），映射到的 instrumentId 必须在该截面冻结成员集内（`ranked_outside_constituents`）。展示 symbol 只作辅助视图，membership 判定只用 instrumentId（`test_E_identity_never_replaces_the_stable_chain` 专项锁定：破坏 display 不影响 membership 判定，但触发 `display_matches_info` 冲突）。
2. 成员集：每截面按 `knownAt ≤ decisionAt` 且 `effectiveTime ≤ decisionAt ≤ effectiveUntil` 从 `invocation.index.members` 独立计算，不从排名/订单/持仓反推。
3. 信号时钟与分值：每个接受截面的每个排名行，按 `(name, field, instrument, ts_init==截面)` 联接冻结信号，恰一行（多行 `signal_duplicate`、零行 `signal_not_available_at_section`、同会话晚戳 `signal_from_future`）；信号 `value` == 排名 `value`（`signal_value_mismatch`），非有限值拒绝（`signal_value_not_finite`）；整数 `version` 相等（`signal_version_mismatch`）；`ts_event ≤ ts_init`（`signal_clock_mismatch`）。行数从不参与——fixture 明确构造 46 信号行 vs 40 排名行并通过（`test_D_signal_rows_are_not_required_to_equal_ranking_rows`）。
4. 钉版与参数：`invocation.libraryValues.items` 唯一项的 `name/fields/version(整数)/versionId(字符串)` 与期望一致（`signal_pin`），参数规范摘要一致（`params_digest`）；整数版本与 versionId 字符串互不顶替（`test_C_integer_version_and_version_id_string_are_not_conflated`）。
5. gold 汇总区分集合：`constituentSections[]`（每截面 members/ranked）、`positiveTargets`、`skippedEvents`、`exclusionsInline`；正目标/零权重/排除分别可数。

**合成 fixture 上的实测**（单元正例 + 平台正例一致）：2 个接受截面，每截面 members=20 / ranked=20（含 2 行显式零权重）/ 正目标 18 × 0.0475 = 0.855、现金 0.145；信号联接 40/40 全部通过；样例截面 2019-05-06（`600204.SH`，rank 17、权重 4.75%）账本 3 单（2 Filled / 1 Rejected、unfilled 含该标的）——目标先于执行、拒单不换标的的语义与试点一致。

**真实 #8 的独立对照（试点授权级，非模块通道）**：本轮复跑 `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144… --audit` → `96 决策 / 1,920 正目标 / 首 2019-01-11T15:00+08 / 末 2026-12-01T15:00+08`，与 #8 基线一致、无回退。上一轮已核的 2019-05-06 截面事实（有效成分 500、排名 488⊆500、`600277.SH` rank 17 / 4.75%、22 单 21 完成 1 拒绝、1,360 成员区间、内联剔除 460=表行数）原样引用 M2-A.1 报告 §2.3，本轮未重复执行；消费者对真实 #8 的同类逐截面核验仍属未验证（§7）。

## 5. 工作区归属：生成客户端实测（零修改 Quant）

实现位置：`modules/recommendation/backend/providers/quant_probe.py::QuantProbe.prove_ownership`。规则即任务书的最小保守来源规则：**仅接受当前可信工作区自己产生的、明确选中对象下的、已完成历史运行**。可信 workspaceId 只来自 Host 盖章的 `x-talyx-workspace` 头（请求体不能自填）；`objectId`/`runId` 经路由白名单校验；`quant.list_runs` 以 `scope="workspace"`（**绝不用 scope=all**）、`objectId=选中对象`、`state="completed"` 调用，**逐 nextCursor 翻页至末页**，要求恰一行命中且其 `workspaceId`==可信上下文；归属证明失败时**在读取任何材料之前**停止（应答只含 `error{code,stage:ownership}` + 脱敏 `ownership`，无 references、无 digests、不透露 run 实际所在工作区）。分页异常（非列表页/非字符串游标/游标不终止超过 500 页/同 runId 重复行）、字段缺失、契约错误分别给出稳定码；未命中时仅在**本工作区**做一次无 state 过滤的定位以区分 `run_not_completed` 与 `run_not_in_workspace`（跨工作区与不存在都归为后者，不泄露他工作区信息）。归属与用途授权分开陈述：`authorization.workspaceOwnership` 与 `authorization.useAuthorization{code:"use_authorization_not_claimed"}` 并列，明确 list_runs 不等于任意用途权限。

**真实平台实测**（`tests/platform/test_recommendation_m2a.py`，Market+Quant+Recommendation 三进程、合成隔离种子、seed 记录归属属主工作区）：

| 场景 | 实测 |
|---|---|
| 属主工作区 verify(objectId, runId, expectations) | `workspaceOwnership.verified=true`、`scope=workspace`、`stateFilter=completed`、`runWorkspaceId==属主`、pages≥1；内容检查全过 → **verdict=passed**（本阶段首次出现完整通过，且以归属证明为前提） |
| 另一工作区 verify(objectId, runId) | `error.code ∈ {run_not_in_workspace, source_workspace_mismatch}`、`stage=ownership`；**无 verification、无 returnedReferences**（材料从未读取） |
| 无 objectId 的诊断 verify | 仍可用，`workspaceOwnership.verified=false (source_workspace_unproven)` → verdict 上限 degraded；读取≠授权的语义保持 |
| list_runs 载荷 | 每页断言 `scope="workspace"`、`state="completed"`、`objectId=选中对象`，载荷无 `"all"` |
| **模块调用方 vs user caller 一致性** | 同一 `list_runs` 查询经 Host `internal.call`（user caller）：属主工作区 `total=1, items=[目标 run]`，另一工作区 `total=0`——与模块调用方（探针经生成客户端）结果**一致**，未观察到不一致 |
| pilot8 期望集对合成 run | `run_identity_mismatch` → rejected（真实基线不自我成全） |

结论：现有公开 `list_runs` 完全满足最小来源规则，**问题 F.14 的缺口提案不再需要，本轮未修改 Quant、未新增公共接口**。

## 6. 全部真实调用 / 合成验证 / 真实历史对照（分列）

| 类别 | 内容 |
|---|---|
| 真实模块调用通过（真实三模块平台，对象为合成隔离种子） | `recommendation→quant.list_runs`（归属证明，正反双工作区）；`recommendation→quant.read_run_materials`（属主工作区经归属证明后调用）；探针诊断路径 `read_run/read_run_table/read_library_*`（沿用）；probe 路由默认不注册复验 404；mode 白名单拒绝实测 |
| 合成验证通过（单元） | `tests/unit/test_recommendation_evidence.py` 56 项 + `tests/unit/test_recommendation_probe_safety.py` 10 项（归属翻页/异常码/拒绝不读材料/错误净化/materials.data 指针脱敏/mode 白名单）；`tests/unit/test_recommendation_m2a1.py` 12 项 M1 反例回归原样保持 |
| 真实历史内容核对通过（试点授权级只读对照） | 试点 `--audit`：96 / 1,920 / 2019-01-11 / 2026-12-01；只读结构勘察三个 JSON（§2 表左列）；上一轮公开引用存档名称复用 |
| 尚未验证 | 真实 #8 经公开引用通道的逐项黄金核对（pilot8 期望 × 真实材料）；`read_run_table` 分页在新种子上的复验（上轮存档事实未重跑）；`format=file` 通道（上轮实测损坏，本轮探针只记录稳定码，不修不用）；`read_library_*` 在新种子上的行为 |
| 存在阻断 | 真实黄金公开消费链：无获准真实样本/导出（§8 方案仍未批准）；真实隔离平台之外的任何生产接入 |

## 7. 真实黄金公开消费链：明确未执行

本轮**没有**把真实 #8 的材料经公开通道送入消费者逐项核对（pilot8 期望集只在平台上对合成 run 验证了拒绝路径）。所有“真实 #8”数字均来自试点授权级对照与既有归档，均如实标注为**非模块通道**。未混淆：§2/§3 表中“真实”列是结构元数据勘察；§4 真实对照是试点工具级；两者都不构成“真实黄金公开消费链通过”。

## 8. 是否仍需生产数据导出

**本轮不需要**：构造合成 fixture 只用了结构事实（JSON 元数据与归档引用名），未触碰任何大表或私有数据库，§1/§3/§4 的全部验证在合成件上闭环。**真实黄金链仍受阻**：若审阅者要求以真实 #8 复验公开消费链，沿用的最小导出方案不变（未批准、未执行）：

- **文件清单（25 件，全部为该 run 自身冻结产物）**：`output/result-index.json` + 结果索引声明的 21 个工件（`python/001---8---500----Top20---/report-0..17.parquet`、`native-result.json`、`manifest.json`、`data/index-exclusions.parquet`）+ `output/strategy/rebalances.parquet` 及 `output/strategy/` 其余 json/parquet 工件、`invocation.json`、`info.json`、`library-values.parquet`；**不含** `bars/prices/stock-sessions` 三张大表，不含任何 SQLite，不含 `source/`、`common/`、`named/`。
- **元数据要求**：逐件 sha256 + 字节数 + 相对路径清单（run 根相对口径，与返回键一致）。
- **校验方法**：测试只断言清单内 sha256，不拼接生产路径；消费者照常只按返回引用集合消费。
- **容量估算**：约 25 MB（1,219 项物料合计 385.7 MB 中剔除三张大表后的索引声明工件 + 冻结产物）。
- **生命周期与清理**：用户批准后由用户（或获准脚本）在仓库外生成只读 tar 放入约定忽略目录；验收完成后由用户删除；模块与测试不持久化绝对路径。批准前真实黄金核对保持 skip/blocked。

## 9. 原回测框架保护检查

- `git status --short --untracked-files=all`：**已跟踪文件零改动**（`git diff HEAD` 为空； recommendation 模块、试点脚本、文档、测试均为既存未跟踪文件，本轮只增改这些未跟踪文件）。无 reset/clean/commit/push。
- 试点脚本 `scripts/strategy_recommendation.py`、`scripts/csi500_momentum_study.py`：零字节改动；`--audit` 输出与 G01 基线逐项一致。
- Quant/Market/Host/SDK/契约生成物：零改动（`scripts/contracts/generate.py --check` exit 0）；`parity.json` 未变（探针路由路径不变，语义描述仍准确）。
- 未运行真实回测、未触发补采、未发布因子、未改 autoUpdate、未重启生产服务、未开指向生产目录的第二个 Host、未装定时器、未读写生产私有 SQLite、未拼接生产私有目录、未复制生产 run 文件夹、未跨模块 import 私有实现、未调用私有 HTTP。
- 撮合、交易成本、复权、日历、停牌、挂单行为：未触碰（全部改动位于 recommendation 模块与其测试）。
- 上一轮证据存档 `output/recommendation-m2a/`、`output/recommendation-m2a1-full-regression.txt`、全部历史报告：原样保留，未覆盖。

## 10. 改动文件与 git status

本轮实际改动（全部为未跟踪文件）：

```text
modules/recommendation/backend/providers/evidence.py      # 问题 A/B/C/D/E：引用规范化匹配(双候选歧义/不安全名)、
                                                          #   报表语义匹配(分隔形式/kind/列签名/多账户拒绝)、
                                                          #   runId 四方一致/state/status/operation/kind 强制、
                                                          #   接受与跳过分别计数、信号钉版(整数版本 vs versionId)、
                                                          #   参数摘要、逐截面成分(身份链/knownAt/effective)、
                                                          #   信号联接(时钟/分值/版本/重复/NaN/Inf)、
                                                          #   digest 稳定性、分阶段(structure/content)结构化报告、
                                                          #   全部文件访问异常 → 结构化检查(无异常/无路径泄漏)、
                                                          #   归属证明折入 authorization(与用途授权分开)
modules/recommendation/backend/providers/quant_probe.py   # 问题 F：prove_ownership(list_runs scope=workspace 逐页,
                                                          #   state=completed, 恰一行, workspaceId 比对, 分页异常码,
                                                          #   拒绝时不读材料)；问题 G：错误净化(无 str(error)/details)、
                                                          #   materials.data 指针脱敏(只回 keys)
modules/recommendation/backend/entry.py                   # 问题 G/F：mode 白名单(_mode_of, 非法值 invalid_mode)、
                                                          #   objectId 校验、OwnershipRefused → ownership 阶段错误信封
tests/unit/recommendation_evidence_fixture.py             # 问题 A/D：重建——真实 output/python/<unit>/ 布局与索引相对名、
                                                          #   四张 Account 家族、vi2_/native 两层身份+非空 sources、
                                                          #   信号 ts_init==截面、分值统一、46≠40 行、整数版本+versionId、
                                                          #   publishedAt 晚于截面（历史反例语义）
tests/unit/test_recommendation_evidence.py                # 重写+新增：A/B/C/D/E 全部反例回归（含修复前形态的
                                                          #   10 个 M2-A.1 反例 A–J 全部保留为拒绝路径）
tests/unit/test_recommendation_probe_safety.py            # 新增：归属证明翻页/异常/拒绝不读材料、错误净化、
                                                          #   materials.data 脱敏、mode 白名单
tests/platform/test_recommendation_m2a.py                 # 重写：双工作区归属正反实测、user/module 调用方一致性、
                                                          #   mode 白名单平台实测、proxy 环境变量恢复、默认不注册
docs/strategy-recommendation-m2a2-report.md               # 本报告
output/recommendation-m2a2/prefix-repro/                  # 修复前/后反例复现存档（重建的 M2-A.1 消费者+脚本+结果）
output/recommendation-m2a2-full-regression.txt            # 全量回归存档（逐项失败清单见 §7.1 说明）
```

`git status --short --untracked-files=all`（报告写入后实测；已跟踪文件改动为零）：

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
?? modules/recommendation/__init__.py
?? modules/recommendation/backend/__init__.py
?? modules/recommendation/backend/adapters/__init__.py
?? modules/recommendation/backend/domain.py
?? modules/recommendation/backend/entry.py
?? modules/recommendation/backend/providers/__init__.py
?? modules/recommendation/backend/providers/evidence.py
?? modules/recommendation/backend/providers/quant_probe.py
?? modules/recommendation/backend/store.py
?? modules/recommendation/locales/zh-CN.json
?? modules/recommendation/parity.json
?? modules/recommendation/public/contract.json
?? modules/recommendation/public/python/client.py
?? modules/recommendation/public/ts/types.tsx
?? modules/recommendation/talyx.module.json
?? scripts/csi500_momentum_study.py
?? scripts/strategy_recommendation.py
?? tests/platform/test_recommendation_m2a.py
?? tests/unit/recommendation_evidence_fixture.py
?? tests/unit/recommendation_fakes.py
?? tests/unit/test_recommendation_domain.py
?? tests/unit/test_recommendation_evidence.py
?? tests/unit/test_recommendation_m11.py
?? tests/unit/test_recommendation_m12.py
?? tests/unit/test_recommendation_m1_final.py
?? tests/unit/test_recommendation_m2a1.py
?? tests/unit/test_recommendation_probe_safety.py
?? tests/unit/test_recommendation_store.py
?? tests/unit/test_strategy_recommendation.py
```

（`output/`、`data/` 为 git 忽略目录，不在列表内。）

## 11. 测试与检查命令（真实运行结果）

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q -rs` | **267 passed**（基线 213 全保持：store 12 + 旧证据反例意图全部保留；新增 54 = 证据 56−12 + 探针安全 10） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0（模块无公共动作变化，契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | 2 texts; 0 shown untranslated; 0 dynamic; zh-CN 0 missing, 0 unused（strict 通过） |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`，与 #8 基线一致 |
| 全量回归 `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest tests -n 4 -m 'not timing'` | 见 `output/recommendation-m2a2-full-regression.txt` 存档；逐项失败清单与基线差异核对见 §11.1 |

### 11.1 全量回归逐项记录（命令：`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest tests -n 4 -m 'not timing'`，实测 19 分 31 秒）

| 指标 | M2-A.1 基线 | 本轮实测 | 差异说明 |
|---|---|---|---|
| failed | 22 | **22** | 逐名核对见下，全部落在既有类属 |
| errors | 40 | **40** | 全部为 agent 组 `httpx.InvalidURL: Invalid port ':1]'`（本机 `no_proxy=[::1]` 伪影，M1.2 起记录的环境问题） |
| passed | 2,383 | **2,437** | +54 = 本轮新增 54 项（证据 44 + 探针安全 10），逐项吻合 |
| skipped | 435 | **435** | 无变化 |

本轮 22 条失败逐名（存档 `output/recommendation-m2a2-full-regression.txt` 与 `output/recommendation-m2a2-failed-list.txt`）：

1. uv/环境构建（3）：`test_block2_quant_dl::test_rebuilt_pyqlib_wheel_contains_all_dl_fixes`、`test_third_party::test_extra_packages_get_their_own_environment`、`test_third_party::test_an_environment_that_cannot_be_built_says_what_is_missing`（`uv` 可执行缺失，基线同源）；
2. PAC/代理（5）：`test_market_network::test_pac_enabled_flag…`、`test_market_read_benchmark` ×2、`test_proxy_transports::test_uv_resolves…[http]/[socks]`；
3. workspaces 多进程时序（4）：`copying_a_closed_workspace`、`closing_a_workspace_stops…`、`a_stuck_module_is_restarted…`、`stopping_the_work_ai_asked_for…`（均 300 s pytest-timeout 时序，基线同源）；
4. block1 并发（2）：`test_toasts_10_concurrent_calls…`、`test_activity_stop_waits_for_job_ended…`；
5. 平台集成（7）：`test_ai`（catalog）、`test_http`（error body）、`test_quant` ×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`；
6. 时序敏感组抖动（1）：本轮为 `test_recorded_changes::test_chart_restores_the_original_conversations_changes_after_restart`——M1-final/M2-A.1 已记录的「该组两跑相差 1 条的固有抖动」（基线该条为 `test_quant_model_check_run::test_a_check_waiting_behind_another_fetch…`，本轮该条通过），同一组已记录时序敏感用例互换，非新增类属。

**推荐模块相关测试 0 失败**（存档文件中无任何 recommendation 命中，`grep -c recommendation = 0`）。不以数量相同单独断言无回归——以上为逐名核对结论；本轮未重新开启任何生产复制测试来换取绿色结果。

## 12. 合成正例与测试期望的修正说明（允许范围内的变更及理由）

1. **fixture 目录布局**：报表从 run 根 `python/demo-unit/` 移到 `output/python/001---2a2---500----Top20---/`，索引 `name` 改为相对 `output/`——对齐真实 #8 的两种键口径（问题 A 的根因，旧 fixture「测试自洽但与原始运行目录语义不同」）。
2. **身份层次**：旧 fixture native==instrumentId 且 `info.sources` 恒空——违背真实身份链（问题 E.6）；重建为 native/`vi2_` 稳定 id/展示代码三层，`sources` 24 项非空。
3. **信号时钟与分值**：旧 fixture `ts_init=截面+1h`、冻结分值 `1.0/slot` vs 排名分值 `1.0/rank`、36 vs 40 行缺联接——违背原生联接契约（问题 D）；重建为 `ts_init==截面`、`ts_event=截面-30天`、统一 `score(slot)`、46 行（含非决策日行，证明按截面×身份联接而非行数比较）。
4. **版本字段**：旧 fixture 把 `ver-2a1…` 字符串塞进 `version` 列——混淆整数版本与 versionId（问题 C.6）；改为整数 `version=1` + 独立 `versionId`，并在 invocation 增加钉版项与发布/记录时间（与模拟时钟分开，`publishedAt` 晚于截面 = 诚实的“发布晚于模拟决策”历史反例；不存在未来模拟信号被当正例）。
5. **Account 家族**：旧 fixture 只有一张 `Account · DEMO`——无法复现真实歧义；补齐四张同前缀表（equity/performance/daily returns/状态）与多账户负例。
6. **期望集字段**：`GoldenExpectations` 新增 `operation/signalName/signalField/signalVersion(整数)/signalVersionId/paramsDigest`，`decisionVersion` 语义从字符串改为整数；PILOT8 补齐真实钉版事实（`中证500低波动(月)`/`value`/1/`ver-5165bcf4042e`/参数摘要，来自试点授权级只读勘察与试点脚本常量）。样例 rank 17、22/21/1 等基线数字不变。
7. **应答形状**：`authorization` 从单一 `{verified, code, note}` 改为 `{workspaceOwnership, useAuthorization}`（归属与用途授权分开陈述）；verdict 从「恒 degraded」改为「归属未证明 → 至多 degraded；归属证明 + 内容全过 → passed」；检查条目增加 `phase` 与 `not_run` 状态（未执行的检查不再缺席或冒充通过）。相应地旧测试对旧形状的断言改为新形状（意图不变：未证明时不得宣称完整通过）。

## 13. 停止点

M2-A.2 交付完成，在此停止等待独立技术审阅：不进入 M2-B、不开发日榜、不开发 UI、不安装调度器、不做生产接入。验收关注建议：①§1 反例在 `output/recommendation-m2a2/prefix-repro/` 下复跑比对；②平台归属双工作区实测（`tests/platform/test_recommendation_m2a.py`）与 user/module 调用方一致性；③引用规范化与多账户歧义的边界用例；④§8 导出方案的裁决（本轮仍不需要，未执行）。
