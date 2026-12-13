# 多策略荐股系统｜M2-B.1 专项整改报告

2026-12-13 · 依据独立验收的七项发现（P0×3、P1×3、验收流程）逐项整改 · 状态：完成，**停止等待独立验收**。本轮不进入 M3、不做 UI/调度/实盘、不执行 33 件导出、不复制生产 run、不读取生产私有 SQLite、不触发行情补采/回测/发布/重启/调度、未提交/推送/reset/clean。真实 #8 黄金链路在未获明确授权前保持 **blocked**，本轮对真实原件的使用仍只有试点 `--audit` 工具级只读对照（输出与基线逐项一致）。

规定验收命令全部通过：**328 passed**（上一轮 302 项语义全部保持 + 本轮 26 项新增回归，其中反例 18 项**先在修复前跑出失败**：16 failed / 2 passed，修复后全绿）、契约零变化（`--check` exit 0）、i18n strict 通过、ruff 通过、试点 `--audit` 与基线一致（96 / 1,920 / 2019-01-11 / 2026-12-01）、全量平台集成 83 passed / 14 failed / 8 skipped / 1 deselected（14 个失败与 M2-A.2/M2-A.3 基线逐名同类，无 recommendation 命中；`test_recommendation_m2a` 在通过集内；deselected 为规定命令排除的 `@pytest.mark.timing` 吞吐项）。

## 0. 结论摘要

三条 P0 按同一原则整改：**把信任收回到可以被证据支撑的最小面上**。来源真实性方面，入库门不再接受任何人工构造的 `materials`/`ownership` 字典——录制器只接受一个 source 协议，正式实现串联 M2-A 公开 `list_runs` 归属证明（`scope=workspace`、选中对象、`state=completed`、逐页到尾）与公开 `read_run_materials`，绑定修订配置一律从 Store 读回，workspace、对象、原运行、请求运行、物料运行、期望集、冻结摘要与适配器身份逐项交叉核对；五个反例全部在写入前拒绝。现金权重方面，在确认的「多头等权、剩余现金预算」契约下，正目标完整验证后以 `math.fsum` 高精度推导剩余现金：CASH 存在时独立交叉核对（`explicit`），不存在时仍正确推导（`derived`），来源随记录入快照与证据清单；20×4.75% 推导得 5%，无硬编码、不外溢到非契约类策略，Store 预算门禁原样保留并有专项回归。模拟证据方面，每个接受截面的 orders/unfilled/actual/count 逐项严格解析：合法整数且等于实际订单数、必需字段与数值有限性、状态与成交数量逐单核验；损坏、缺失、合法空列表是三个不同的稳定拒绝码，合法零订单不与损坏证据混淆，错误一律结构化拒绝、绝不静默转空数组。

两条 P1 历史完整性发现用**原子提交**整改：一次录制的全部截面 × 通道在同一事务内走完 M1 全套门（槽位→围栏租约→attempt 状态机→封存清单→围栏发布），任何一处拒绝或进程级中断整体回滚——未完成批次不再以任何形式成为可查询历史；重试幂等、已有历史保护、租约释放、多通道一致性各有专项回归，M1 forward 路径与围栏机制零改动。查询过滤的 `outcome` 条件移入 SQL、先于 LIMIT 生效，排序补齐稳定尾键；执行事实方面，账本能证明的 side/qty/filled/price/status/reason 与事后持仓 actual 逐字保留，真实执行时间无法从已授权证据确定时显式标注未知（`orderAt=null/orderAtKnown=false` + `executionTimes` 块），decisionAt 不再充当 orderAt/fillAt；拒单样例补齐「目标保留、拒单、成交为 0、事后持仓为 0」四项独立事实核验。

## 1. P0-一：历史入库来源真实性（五个反例全部拒绝）

**修复前（实测）**：五个反例均返回 `passed` 且写入 4 条快照——录制器只看 `ownership.get("verified")` 真值，`materials` 与 `ownership` 都由调用方直接传入（本轮 18 个反例回归的修复前运行：16 failed，覆盖以下全部场景）。

