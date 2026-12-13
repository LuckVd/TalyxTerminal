# 多策略荐股系统｜M1.1 缺陷修复交付报告

2026-12-12 · 依据 `docs/strategy-recommendation-implementation-v1.md` §10-M1 与 M1 独立审查意见执行 · 状态：完成，待独立审阅。本轮为 **M1.1 缺陷修复，未进入 M2**；P1–P4 扩展仍未批准，未获批准未触碰 Quant / Market。

## 1. 范围与边界声明

- 全部改动位于 `modules/recommendation/`、`tests/unit/`（推荐模块测试与 fixtures）与 `docs/`（本报告）。`git status --short` 与 M1 交付时一致：**零已跟踪文件修改**，Quant、Market、Host、SDK、原回测策略、历史输入原样。
- 未启动真实回测、未补采行情、未修改生产数据、未安装定时任务、未重启生产服务。试点只读对照复核通过（见 §5）。
- 新增文件仅 1 个测试文件 `tests/unit/test_recommendation_m11.py`；其余为本模块既有文件的修改。

## 2. 缺陷逐条整改（原因 → 修复 → 测试证据）

以下缺陷号对应审查意见编号。每条缺陷先写回归测试、在未修复代码上运行取证（§3），修复后同一测试通过。

### 2.1 P0-1 序列化/指纹/摘要三概念混用（证据丢失）

**原因**：`domain.canonical_json` 在递归中无条件剔除 `NON_SEMANTIC_KEYS`（含 `observedAt`、`publishedAt`、`runId`），而持久化（payload_json、manifest content_json、audit subject）与指纹计算共用同一函数，导致数据库里保存的历史载荷被静默删字段：`observedAt`/`publishedAt`/`sourceRunId` 等证据不可恢复。

**修复**（`modules/recommendation/backend/domain.py`）：
- `canonical_json` / `content_digest` 改为**完整**稳定序列化：键排序、UTC 整数毫秒、集合排序、NaN 拒绝，**不删任何字段**——持久化与内容摘要专用。
- 新增 `semantic_projection(value)`：仅在计算 `request_key` 时递归剔除运行级临时字段。`NON_SEMANTIC_KEYS` 收窄为 `{observedAt, receivedAt, generatedAt, tookMs, tempPath, attemptId, jobId}`——**移除了 `publishedAt` 与 `runId`**：输入版本发布时点、来源 runId 属于语义字段，按 v1 §6.3「影响可用性判定的输入时钟纳入语义指纹」保留；原生提交的随机 runId 本就不应进入指纹（requestKey 在提交前计算）。
- 新增 `snapshot_summary(payload)` 作为第三个概念——业务结果摘要（身份、判定、时钟、计数，不含行数据），发布通知（outbox）载荷使用该摘要，不再投递任意对象。

**测试证据**：`test_persistence_keeps_every_evidence_field_round_trip`（发布含全部证据字段的载荷与清单，读回逐字段相等）；`test_canonical_json_no_longer_drops_fields`；`test_request_fingerprint_excludes_only_runtime_fields`（observedAt/tookMs/attemptId/jobId 剔除，publishedAt/runId 变化改变指纹）；`test_snapshot_summary_is_the_business_summary`。

### 2.2 P0-2 暂停后仍可发布

**原因**：`set_activation` 只改激活字段，不撤销租约；`publish_snapshot` 终检仅核对 fencing token 与到期时间，不核对启用状态、生效版本、通道与取消状态；`heartbeat` 同样只看 token。

**修复**（`store.py`）：
- 新增 `_revoke_binding_leases`：对绑定名下所有持有租约的槽位 `lease_token + 1` 并清空 owner/expiry。`set_activation` 转入非 ENABLED（暂停/禁用）时在同一事务内调用；`activate_revision`（切换生效版本）也调用。
- `publish_snapshot` 最终事务内按序终检：fencing token → `_assert_revision_runnable`（启用状态、forward 槽位 revision == 绑定 active_revision、通道在修订配置中启用）→ 载荷身份 → attempt 校验（归属槽位、requestKey 一致、**未取消**、处于 `validating`）→ manifest 校验 → 幂等检查。
- `heartbeat_lease` 增加 `attempt_id` 必填参数，同一事务核对 token/到期、启用状态、生效版本、通道、attempt 取消标志。

