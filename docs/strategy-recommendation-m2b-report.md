# 多策略荐股系统｜M2-B 交付报告

2026-12-13 · 依据用户 M2-B 任务书（两个边界问题补齐 + 完整历史排名适配器、历史证据入库与查询）执行 · 状态：完成，**停止等待独立验收**。本轮不进入 M3 日榜、不做 UI、不装调度器、不做实盘功能。未修改 Quant/Market/Host/SDK、未修改原策略/参数/因子绑定/历史运行/原报表、未读取生产私有 SQLite、未复制整个生产 run、未触发真实回测/行情补采/因子发布/服务重启、未提交/推送/reset/clean。原试点脚本零字节改动（`--audit` 输出与基线一致）。`store.py` 仅**新增**一个只读查询方法 `query_history`（无任何已验收逻辑改动，见 §2.3）。

## 0. 结论摘要

两项独立审阅边界问题按「先写失败测试、再最小修复」完成：账本非法权重（-0.5/`null`/布尔/字符串/NaN，5 形态参数化）在分类前拒绝（修复前全部 `passed`）；不同分值下第 1/2 名 rank 互换被新增的逐行排序核验拒绝（修复前 `passed`），同分保持引擎原序、方向由钉版契约声明而非硬编码。M2-B 正式历史链路完成：`evidence.consume_materials` 在同一受验证读取窗内提取每个接受截面的**完整排名与完整正权重目标**（分页前十摘要不参与），`RankedHistoryAdapter`（按证据类型、无 #8 硬编码）映射为 decision/simulation 分离的 payload，经 M1 Store 全套门（槽位→围栏租约→封存证据清单→围栏发布）落库为 `mode=replay / validity=historical` 快照，幂等重试复用原件、同键异果 `nondeterministic` 冲突阻断，查询按工作区隔离支持按策略/原运行/决策日期过滤。规定验收全部通过：**302 passed**（283 全保持 + 19 新增）、契约零变化、i18n strict、ruff、试点 audit 与基线一致（96 / 1,920 / 2019-01-11 / 2026-12-01）。

**真实黄金验证：明确 blocked，未伪造**。33 件导出方案已通过技术评审，实际导出等待用户明确授权；授权前模块侧真实 #8 逐期逐标的核对不执行、不声称通过。本轮对真实原件的使用仍只有试点 `--audit` 工具级只读对照。注册的 pilot8 期望集在**入库门**同样拒绝合成 run（`evidence_not_verified`），有专项回归测试锁定「真实黄金基线不祝福合成记录」。

## 1. 两个边界问题：修复前 → 修复后（实测）

修复前实测由新测试在修复前运行得出（9/9 失败），修复后同测试全绿（`tests/unit/test_recommendation_evidence.py` M2-B 组）：

| # | 反例 | 修复前（实测） | 修复后（实测） | 检查码 | 回归测试 |
|---|---|---|---|---|---|
| 1a | 账本显式零权重 → -0.5 | **passed**（正值/零值两类都收不到它，静默落空） | rejected | `targets_ledger_agree: ledger_targets_invalid_weight` | `test_M2B_an_illegal_ledger_weight_…[-0.5]` |
| 1b | 显式零权重 → `null` | **passed** | rejected | 同上 | 同测试 `[None]` |
| 1c | 权重 → 布尔 `true` / 字符串 `"0.0475"` / `NaN` | **passed** | rejected | 同上（参数化 5 形态） | 同测试 `[True]/["0.0475"]/[nan]` |
| 1d | 现金行 → `null` / 负值 | **passed**（null 直接跳过现金核对） | rejected | `ledger_cash_mismatch`（现金单独处理：存在即必须为有限数值且 == 1−Σ正权重） | `test_M2B_an_illegal_cash_entry_is_rejected` |
| 2 | 第 1/2 名 rank 互换（标的/分值/权重/冻结信号全部不变） | **passed**（名次连续 1..n 完好） | rejected | `ranking_order: ranking_order_mismatch`（`ranking_integrity` 仍 passed——仅名次连续确实抓不到） | `test_M2B_a_rank_swap_between_distinct_scores_…` |

**排序语义的实现边界（不擅自引入新规则）**：新增 `ranking_order` 检查，核验「沿 rank 列，冻结发布分值按**钉版方向**单调」——方向是契约事实（`GoldenExpectations.rankingDirection`，pilot8 与合成契约均钉 `ascending`，即原策略 `ranked_lowest_published_score` 的从低到高选入），方向未钉时检查记 `not_run`，钉了反向时同一 run 被拒（专项测试证明方向非硬编码）。**同分**：相等分值允许占据相邻名次（引擎自己的同分顺序不可从冻结证据重推导，消费者不发明 tie-break）；专项测试构造同分截面验证通过。排序核验的输入是已与冻结信号逐行核对过的分值（`signal_value_mismatch` 既有检查），非自环。

## 2. M2-B 历史链路实现

### 2.1 提取：复用现有公开证据消费者（`evidence.py`，同一次受验证读取）