**修复后**：`record_run_history` 的签名中 **`materials` 与 `ownership` 参数被删除**。证据只能经 `RunEvidenceSource` 协议进入：`collect(object_id, run_id)` 返回同一可信工作区下「归属证明 + 物料」。正式实现 `providers/run_source.py::QuantEvidenceSource` 串联 M2-A 公开动作（`quant.list_runs` 逐页归属证明 → `quant.read_run_materials`）；证明失败时**不读任何物料**（专项测试断言 read 调用次数为 0）。合成测试注入走同一协议（`SyntheticRunSource`，按同样的逐页证明形状工作）——注入能力保留，正式绕过路径不存在。

录制门在写入任何一行之前依次核对（每步失败即 `evidence_not_verified` 拒绝，details 携带 stage 与具体码，快照/槽位/attempt 全部为零）：

| 核对 | 实现 | 反例覆盖 |
|---|---|---|
| 可信上下文一致 | source 的 workspace 必须等于录制 workspace | `workspace_context_mismatch` 专项测试 |
| 绑定修订配置从 Store 读回 | `stored_revision_config`：`get_revision_config` + 存储 digest 与内容互证 | 反例 5 的配置侧（传入配置不再存在，无信任问题） |
| 适配器种类/版本/通道 | `assert_adapter_supported`：kind+version 必须等于 ranked adapter 本尊，通道 ⊆ decision/simulation | 专项测试（TIMING、version=2、watch 三路拒绝） |
| 归属证明结构性核对 | `validated_ownership_proof`：`verified=true` 且 objectId/runId/**runWorkspaceId**/scope/stateFilter/pages 逐字段等于本录制的身份 | 反例 1/2/3/4（错配字段与 `{"verified": true}` 裸证明 → `ownership_proof_incomplete`） |
| 物料与请求运行一致 | `assert_source_identity`：materials.runId == 请求 runId，绑定 baseline_run_id == 请求 runId | 反例 5 的运行侧（`baseline_run_mismatch`） |
| 期望集身份 | 消费者既有 `run_expectation` 检查（registered run 绑定）+ 完整性门槛（不完整集封顶 degraded） | pilot8 拒绝合成 run 的既有回归保持原断言 |
| 冻结配置摘要 | `assert_frozen_config`（验证通过后运行）：binding paramsDigest 必须等于期望集 paramsDigest；signalPins 的 versionId 在位时必须命中 | 专项检查（pilot8 场景仍以消费者自身的 `run_identity_mismatch` 系列码拒绝，旧断言逐字保持） |
| 验证全绿 | verdict 必须 `passed`（任何 failed 检查→拒绝；`failedCodes` 随拒绝返回） | 既有篡改反例保持 |

来源拒绝发生在任何 Store 调用之前，回归测试断言 `query_history` 与 `day_slots`/`attempts`/`snapshots` 计数全为零。

## 2. P0-二：真实现金权重兼容性

试点脚本（`scripts/strategy_recommendation.py` 166–179 行）的现金语义是 `targetCashWeight = 1 − Σ正目标权重`（`fsum`），原生 Quant 账本不无条件补 CASH 行。修复前 `extraction.targetCashWeight` 直接取 `targets["CASH"]`，无 CASH 即 `None`，入库撞上 `weight_budget_mismatch`。

修复后的契约路径（`consume_materials(…, cash_contract=…)`)：

- **契约门**：`cash_contract` 只来自绑定修订自身的 `budget` 配置（`kind=long_only_equal`）。非该契约类策略不触发任何推导——现金仍是账本的显式事实（有则核验、无则不造）。
- **高精度推导**：每截面正目标（排名行、已通过 `targets_structure`/`targets_top_n`/`targets_ledger_agree` 全部核验）以 `math.fsum` 求和，`derived = 1 − fsum(正权重)`。
- **CASH 存在 → 独立交叉核对**：显式行必须是有限数值且等于推导值（容差 1e-6），否则 `ledger_cash_mismatch` 整体拒绝；通过后记 `cashSource="explicit"`。
- **CASH 不存在 → 正确推导**：`cashSource="derived"`，推导值进入载荷；Store 预算门（payload 现金必须等于配置 cashWeight，容差 1e-8）原样执行——专项测试证明配置不符仍在发布门拒绝并整体回滚（门禁未被弱化）。
- **来源入档**：`cashSource` 同时进入截面提取件、决策载荷与封存证据清单（`extraction.cashSource`）。
- **不硬编码**：适配器与消费者源码无任何 #8 数值常量（既有通用性测试保持并扩展到新事实字段）。