**测试证据**：`test_pause_revokes_the_lease_and_old_lease_publish_fails`；`test_resume_after_pause_leaves_old_tokens_invalid`（恢复后旧 token 仍 `lease_stale`，新租约 token 严格更大）；`test_publish_final_transaction_rechecks_binding_channel_and_cancel_state`（取消的 attempt 拒发、禁用态拒发、未启用通道拒取租约）；`test_heartbeat_rechecks_the_binding_state_and_cancel_flag`；`test_switching_the_active_revision_revokes_leases_and_rejects_the_old_revision`。

### 2.3 P0-3 策略版本隔离

**原因**：`day_slots` 只外键到 `bindings`，不校验 `binding_revisions` 中存在该 revision——槽位可指向不存在的版本；`add_binding_revision` 直接推进 `current_revision` 作为"生效版本"，新候选自动顶替现场版本；无候选/生效之分。

**修复**：
- schema v2：`day_slots` 重建并增加复合外键 `(workspace_id, binding_id, revision) → binding_revisions`；`ensure_slot` 将完整性错误转换为 `revision_not_found`。
- `bindings` 增加 `active_revision` 列（生效版本），与 `current_revision`（最新候选）分离。新建绑定 `active_revision=NULL`；**候选版本绝不自动生效**；`set_activation(ENABLED)` 要求已设置生效版本（否则 `no_active_revision`）；新方法 `activate_revision(revision, expected_active_revision)` 以 CAS 切换生效版本并撤销现场租约。
- forward 槽位仅允许在生效版本上取租约/发布（`revision_not_active`）；候选版本仅可做 `replay/backfill`（历史时效）。历史版本与回放能力保留。
- v1 → v2 迁移：为已有行回填 `active_revision = current_revision`（保持 v1 语义，不替旧数据重新做决定）；指向不存在 revision 的旧槽位及其全部子行（attempts/manifests/snapshots/items/events/execution_events）**逐行 quarantine 到 `quarantine_v1` 表**，不静默删除。

**测试证据**：`test_slot_for_missing_revision_is_refused`；`test_new_candidate_revision_does_not_activate_itself`（current=2/active=1，候选 forward 拒取租约，候选 replay 可跑）；`test_enable_requires_an_explicit_active_revision`；`test_switching_the_active_revision_revokes_leases_and_rejects_the_old_revision`（含 CAS 失败用例）；迁移用例见 2.9。

### 2.4 P0-4 SQLite 跨线程

**原因**：`sqlite3.connect` 未设 `check_same_thread=False`，连接固定在创建线程；RLock 只串行化调用，改变不了 sqlite3 的线程约束——`asyncio.to_thread` 工作线程一旦使用主线程创建的连接即 `ProgrammingError`。模块生命周期也没有关闭路径。

**修复**：采用仓库既有模式（chart/agent/market/quant 同款）：单连接 `check_same_thread=False` + 每事务 RLock 互斥 + WAL + `busy_timeout=5000` + `synchronous=NORMAL`。全部方法保持同步、任意线程可调；异步调用方（runner、entry）一律经 `asyncio.to_thread`。生命周期：`Store` 支持上下文管理器；`close()` 幂等（PASSIVE checkpoint 后关闭），关闭后操作拒绝（`store_closed`）；`entry.start` 迁移在 to_thread 执行，失败则关闭存储再抛出。SDK 模块进程结束走 `os._exit`（无 cleanup），WAL 保证该路径落盘一致性——已在模块 docstring 与本报告如实记录，不改 SDK。

**测试证据**：`test_store_works_from_worker_threads_and_to_thread`（工作线程与 `asyncio.to_thread` 各自完成建绑定/读绑定）；`test_two_connections_race_for_one_lease`（两个独立连接 10 轮 barrier 并发抢同一槽位租约，每轮恰好一人成功，fencing token 严格递增）；`test_close_is_idempotent_and_a_closed_store_refuses_work`；`test_process_restart_recovery`。

### 2.5 P0-5 运行模式与有效性冲突

**原因**：`publish_snapshot` 的 `validity` 参数独立于载荷，二者可分叉；无 mode×validity 组合约束；replay/backfill 可以 current 入库；expired 可携带通知出站。