`consume_materials(…, extract=True)` 在原有全部检查之外，于**同一 digest 稳定窗内**捕获适配器物料：决策行（逐截面 state/version）、完整排名行、账本行（targets/orders/unfilled/count 原文）、身份链（native→稳定 instrumentId、native→展示代码）、逐截面成分统计。**verdict ≠ passed 时提取结果被整体剥离**（`report["extraction"]=None`）——拒绝或降级的验证永不携带可回放物料（专项断言）。每截面产出：完整 ranking（全部排名行，含稳定 ID/展示代码/分值/权重/selected）、完整正权重 targets、显式零目标清单、现金、simulation 事实（订单原文/状态计数/unfilled）——**四个事实域分离，targets 只来自排名与账本，绝不由订单/成交/持仓倒推**。

### 2.2 适配器：`adapters/ranked.py`（通用，无 #8 硬编码）

`RankedHistoryAdapter`（kind=`ranked_targets`, version=1）把截面映射为按通道的 store payload：decision 通道 = `outcome=decided` + 完整 ranking（payload 内 `ranking` 全 20/全量行）+ 正权重 targets + 现金 + 显式零目标 + 原生决策事件；simulation 通道 = `outcome=updated` + 账本订单事件（snapshot_events）+ 订单统计/unfilled。**通用性有专项测试**：构造 7 行排名/3 目标/现金 0.70 的人工提取件，payload 全部如实映射；适配器源码不出现任何 #8 数值常量；`watch` 通道显式 `ValueError`（ranked 适配器不承载）。

### 2.3 持久化：M1 Store 全套门（`history.py` + `store.py` 新增只读查询）

每截面 × 每启用通道走一遍既有链条：`ensure_slot`（幂等槽位）→ `acquire_lease(explicit_validation=True)`（围栏令牌）→ `record_attempt`→CHECKING→RUNNING（记录 `run_id`）→VALIDATING→`save_manifest`（封存证据清单：源 run、截面纳秒、适配器版本、**14 个已消费引用的 sha256**、期望集摘要；同键异果在此层即 `nondeterministic`）→`publish_snapshot(notify=False, explicit_validation=True)`（预算规则在真实发布路径上强制）→释放租约。发布失败时尝试记 FAILED、租约必释。

- **幂等重试**：同输入重放 → 同 request key + 同 result digest → 原快照复用（`snapshot_reused`/`manifest_reused` 审计），revision_no 不增长（专项测试断言快照 ID 逐一相同）。
- **冲突阻断**：同 request key 下改动业务结果（构造保持全部检查通过的连续分值篡改）→ `nondeterministic` 拒绝，原件原封不动（专项测试）。
- **查询**（`store.query_history`，新增只读方法）：`(workspace, …)` 恒等过滤，支持按 binding（策略）、按原运行（经 attempt.run_id 精确关联，EXISTS 子查询避免重试重复行）、按决策日期区间、按 channel/mode/outcome；跨工作区 ID 返回空集。`history_detail` 回读 payload（含完整 ranking）+ items。**store.py 无任何既有方法改动**——只增不改。
- **replay 标记**：payload `mode=replay / validity=historical / publication=research_only` + `replay` 块（源 run、截面纳秒、适配器版本）；`is_live_notification=false`；outbox 零事件（专项测试）。无定时器、无现场指针写入、无通知。

### 2.4 真实黄金验收目标：合成镜像逐项核对 + 真实链路 blocked

合成侧以「逐期逐标的」深度核对镜像验收线（`test_golden_numbers_are_verified_period_by_period_not_only_by_count`）：逐期把提取结果与 fixture 自身真值**全行比对**（ID/排序/分值/权重），2 截面 × 20 行全等、36 正目标 × 4.75% + 现金 0.145；2019-05-06 镜像期 `600204.SH` rank 17、目标 4.75% 保持、3 单 2 完成 1 拒绝、拒单不改目标、unfilled 带原因——数量与语义双层核对（G01/G02 形态）。真实侧：`--audit` 96 / 1,920 / 2019-01-11 / 2026-12-01 与基线一致（试点工具级）；**模块通道逐期核对在获准导出前保持 blocked**，pilot8 期望集在入库门拒绝合成 run 的专项回归（`evidence_not_verified` + `run_identity_mismatch`）确保无法伪造通过。