新增用例：无 CASH 正例（18 目标运行时剔除 CASH → derived 0.145 通过）、20 目标 #8 语义合成用例（20×4.75% → derived 0.05，正目标 40 行、两截面、显式零目标为空）、显式 CASH 正例（20 目标 → explicit 0.05）、错误 CASH 反例（CASH=0.30 → `ledger_cash_mismatch` 拒绝、零写入）。

## 3. P0-三：模拟执行证据完整性

新增内容检查 `execution_evidence`，对每个接受截面逐项核验（`_section_execution_problem`，固定优先级、每码独立）：

| 证据 | 要求 | 稳定码 |
|---|---|---|
| orders | 合法 JSON 且为列表；缺失/损坏/形状错三分 | `execution_orders_missing` / `execution_orders_corrupt` / `execution_orders_shape` |
| count | 严格整数（布尔拒收）且 == len(orders) | `execution_count_missing` / `execution_count_not_integer` / `execution_count_mismatch` |
| 单笔订单 | 必有非空 name/status；filled 有限且 ≥0；reason/side（在位时）为字符串；quantity/price（在位时）有限 | `execution_order_invalid` |
| unfilled | 合法列表，每项有 name（reason 可空） | `execution_unfilled_missing/_corrupt/_shape/_invalid` |
| actual | 合法对象，每值为有限非负数 | `execution_actual_missing/_corrupt/_shape/_invalid` |

损坏 JSON、count=999、null 列三类反例均结构化拒绝且零写入；合法空列表 + count=0 的截面作为「零订单事实」通过（与损坏证据不同码、不同命运）；`_example_checks` 与提取件同步改用严格解析——损坏证据不再触发消费者兜底异常，也绝不静默变成空数组（此前 `_json_list` 的静默兜底已删除）。

## 4. P1-四：历史批次完整性（原子提交）

新增 `Store.publish_history_batch`：一次录制的全部 entry（截面×通道）在**同一事务**内逐项走完与单笔发布完全相同的门（payload 校验→含预算规则→payload/槽位身份→`_assert_revision_runnable` 显式验证授权→围栏租约（占用检查、token 递增）→attempt QUEUED→CHECKING→RUNNING(run_id)→VALIDATING 状态机→封存清单（digest/semantic 幂等复用与 `nondeterministic` 冲突）→快照发布（request key + result digest 幂等）→释放租约）。

- **中途失败**：任一 entry 的任一门拒绝 → 整批回滚，零快照/零槽位/零 attempt（专项测试：第二截面槽位被他方持租 → 第一截面已建通道一并回滚）。
- **进程异常恢复**：事务内任何异常（含 KeyboardInterrupt，模拟进程中断）同样整体回滚——SQLite 未提交事务的回滚语义即崩溃恢复语义（专项测试逐表计数为零、无租约残留）。
- **重试幂等**：故障解除后重试完整发布，再次重放复用原件（revisionNo 恒为 1）。
- **已有历史保护**：已完成的批次在随后失败的批次之后逐 snapshotId 不变。
- **多通道一致性**：同截面的 decision+simulation 同事务提交，要么都有要么都没有（由回滚断言覆盖）。
- **租约释放**：失败批次不留 `history-replay` 租约；他方租约原样不动；每次失败后写一条独立事务的 `history_batch_failed` 审计（审计失败不遮蔽原错误）。
- **M1 围栏不受损**：`publish_snapshot` 及全部既有方法零改动；批量门是同一批私有门函数在共享连接上的复用（`_assert_revision_runnable`、`_assert_payload_matches_slot`、`_finish_attempt`、`_audit` 原样调用），forward 路径、激活/验证门、心跳/撤销逻辑未触碰。