**修复**：`validity` 参数移除，**以载荷为唯一来源**写入数据库列；新增领域函数 `validate_combination`（并入 `validate_snapshot_payload`）：`replay/backfill ⇒ validity=historical`、`forward ⇒ current|expired`；新增 `is_live_notification`，`notify=True` 仅允许 `forward+current`，其余拒绝（`notifications_forbidden`）；`notify` 时 outbox 写入固定主题 `recommendation.published` + 存储层生成的摘要载荷。幂等重发不再重复通知。

**测试证据**：`test_replay_and_backfill_are_historical_and_never_notify`（replay+current 拒绝；replay+historical 入库且 DB 列==载荷==historical、零 outbox；replay+notify 拒绝）；`test_expired_forward_results_are_not_live_recommendations`（expired+notify 拒绝，expired 无通知）；`test_current_results_publish_and_notify_through_the_outbox`。

### 2.6 P0-6 快照与输入清单关联

**原因**：`snapshots.manifest_id` 可空、无外键，可引用不存在、他槽位、他工作区或他任务的清单。

**修复**：schema v2 重建 `snapshots`：`manifest_id NOT NULL` + 复合外键 `(workspace_id, slot_id, request_key) → input_manifests(workspace_id, slot_id, request_key)`；发布事务内再做显式校验（`manifest_required` / `manifest_not_found` / `manifest_mismatch`——校验 workspace、slot、requestKey 一致，双重保险）；新增 `get_manifest` 供读回。

**测试证据**：`test_snapshot_requires_a_real_manifest_of_the_same_slot_and_key`（无清单/不存在/他槽位三种拒绝）；`test_manifest_reference_is_workspace_scoped`（他工作区同名清单引用被拒）；`test_database_foreign_keys_reject_a_foreign_manifest`（直接 SQL 插入违反复合外键被数据库层拒绝）；迁移用例验证旧库中无清单快照被 quarantine、有清单快照保留。

### 2.7 其余必须整改项（7–14）

7. **diff_watch 数据契约**：行来源改为载荷的 `targets`（与发布后读回的快照一致）；`test_diff_watch_runs_on_published_snapshots_read_back` 用两份真实发布、读回的快照直接计算日榜差异，并与 `list_items` 表行互核。
8. **状态机收紧**：`SUCCEEDED` 仅可从 `validating` 进入；queued/checking/waiting/running 直接成功的转移全部拒绝；`UNKNOWN` 不再是终态——仅允许 `UNKNOWN→BLOCKED`（盲重试拒绝），其余去向必须经 `resolve_unknown` 携带证据（found_running→running 续查、found_completed→**validating** 重新验证后发布、found_failed/cancelled→终态、not_found→blocked+`submission_unknown` 人工对账）。测试：`test_success_is_only_reachable_from_validating`（5 状态参数化）、`test_unknown_requires_reconciliation_and_never_a_blind_retry`、domain 侧 `test_success_is_only_reachable_from_validating`、`test_waiting_states_may_return_to_checking_and_any_active_state_may_fail`。
9. **snapshotId 统一**：`publish_snapshot` 忽略调用方传入的 snapshotId，由存储层生成 uuid 并回写载荷；内容摘要覆盖"业务载荷（去除 snapshotId）"，幂等重发以此比对。测试：`test_snapshot_id_is_assigned_by_the_store`（传入 "caller-chosen-id" 被替换，DB 与载荷一致，摘要可复算）。
10. **instrumentId**：必须为非空字符串，`None`/缺失/空白/数字全部拒绝。测试：`test_instrument_id_must_be_a_nonempty_string`（4 参数化）。
11. **组合校验**：`validate_combination` 落地通道×结果×模式×时效矩阵，并区分无事件（no_event 无行无事件无 decisionId）、明确清仓（decided + targets 空 + targetCashWeight=1）、空观察集（empty 无行）、执行快照（updated 必须带执行事件）。测试：`test_valid_combinations_are_accepted`（9 组合）、`test_invalid_combinations_are_refused`（15 反例参数化）。
12. **预算校验进入实际发布路径**：`BindingConfig` 新增可选 `budget: LongOnlyEqualBudget`（kind/weightEach/cashWeight，进配置摘要）；`publish_snapshot` 在事务内从绑定修订配置读取预算规则并重新校验载荷——正权重逐个等于配置等权、**载荷真实现金权重**等于配置现金、合计为 1（容差 1e-8）。测试：`test_budget_rule_applies_in_the_publish_path`（错误等权/错误现金/缺失现金三种在真实发布路径拒绝，正确载荷通过）；`test_binding_config_carries_the_budget_rule`（摘要往返稳定）；domain 侧预算用例同步收紧。
13. **停牌证据结构**：新增 `SUSPENSION_EVIDENCE_SOURCES` 受信来源登记表（当前为**空集**——M0 缺口 A2 对应的 P3 提案未批准，Market 无公开停牌查询，故本轮不存在可确认停牌的来源）+ 结构校验（source 在登记表内、from/to 日期区间、receipt 非空）。任意非空 `evidence`（如 `{"jobId": …}`）一律 `unknown_missing`。测试：`test_suspension_needs_a_trusted_structured_source`（未登记来源拒绝、登记后结构完整才确认、结构不全拒绝）。
14. **Provider 协议与真实 SDK 对齐**：生成的模块客户端全部为 `async def`（已核对 `modules/quant/public/python/client.py`），`QuantPort`/`MarketPort` 协议方法全部改异步；`Clock.today` 异步（日历是 SDK 调用），`now_ms` 保持同步纯读。store 保持同步并在文档中约定经 `asyncio.to_thread` 调用，事件循环零阻塞数据库操作。测试：`test_provider_protocols_are_async_like_the_real_sdk`、`test_store_calls_are_synchronous_offloads`。