## 3. 运行命令与结果（真实运行）

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **302 passed**（283 全保持 + 19 新增 = 边界 9 + 历史链路 10） |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0（无公共动作变化，契约零变化；M2-B 为模块内部服务与存储查询，未新增路由/公共契约） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | 2 texts; 0 untranslated; 0 dynamic; zh-CN 0 missing, 0 unused |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144… --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`，与基线一致 |
| 全量平台集成 `pytest tests/platform -q` | 83 passed / 15 failed / 8 skipped：14 个失败与 M2-A.3 基线逐名同名对应；新增 1 个为 `test_transport::test_ten_thousand_row_pages_and_quotes_together`——`@pytest.mark.timing` 吞吐测试，规定验收命令（`-m 'not timing'`）本就排除；失败形态为 1 秒窗报价 tick 数 49/50 差 1（p99 延迟全部达标），单独复跑 FAILED/PASSED/FAILED 交替（50 vs >50 边界抖动），与推荐模块无代码路径关联，属 M1.2 以来已记录的时序敏感类属，非本轮引入。平台 `test_recommendation_m2a` 在通过集内。 |

新测试先写失败再实现：9 项边界测试在修复前实测全失败；历史链路 10 项随实现转绿。原 283 项断言零改动（本轮无旧测试形状变更）。

## 4. 样例快照与证据 ID（合成隔离种子，`Store(':memory:')` 实测输出）

- 记录结果：2 接受截面 × 2 通道；`{"sessionDate":"2019-01-11","decisionId":"run-2a2synthetic…-1547190000000000000","channels":{"decision":"6c3a0442d20f…","simulation":"6cd2b073e959…"}}` 与 2019-05-06 截面同理。
- 决策快照：`targets=18 / ranking=20 / events=1 / cash=0.145`；模拟快照：`events=3 / statusCounts={Filled:2, Rejected:1}`。
- 证据清单（`input_manifests`）：keys = `adapter / consumedReferences(14) / decisionAtNs / decisionId / expectationSet / extraction / kind / referenceDigests(14) / sourceRunId`；contentDigest `d1de258ac368…`。
- 查询回读：按日 2019-05-06 恰 2 行（decision+simulation）；`history_detail` items=18（rank 1..18）+ payload 内完整 20 行排名。

## 5. 回测与原件保护检查

- `git status --short --untracked-files=all`：已跟踪文件零改动（`git diff HEAD` 为空）；本轮新增/修改全部为未跟踪的 recommendation 工作区文件。未 commit/push/reset/clean。
- Quant/Market/Host/SDK 零改动；`parity.json`、`public/contract.json` 零改动；模块无新路由（probe 面不变，默认仍不注册）。
- 试点脚本 `scripts/strategy_recommendation.py` 零字节改动；`--audit` 输出逐项一致。未运行真实回测、未触发补采、未发布因子、未重启服务、未读写生产 SQLite、未复制生产 run、未装定时器。
- 撮合、交易成本、复权、日历、停牌、挂单行为未触碰；Store 已验收逻辑零改动（仅新增只读 `query_history`）。

## 6. 改动文件

```text
modules/recommendation/backend/providers/evidence.py       # 边界1/2：账本权重分类前合法性+现金单独、ranking_order（钉版方向、同分不发明规则）；
                                                           #   M2-B 提取（extract=True 同窗捕获完整排名/目标/账本/身份；verdict≠passed 剥离）
modules/recommendation/backend/adapters/ranked.py          # 新增：RankedHistoryAdapter（按证据类型；decision/simulation 分离；通用映射）
modules/recommendation/backend/history.py                  # 新增：record_run_history（仅全绿通过入库；M1 Store 全套门；幂等/冲突）+ 查询/详情
modules/recommendation/backend/store.py                    # 仅新增只读 query_history（工作区隔离按策略/原运行/日期/通道过滤）；既有逻辑零改动
tests/unit/recommendation_evidence_fixture.py              # expectations 增 rankingDirection=ascending（契约钉方向）
tests/unit/test_recommendation_evidence.py                 # +9 M2-B 边界回归（修复前实测全失败）
tests/unit/test_recommendation_m2b.py                      # 新增：全链路 10 项（提取/入库/幂等/冲突/隔离查询/replay 标记/通用性/逐期逐标的/黄金 blocked）
docs/strategy-recommendation-m2b-report.md                 # 本报告
```

## 7. 风险、待确认与下一阶段入口

- **待用户裁决**：33 件真实证据导出（方案已过技术评审，清单闭合在 `output/recommendation-m2a3/export-manifest-plan.json`）。授权后以同一链路对真实 #8 跑逐期逐标的核对（G01/G02/G03 真实形态），当前明确 blocked。
- **已知边界**：历史查询未做游标分页（`limit` 上限 500，行级分页待 M3+ 面板需求）；simulation 快照仅在账本存在订单时产生（账本无订单的接受截面只有 decision 记录，已文档化）；`execute_events` 表仍无写入方（沿用 M1 状态，模拟事件落 snapshot_events）。
- **下一阶段入口（M3）**：独立日频配方与数据门禁（G06–G08、G10），本阶段的历史链路与 replay 语义为其提供比较基准与入库底座。

## 8. 停止点

M2-B 交付完成，在此停止等待独立验收：不进入 M3、不做 UI/调度/实盘、不执行导出、不提交/推送/reset/clean。验收关注建议：①边界 9 项在修复前形态的复现（测试文件内反例构造即复现脚本）；②幂等/冲突双路径（同键重放 vs 同键异果）；③跨工作区查询隔离；④302 项中 283 项语义零变化的核对；⑤真实黄金 blocked 状态（不得以合成通过冒充）。