## 5. P1-五：查询过滤

`query_history` 的 `outcome` 过滤移入 SQL（`json_extract(payload_json,'$.outcome')`），与其他过滤一起**先于 LIMIT** 生效；排序补齐为 `session_date, channel, revision_no, published_at_ms, snapshot_id`（完全确定）。专项测试覆盖 `outcome+limit`、`outcome+channel+limit`、`run_id+outcome+limit` 组合与三次重复调用的稳定性（此前 `outcome="updated"` 全量 2 条、`limit=1` 错误返回 0 条，现返回恰 1 条且等于全量首行）。

## 6. P1-六：模拟执行事实

- **保留原账本能证明的事实**：订单事实键（`ORDER_FACT_KEYS = name/status/filled/reason/side/quantity/price`）在账本携带时逐字保留——进入提取件、模拟载荷（`simulation.orders`）与逐单事件 payload；账本没有的字段不发明。
- **事后持仓**：账本 `actual` 列严格解析为 `simulation.actualWeights` 随模拟快照入库（拒单样例中断言 halted 不在持仓中、两笔成交持仓在场）。
- **时间不编造**：事件 payload 显式携带 `orderAt: null, orderAtKnown: false, timeAnchor: "ledger_row_instant"`，载荷级 `executionTimes = {orderAt: "unknown", fillAt: "unknown", evidence: "ledger_row_instant_only", note}`——快照事件 `tsMs` 仅是账本行的记录时刻锚点，不再被读作真实 orderAt/fillAt。关于「通过已有公开报表关联」：本轮证据形态下账本订单不携带可与 Orders 报表精确联接的订单号（无 client_order_id），按「状态+标的」启发式联接属于规则禁止的发明，故本轮选择显式未知并记录该边界；待授权证据形态携带可联接键时再启用报表关联。
- **拒单样例**：目标保留（halted 目标权重 4.75%、rank 17）、拒单 1 笔、成交为 0（filled=0.0）、事后持仓为 0（actual 无 halted）——四项独立事实核验在一个专项回归中。

## 7. 验收流程执行情况

- **先失败后修复**：18 项反例回归先写、先在修复前代码上运行（16 failed / 2 passed，失败清单逐名对应上表场景；2 个 passed 为「错误 CASH 拒绝」与「已完成批次保护」——属已正确行为，作为补充覆盖保留），再实现转绿。
- **302 项语义保持**：`328 = 302 + 26`。旧测试零删除、断言零弱化；`test_recommendation_m2b.py` 与 fixture 仅做机制迁移（录制 helper 改传 source、绑定配置携带真实 params digest、fixture 增加 20 目标/无 CASH/事后持仓参数化），每条断言语义不变；`test_recommendation_evidence.py` 全部 81 项原样通过。
- **复跑结果**（本轮全部真实运行）：

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **328 passed**（302 全保持 + 26 新增） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0（无公共契约变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | 2 texts; 0 untranslated; 0 dynamic; zh-CN 0 missing, 0 unused |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144… --audit` | `96 / 1,920 / 2019-01-11T15:00+08 / 2026-12-01T15:00+08`，与基线逐项一致 |
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/platform -q -m 'not timing' -o addopts=''` | 83 passed / 14 failed / 8 skipped / 1 deselected：14 个失败与 M2-A.2 基线记录的既有类属逐名同名（`test_third_party`×2、`test_workspaces`×4、`test_ai`、`test_http`、`test_quant`×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`、`test_recorded_changes::test_chart_restores…`），无新增类属、无 recommendation 命中；`test_recommendation_m2a` 单独复跑 2 passed |

- **真实 #8 黄金链路**：仍明确 blocked。未执行 33 件导出、未复制生产 run、未读取生产私有 SQLite；pilot8 注册期望集在入库门拒绝合成 run 的回归原样通过（合成通过不冒充真实黄金）。
- **保护性检查**：`git status --short` 无任何已跟踪文件改动（`git diff HEAD` 为空）；Quant/Market/Host/SDK、原策略、原绑定、原始报表、历史运行零改动；试点脚本零字节改动；未 commit/push/reset/clean。

## 8. 改动文件

```text
modules/recommendation/backend/providers/evidence.py       # 现金契约推导（fsum/explicit/derived/cashSource）、
                                                           #   execution_evidence 严格解析（损坏/缺失/空三码）、
                                                           #   提取件执行事实（orders 事实键/actualWeights/executionTimes）、
                                                           #   example 检查防崩、账本投影补 actual 列