### 2.9 数据库迁移与旧数据保护（schema v1 → v2）

- 迁移执行器改为**每版本独立事务**：失败版本只回滚自身，已应用版本保留，可重试；外键仅在迁移事务周围关闭（SQLite 官方重建流程），结束后 `PRAGMA foreign_key_check` 复核，违例即失败（`migration_fk_violation`）。
- v2 内容：`quarantine_v1` 归档表；`bindings.active_revision` 回填；`day_slots` 重建（复合外键→binding_revisions，AUTOINCREMENT 序列保持单调）；无清单快照 quarantine；`snapshots` 重建（manifest_id NOT NULL + 复合外键）；迁移审计写入 audit_log。
- 测试：`test_migration_to_v2_preserves_data_and_quarantines_orphans`（真实 v1 库：可追溯的 s-good 快照与清单保留，孤儿槽位/attempt/无清单快照及其子行逐行进入 quarantine_v1，新外键由数据库层拒绝坏行，active_revision 回填=1，迁移后新插入 slot_id 不与旧行冲突）；`test_failed_migration_rolls_back_and_stays_retryable`（注入中途失败的 v2：表未残留、版本停在 1、库可继续迁移）。

## 3. 修复前失败证据（基线对照）

回归测试文件 `tests/unit/test_recommendation_m11.py` **先于修复编写**，并在未修复的 M1 代码上运行取证。为取得准确基线，将本轮修改前的模块四文件（domain/store/entry/providers，与 M1 交付版一致）放入隔离副本运行同一测试文件：

| 运行 | 结果 |
|---|---|
| 修复前（隔离副本，M1 原版模块 + 同一测试文件） | **57 项中 55 项失败，2 项通过** |
| 修复后（本轮代码） | **57 项全部通过** |

修复前通过的 2 项：`test_store_calls_are_synchronous_offloads`（同步契约守卫，两侧都应为真）；`test_instrument_id_must_be_a_nonempty_string[]`（空串参数——M1 原代码恰好也拒绝空串；其余 `None`/空白/数字 3 个参数修复前均通过校验，即缺陷本身）。每一项失败的直接原因与对应缺陷一致（例如：持久化读回缺 `observedAt`/`publishedAt`；暂停后旧租约发布成功；不存在的 revision 建槽成功；旧代码 `queued→succeeded` 合法；旧 Provider 协议为同步函数；`MIGRATIONS` 无版本 2 等）。

## 4. 测试覆盖对照（任务要求的 14 类场景）

| 要求场景 | 测试 |
|---|---|
| 完整历史证据保存及读回 | `test_persistence_keeps_every_evidence_field_round_trip` + `get_snapshot`/`get_manifest` 读回 |
| 输入发布时间变化导致指纹变化 | `test_request_fingerprint_excludes_only_runtime_fields` |
| 暂停后旧租约发布失败 | `test_pause_revokes_the_lease_and_old_lease_publish_fails` |
| 暂停后恢复旧 token 仍失效 | `test_resume_after_pause_leaves_old_tokens_invalid` |
| 新候选版本不自动生效 | `test_new_candidate_revision_does_not_activate_itself`、`test_enable_requires_an_explicit_active_revision` |
| 不存在的 revision 拒绝 | `test_slot_for_missing_revision_is_refused`（数据库外键+领域码） |
| 数据库跨线程调用 | `test_store_works_from_worker_threads_and_to_thread` |
| 多连接并发获取租约 | `test_two_connections_race_for_one_lease`（10 轮，每轮唯一赢家） |
| 历史回放禁止通知 | `test_replay_and_backfill_are_historical_and_never_notify`、`test_expired_forward_results_are_not_live_recommendations` |
| 输入清单不存在及跨域引用 | `test_snapshot_requires_a_real_manifest_of_the_same_slot_and_key`、`test_manifest_reference_is_workspace_scoped`、`test_database_foreign_keys_reject_a_foreign_manifest` |
| 已发布快照直接日榜差异计算 | `test_diff_watch_runs_on_published_snapshots_read_back` |
| 状态机非法跳转 | `test_success_is_only_reachable_from_validating`（5 参数）+ domain `test_illegal_transitions_are_refused` |
| 模拟进程重启恢复 | `test_process_restart_recovery`（close→重开→数据/证据完好→租约接管 token 递增） |
| 数据库迁移及异常回滚 | `test_migration_to_v2_preserves_data_and_quarantines_orphans`、`test_failed_migration_rolls_back_and_stays_retryable` |

真实 Store 往返测试贯穿全部用例（真实 SQLite 文件、迁移、事务、租约、发布、读回），非纯函数测试。

## 5. 检查命令与实际结果

（仓库根，Linux，`.venv/bin/python`；下表为修复完成后实际运行结果）

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -B -m pytest -q tests/unit/test_recommendation_m11.py tests/unit/test_recommendation_store.py tests/unit/test_recommendation_domain.py` | **99 passed**（57+11+31） |
| `.venv/bin/python -B -m pytest -q tests/governance` | **47 passed** |
| `.venv/bin/python -B -m pytest -q tests/unit/test_strategy_recommendation.py tests/governance/test_boundaries.py` | **8 passed**（试点保护对照） |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`——与 G01 基线一致 |
| `.venv/bin/python -B -m ruff check modules/recommendation/ tests/unit/test_recommendation_*.py tests/unit/recommendation_fakes.py` | **All checks passed** |
| `.venv/bin/python -B -m ruff check .` | 1 error——**与 M1 基线同一处既有失败**：`scripts/market_daily_update.py:169 B904`（本轮未触碰该文件） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0**（模块无公共动作，契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation` | **0/0/0**（recommendation 归零） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --strict` | **exit 0**（quant/market 在 M1 报告中记录的 2 处基线项在本轮环境中已不复现，recommendation 保持归零） |
| 全量回归 `.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'` | 2282 passed / 22 failed / 432 skipped / 40 errors（passed/skipped 由进度点逐字符统计，failed/errors 为 pytest 逐名列出；pytest 退出码 1）——见 §6 基线对照 |
| 失败集同类复跑（22 个失败用例单独复跑） | 22/22 仍失败，根因为 §6 所述 shell 环境伪影（agent 模块因 `no_proxy` 启动失败连锁） |

## 6. 全量回归与基线对照

M1 报告记录的全量基线（同一环境，`.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'` 首跑）：2265 passed / 22 failed / 435 skipped / 40 errors；M1 对失败集复跑后将 13 项归因为环境既有（`no_proxy` 含 `[::1]` → httpx `InvalidURL`、uv 未安装、Windows-only `ctypes.WinDLL`、PAC 代理、多进程关闭/重启时序、并发 toasts 时序）。

本轮（修复完成后，同一命令、同一环境首跑，输出存档于运行记录）：

| 指标 | M1 基线首跑 | 本轮首跑 |
|---|---|---|
| failed | 22 | **22** |
| errors（收集错误） | 40 | **40**（全部为 `httpx.InvalidURL`，与 M1 记录的 `no_proxy` 伪影一致，无一例外） |
| passed | 2265 | 2282 |
| skipped | 435 | 432 |