modules/recommendation/backend/adapters/ranked.py          # cashSource、actualWeights/executionTimes 入载荷；
                                                           #   逐单事件保留 side/qty/filled/price/status/reason +
                                                           #   orderAt 显式未知（timeAnchor=ledger_row_instant）
modules/recommendation/backend/history.py                  # 录制门重写：RunEvidenceSource 协议（materials/ownership
                                                           #   参数删除）、Store 读回修订配置、适配器/证明/身份链/
                                                           #   冻结摘要逐项核对、原子批量发布、失败审计、查询/详情
modules/recommendation/backend/store.py                    # 新增 publish_history_batch（单事务全套门）+ audit_event；
                                                           #   query_history：outcome 过滤入 SQL 先于 LIMIT + 稳定排序。
                                                           #   既有方法零改动（publish_snapshot 等 M1 逻辑原样）
modules/recommendation/backend/providers/run_source.py     # 新增：正式 QuantEvidenceSource（list_runs 证明 →
                                                           #   read_run_materials，证明失败不读物料）
tests/unit/recommendation_evidence_fixture.py              # positive_targets/ledger_cash 参数化（20 目标、无 CASH）、
                                                           #   账本补事后持仓 actual、params 反映实际投资比例
tests/unit/recommendation_fakes.py                         # 新增 SyntheticRunSource（与正式 source 同协议的合成注入，
                                                           #   含 tamper 钩子复现伪造证明反例）
tests/unit/test_recommendation_m2b1.py                     # 新增 26 项 M2-B.1 回归（16+2 反例先红 + 正例/门禁/
                                                           #   原子性/幂等/中断恢复/查询/事实/正式 source 链）
tests/unit/test_recommendation_m2b.py                      # 机制迁移至 source API（断言语义不变）
docs/strategy-recommendation-m2b1-report.md                # 本报告
```

## 9. 边界与风险

- **正式服务接线**：`QuantEvidenceSource` 即正式链路的 source 实现；本阶段模块仍无新增公共路由（与 M2-B 一致），录制服务的运行面（M3+ 的日榜/调度入口）未开——开箱即无任何录制路径被自动触发。
- **报表关联边界**：订单真实时间在当前授权证据形态下显式未知（§6）；引入可联接键属后续授权证据形态的增量，不回填本轮记录。
- **批次审计粒度**：失败批次仅留一条 `history_batch_failed` 审计（原子回滚后 attempts/清单不存在）；逐 attempt 级审计仍属 forward 路径语义，未混用。
- **下一阶段入口（M3）**：日频配方与数据门禁（G06–G08、G10）；本轮的来源链、现金契约与原子批次为其实施底座。

## 10. 停止点

M2-B.1 专项整改完成，在此停止等待独立验收：不进入 M3、不做 UI/调度/实盘、不执行导出、不提交/推送/reset/clean。验收关注建议：①五个来源反例在修复前形态的复现（伪造 proof 的注入点在 `SyntheticRunSource(tamper=…)`，即攻击者可构造的最宽路径）；②无 CASH 与错误 CASH 的两条现金路径 + Store 预算门禁回滚；③orders 损坏/count 谎报/null 列三码区分与合法零订单通路；④中断恢复测试（KeyboardInterrupt 路径）与租约零残留；⑤328 项中 302 项语义零变化核对；⑥真实黄金 blocked 状态不被合成通过冒充。