- 本轮 22 个 failed 全部位于 `tests/platform/*` 与 market/quant/third_party 环境类测试，**无一条属于推荐模块**；推荐模块 99 项全部通过。
- M1 报告仅逐一列名了复跑后仍失败的 13 项（first-run 22 项未逐名列出），因此逐名对比覆盖这 13 项：13 项全部仍在本轮 22 项清单中且同因（uv ×4、`ctypes.WinDLL` 类 ×4、PAC ×1、workspaces 多进程时序 ×3、block1 并发 toasts ×1）；本轮 workspaces 共 4 项（M1 记录 3 项），差 1 项，同属其注明的"多进程关闭/重启时序"类。
- **同类复跑对照（like-for-like，本轮实际执行）**：对 22 个失败用例单独复跑，22/22 仍失败，且复跑日志给出了统一的根因证据——平台测试 harness 拉起整个应用时 `agent` 模块启动失败：`modules/agent/backend/providers/runtime.py → langchain_ollama → ollama.Client() → httpx` 解析 shell 环境变量 `no_proxy` 中的 `[::1]` 报 `httpx.InvalidURL: Invalid port: ':1]'`，harness 输出 `Modules not ready: {'agent': ('failed', …)}`，随后所有依赖完整应用启动的平台集成用例连锁失败；其余失败为 uv 未安装（third_party/proxy_transports）、Windows-only `ctypes.WinDLL`（quant_dl/market_read_benchmark/block1 activity）、PAC 代理环境（market_network）。40 个收集错误 100% 同为 `httpx.InvalidURL`。该环境伪影与 M0/M1 报告及本机知识库记载一致，属 shell 环境问题，与推荐模块改动无因果关系——此判断依据上列复跑证据与完整根因链，非默认归类。
- passed/skipped 总数的漂移来自：本轮新增 57+1 项推荐测试、以及收集错误文件集合的逐轮漂移（收集失败的文件不产生进度计数）；failed/errors 两个直接可比指标完全一致（22/40）。

## 7. 遗留事项与下阶段入口

1. **A1（M2 首项）**：materials 物料引用的契约内可用性实测未做（M2 范围）；本轮未触碰 Quant。
2. **A2**：停牌无一等公开证据——本轮按"登记表空集 + `unknown_missing` 阻断"策略落地，结构化校验就绪，待 P3 批准后填入来源即可确认停牌；未批准前不允许任何 confirmed_suspended。
3. **A3**：#1 撮合前决策证据缺失，属 M2/M5；本轮未动。
4. **验证门禁**：M1.1 的 `activate_revision` 是显式人工/流程动作；"已验证才能生效"的证据门禁（历史对照 parity=passed 等）随 M2 的 validate 流程落地，届时 `activate_revision` 应要求验证证据引用。
5. **SDK 生命周期**：模块进程由 SDK 以 `os._exit` 结束，无 on_stop 钩子；本模块关闭路径（close/上下文管理器/WAL 崩溃一致性）已就绪，不改 SDK。若未来 SDK 提供停止钩子，可挂接优雅关闭。
6. **notify 消费方**：outbox 已按固定主题写入存储层生成的摘要载荷；实际通知投递属 P1/M7，本轮只保证"历史回放/补算/过期零通知"。

## 8. 改动文件清单

```text
modules/recommendation/backend/domain.py        # 重写：三概念拆分、状态机、组合校验、instrumentId、停牌证据、预算
modules/recommendation/backend/store.py         # 重写：schema v2、复合外键、版本隔离、租约撤销、发布终检、线程模型、迁移器
modules/recommendation/backend/entry.py         # to_thread 迁移 + 失败关闭 + 生命周期说明
modules/recommendation/backend/providers/__init__.py  # 异步协议对齐真实 SDK
tests/unit/test_recommendation_m11.py           # 新增：57 项回归（按缺陷编号组织，修复前 55/57 失败）
tests/unit/test_recommendation_store.py         # 更新至新发布契约（保留原覆盖意图）
tests/unit/test_recommendation_domain.py        # 更新：预算现金权重、diff targets 契约、UNKNOWN 语义、停牌证据
tests/unit/recommendation_fakes.py              # 新增公共助手（激活两步、validating attempt 行走）
docs/strategy-recommendation-m11-report.md      # 本报告（新增）
```

修改：无已跟踪文件。Quant、Market、Host、SDK、试点脚本与测试、历史输入：零改动。
