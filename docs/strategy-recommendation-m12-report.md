# 多策略荐股系统｜M1.2 专项整改交付报告

2026-12-12 · 依据 `docs/strategy-recommendation-implementation-v1.md` §10-M1 与 M1.1 之后的独立 SQLite 验证意见执行 · 状态：完成，待独立审阅。本轮为 **M1.2 专项整改，不进入 M2**；P1–P4 扩展仍未批准。未启动真实回测、未补采行情、未修改生产数据库、未重启生产服务、未安装定时器、未发布因子。

## 1. 范围与边界声明

- 全部改动位于 `modules/recommendation/backend/domain.py`、`modules/recommendation/backend/store.py`、`tests/unit/`（新增 `test_recommendation_m12.py`，更新 `test_recommendation_m11.py`、`test_recommendation_store.py`、`test_recommendation_domain.py`、`recommendation_fakes.py`）与 `docs/`（本报告）。`git status --short`：**零已跟踪文件修改**，Quant、Market、Host、SDK、原回测策略、历史输入、试点脚本原样。
- `entry.py`、`providers/`、模块 manifest、公开契约、locales 本轮零改动（契约检查 exit 0，见 §4）。
- 领域载荷契约不变：`schemaVersion` 仍为 2；变化的是**存储 schema 版本（1→2 修复，新增 3）**与存储层行为，二者是不同概念。

## 2. 每项缺陷的根因与修复

### 2.1 P0-A 迁移错绑历史数据（任务一，10 项要求逐条对应）

**根因**：`_migrate_v2` 按 SQLite 官方流程重建 `day_slots` 时，`INSERT … SELECT` 未复制 `slot_id`，AUTOINCREMENT 按插入顺序重新编号；而 `attempts`、`input_manifests`、`snapshots` 未重建，仍持有旧 `slot_id`——槽位被整体平移一位后，原属 12-02 的 attempt/manifest/snapshot 全部错绑到 12-03 的槽位行。复合外键只要求"被引用行存在"，对错绑不设防；且 `foreign_key_check` 在**事务提交之后**才运行，出现 `migration_fk_violation` 时 `schema_version=2` 已经提交——两个复现场景同源。

**修复**（`store.py`，对应任务清单编号）：

1. **显式保留原始 slot_id**：重建 `INSERT` 列清单首列加入 `slot_id`（snapshots 重建本就逐列复制，无此问题）。
2. **保留 sqlite_sequence 历史上限**：迁移开始、任何删除之前记录旧表 `sqlite_sequence.seq` 与 `MAX(slot_id)`，作为 `_fix_sequence(…, floor=…)` 的下限——被 quarantine 的槽位 id 同样退休，永不再发。
3. **完整性检查在事务提交之前**：迁移执行器对每个版本在**同一事务内**、写版本号之前运行 `PRAGMA foreign_key_check`。
4. **失败回滚迁移与版本号**：违例即抛 `migration_fk_violation`（含违例行样本），事务整体回滚，schema_version 停留原值，库保持原样、可重试。
5. **关联身份保持不变**：重建前后各捕获一次 `slot_id → (binding, revision, market, session_date, channel, mode)` 映射并比对，任何差异抛 `migration_identity_changed`（防回归绊线）；子表靠 slot_id 原样复制保持父行身份，迁移测试逐条断言 attempt/snapshot 的业务日期与槽位行一致。
6. **悬空引用**：quarantine 之后清空 `day_slots.success_snapshot_id` 与 `snapshots.previous_snapshot_id` 中指向已隔离快照的指针（指针的修复是清空，不是猜测新目标），修复计数写入 migrate_v2 审计。
7. **manifest_id 非空但不存在或错绑**：逐快照核验引用——manifest 行不存在（`MISSING_MANIFEST_REASON`）或 manifest 的 slot/requestKey 与快照不一致（`MISBOUND_MANIFEST_REASON`）、以及载荷无法证明自身槽位身份（`IDENTITY_REASON`）的快照连同子行逐行 quarantine（数据保留，不猜测、不删除）；manifest 行本身保留。
8. **首行/中间行/末行隔离与主键不连续**：`test_migration_preserves_slot_ids_and_child_binding` 以 first/middle/last/spread 四种隔离位置参数化——存活槽位 id 与会话日映射逐格相等（id 不连续原样保留）、12-02 的 attempt 仍挂在 12-02 行（审查者复现）、历史最大 id 之后才发新 id、序列值 ≥ 历史最大。
9. **数据库级外键约束**：snapshots 的复合外键 `(workspace_id, slot_id, request_key) → input_manifests` 保留（M1.1 v2 引入），并由迁移内 `foreign_key_check` 保证任何迁移后的库真正受其约束；数据库层拒绝坏行的既有测试继续通过。
10. **已升级到旧版 v2 的库**：新增 **schema v3** 迁移。v3 逐快照核验"载荷身份 ↔ 槽位行"与"manifest 引用 ↔ 本槽位本请求"；发现**可证明的错绑**即抛 `migration_corruption`（附最多 20 条问题样本）——`migrate()` 失败、版本停在 2、**零行变更**：阻断并报告，不猜测修复，不删除原数据。自洽的 v2 库正常升到 v3（新增验证门禁列、清悬空指针、恢复序列下限，全部入审计）。

### 2.2 P0-B 预算校验作用范围（任务二，8 项要求逐条对应）

**根因**：`validate_snapshot_payload` 对任何传入 `budget_rule` 的载荷一律执行等权预算检查，`publish_snapshot` 又无条件传入绑定预算；`watch` 榜（只有排名与分值）和 `decision + no_event`（无目标无现金）都没有 `targetCashWeight`，正常业务发布被 `weight_budget_mismatch` 拒绝。

**修复**（`domain.py` 领域函数内收窄作用域，store 发布路径沿用同一函数，单一执行点）：

1. 预算只对 `channel=decision` 且 `outcome=decided` 且携带真实目标行的组合执行。
2. `watch` 不要求目标仓位与现金比例（ranks+scores only 通过，且载荷不虚构 `targetCashWeight`，测试断言字段不存在）。
3. `no_event`、`skipped`、`empty`、`simulation` 不被建仓预算规则阻断（域矩阵测试 5 类组合逐一通过）。
4. 明确清仓（decided、targets=[]、targetCashWeight=1）按清仓规则单独处理：组合校验要求全额现金，预算放行；"部分清仓"仍以 `invalid_combination` 拒绝。
5. 不给每日观察榜虚构目标仓位（见 2，含读回断言）。
6. `test_budget_rule_applies_in_the_publish_path` 重写：改用 **decision 通道 decided 载荷**验证目标仓位预算（原测试错误地用 watch 通道）。
7. 以 #8 真实规则 **20 × 4.75% + 5% 现金**覆盖全部场景类：decided 正常建仓、watch 仅排名、watch 空榜、decision 无事件/跳过（月度策略非调仓日）、simulation 执行快照、明确清仓。
8. 拒绝测试：19/21 个目标（数量异常→合计≠1）、单权重错误、现金错误、缺现金、**空头方向**（`long_only_equal` 拒绝 short 持仓）——全部 `weight_budget_mismatch`。

### 2.3 P0-C 幂等重试语义冲突（任务三）

**根因**：M1.1 修复后 `canonical_json` 完整保留 `observedAt` 等运行字段（正确，证据不丢），但 `save_manifest` / `publish_snapshot` 的幂等比较仍用**全量证据摘要**——两次只有 `observedAt` 不同的正常重试被判为 `nondeterministic`。

**修复**（三个概念在代码与文档中显式分立）：

- `request_key`：业务输入身份（不变，仍剔除且仅剔除运行字段）。
- `evidence_digest`（= 原 `content_digest`，命名显式化）：完整原始证据，**存储用**；首发内容字节级保留，永不覆盖。
- `result_digest`（新增）：`content_digest(semantic_projection(value))`，**幂等比较用**；仅剔除 `NON_SEMANTIC_KEYS = {observedAt, receivedAt, generatedAt, tookMs, tempPath, attemptId, jobId}`——即 observedAt、生成时间、任务耗时、本次执行簿记 ID。
- `save_manifest`：同 requestKey 重封时比较 result_digest——相等→复用原 manifest（返回原 id 与原证据摘要，内容不动，审计 `manifest_reused`）；语义变化（版本、dataThrough 等）→ `nondeterministic`。
- `publish_snapshot`：同 requestKey 重发时对"业务载荷（去 snapshotId）"比较 result_digest——相等→返回原 snapshot，首发载荷与证据原样，重试 attempt 记为 succeeded（attempt 审计），另写 `snapshot_reused` 审计；实际排名/股票/权重变化、`publishedAt`（输入版本发布时点，语义）变化仍 `nondeterministic`。
- 未重新引入递归删除：`canonical_json` 仍不删任何字段，证据字段读回逐字段相等的 M1.1 测试继续通过。

### 2.4 策略版本配置读取（任务四）

**根因**：`get_binding` 返回 `current_revision` 指向修订的 config，字段名却不区分身份——`activeRevision=1, currentRevision=2` 时读回 V2 config，现场与历史都可能误用。

**修复**：`get_binding` 拆分为显式字段——`activeRevision / activeConfig / activeConfigDigest` 与 `currentRevision（latest）/ latestConfig / latestConfigDigest`；歧义键 `config / configDigest` 移除。新增 `get_revision_config(workspace, binding, revision)` 按 revision **精确读取不可变修订**（config、digest、验证回执、verifiedAtMs），供历史运行使用。现场运行路径不变：forward 槽位仅允许 active 修订，且运行时读取的就是该修订行的配置。

### 2.5 首次注册和历史验证流程（任务五）

**根因**：`_assert_revision_runnable` 对所有模式要求绑定 enabled——新注册（未启用）的绑定连自己的历史验证都跑不了；同时 `activate_revision` 无验证门禁，未验证版本可以被直接设为现场生效版本。

**修复**：

- 领域层新门禁 `assert_run_allowed(activation, mode, *, explicit_validation)`，三类运行显式区分：**手动明确授权的历史验证**（`explicit_validation=True`，仅 replay/backfill，自动调度器永远不会传此标志）、**历史回放**（enabled 绑定上的 replay/backfill，无需标志）、**现场运行**（forward，必须 enabled + active 修订）。disabled 绑定仅第一种放行；paused 一律拒绝（暂停不是验证窗口）。
- `acquire_lease` / `heartbeat_lease` / `publish_snapshot` 增加 `explicit_validation` 参数并贯通终检；未启用绑定的验证可以建租约、发布 historical 结果，但 `notify=True` 仍被 `notifications_forbidden` 拒绝——不产生现场推荐、现场通知或自动运行。
- **验证门禁**：schema v3 为 `binding_revisions` 增加 `validation_json / verified_at_ms`；新方法 `record_revision_validation` 存储验证回执（仅 `parity="passed"` 置为已验证，可重录，全部入审计）；`activate_revision` 对未验证修订抛 `revision_unverified`——**未通过技术验证的版本不得成为现场生效版本**。真实历史对照（parity）计算属 M2，本阶段只交付领域与存储门禁。

## 3. 修复前失败证据

回归文件 `tests/unit/test_recommendation_m12.py` **先于修复编写**（20 项测试），在未修复的 M1.1 代码上运行：

| 结果 | 说明 |
|---|---|
| **19 失败 / 1 通过** | 失败项与缺陷一一对应（见下）；通过的 1 项是 `test_decided_publish_enforces_the_equal_weight_budget`——旧代码把预算**过度**套用到 decision，decided 路径的拒绝恰好也成立，修复后该测试守护的是收窄后的作用域 |

失败原因抽样（全部为真实 Store 运行，非 mock）：

- 迁移组：`[first]/[middle]` 在 `store.migrate()` 抛 `migration_fk_violation`——错绑导致子行悬空，且该检查发生在**版本已提交之后**（正是独立验证复现的第二场景）；`[last]` 迁移"成功"但 12-02 的 attempt 已被错绑（第一场景，静默错绑）；旧 v2 数据库阻断、悬空指针清理、缺失/错绑 manifest 隔离全部无实现。
- 预算组：watch ranks-only / decision no_event 在真实发布路径抛 `weight_budget_mismatch`。
- 幂等组：同 requestKey 仅 `observedAt`/耗时不同的重试封存与重发抛 `nondeterministic`。
- 配置组：`activeRevision=1, currentRevision=2` 时读回的是候选版 config。
- 验证组：`acquire_lease` 无 `explicit_validation` 参数（TypeError）；`activate_revision` 未验证直接成功（DID NOT RAISE）。

## 4. 修复后实际测试结果

（仓库根，Linux，`.venv/bin/python`；下表为修复完成后实际运行结果）

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -B -m pytest -q tests/unit/test_recommendation_m11.py tests/unit/test_recommendation_m12.py tests/unit/test_recommendation_store.py tests/unit/test_recommendation_domain.py` | **119 passed**（57+20+11+31；修复前 m12 的 20 项中 19 项失败，见 §3） |
| `.venv/bin/python -B -m pytest -q tests/governance tests/unit/test_strategy_recommendation.py` | **54 passed**（governance 47 + 试点保护 7） |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`——与 G01 基线一致 |
| `.venv/bin/python -B -m ruff check modules/recommendation/ tests/unit/test_recommendation_*.py tests/unit/recommendation_fakes.py` | **All checks passed** |
| `.venv/bin/python -B -m ruff check .` | 1 error——与 M1.1 基线同一处既有失败：`scripts/market_daily_update.py:169 B904`（本轮未触碰） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0**（模块无公共动作，契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation` | 2 texts; 0 untranslated; 0 dynamic; zh-CN 0 missing, 0 unused |
| 全量回归 `.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'` | 见 §5 |

## 5. 全量回归与基线对照

同一命令、同一环境（`.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'`，输出存档于运行记录）：

| 指标 | M1.1 基线首跑 | 本轮首跑 |
|---|---|---|
| failed | 22 | **22**（类属完全一致，见下） |
| errors（收集错误） | 40 | **40**（全部为 `httpx.InvalidURL: Invalid port ':1]'`，与 M1.1 记录的 `no_proxy` 伪影一致，无一例外） |
| passed | 2282 | 2343 |
| skipped | 432 | 432 |

- failed/errors 两个直接可比指标与 M1.1 基线**完全一致**。22 个失败全部位于 `tests/platform/*` 与 market/quant/third_party/blocks 环境类测试（uv 依赖解析、Windows-only `ctypes.WinDLL`、PAC 代理、workspaces 多进程关闭/重启时序、block1 并发 toasts、以及依赖完整应用启动的平台集成项——其根因链为 shell 环境变量 `no_proxy` 含 `[::1]` → agent 模块启动失败连锁），**无一条属于推荐模块**；推荐模块 119 项全部通过。
- passed 漂移（+61）来自：本轮新增 20 项推荐测试、M1.1 之后各轮推荐测试的累计增量与收集错误文件集合的逐轮漂移（收集失败的文件不产生进度计数）；passed/skipped 沿用 M1.1 报告同法由进度点逐字符统计，failed/errors 为 pytest 逐名列出。
- 本轮未做 22 项失败集的单独复跑（M1/M1.1 已完成两轮同类归因，本轮 failed/errors 数量与清单类属同基线一致，且 40 个收集错误 100% 同为既证伪影）。

## 6. 数据迁移兼容性说明

- **全新数据库**：v1 → v2（修复后）→ v3，一次 `migrate()` 依序完成；v2 逐列复制 slot_id、保持序列上限；v3 补验证门禁列。
- **v1 旧库（从未迁移）**：按修复后 v2 迁移。隔离类别在原有"孤儿槽位、无 manifest 快照"之上新增三类（manifest 行缺失、manifest 错绑、载荷身份无法证明），全部 quarantine 到 `quarantine_v1` 逐行保留；悬空 `success_snapshot_id` / `previous_snapshot_id` 清空并入审计。
- **已被旧版（缺陷）v2 迁移过的库**：下次 `migrate()` 进入 v3 核验。发现可证明错绑 → `migration_corruption` 阻断，版本停在 2，数据零变更，错误详情附问题样本——需要人工审阅后处置，系统不做任何自动"修复"。自洽 → 升到 v3（清悬空/跨槽成功指针、恢复序列下限、补验证列，全部入审计）。
- **序列安全**：`day_slots` 的 AUTOINCREMENT 下限在迁移全程保持历史最大值（含被隔离槽位），任何被退休的 id 不会再发出。
- **载荷契约不受影响**：`schemaVersion=2` 不变；存储 schema 版本（现为 3）与载荷版本是两个概念。
- **迁移原子性**：每个版本独立事务、事务内完整性检查；失败版本连同版本号一起回滚，库保持可重试。

## 7. 原回测保护检查

- `git status --short`：零已跟踪文件修改；改动全部位于未跟踪的 `modules/recommendation/`、推荐模块测试与 docs。Quant、Market、Host、SDK、`scripts/strategy_recommendation.py`（试点原件）零字节改动。
- 试点只读对照复核：`--audit` 输出 `96 决策时点 / 1,920 正目标 / 首 2019-01-11 / 末 2026-12-01`，与 M1/M1.1 记录的 G01 基线逐项一致。
- `tests/unit/test_strategy_recommendation.py`（试点保护测试）与 `tests/governance/`（边界治理）全部通过。
- 未启动真实回测、未补采行情、未修改生产数据库、未重启生产服务、未安装定时器、未发布因子。

## 8. 剩余风险

1. **v2 旧库中 attempt↔槽位的错绑仅可部分证明**：attempt 行不携带业务身份，只有当其 requestKey 与他槽位 manifest 的 requestKey 冲突、或其子快照载荷身份不符时才可证明；v3 核验覆盖"快照载荷身份↔槽位"与"快照↔manifest 引用"两条链，被阻断库中的其余历史需要人工审阅——这是诚实的剩余缺口，不是已修复项。
2. **身份字段缺失的 v2 旧载荷**：v3 对"无法证明身份"的行不阻断（无可证明的错误即不猜），此类行的历史可信度需人工评估。
3. **验证回执模式**：本阶段只落存储与门禁（receipt 非空字典、parity=passed 才可激活）；真实 parity 证据结构与 `validate` 动作随 M2 到位，届时 `record_revision_validation` 的调用方由验证流程填充。
4. **重试审计增量**：`manifest_reused` / `snapshot_reused` 每次重试各写一条审计行（预期行为，量小）。
5. **A1/A2/A3、P1–P4**：与 M1.1 交付时一致，未获批未动。materials 实测（M2）、停牌可信来源（P3）、撮合前决策证据（M2/M5）仍待后续阶段。
6. 全量回归中的环境伪影（`no_proxy` 导致 agent 模块启动失败连锁等）与 M0/M1 记录一致，详见 §5 对照。

## 9. 改动文件清单

```text
modules/recommendation/backend/domain.py        # result_digest/evidence_digest 概念分立、assert_run_allowed 门禁、预算作用域收窄
modules/recommendation/backend/store.py         # 迁移事务内完整性门禁、v2 重写（id 保留/序列上限/引用核验/指针清理）、新增 v3（错绑阻断+验证门禁列）、
                                                #   record_revision_validation、activate_revision 验证门禁、get_binding 拆分 active/latest、
                                                #   get_revision_config、租约/发布 explicit_validation、清单与快照语义幂等 + 复用审计
tests/unit/test_recommendation_m12.py           # 新增：20 项回归（按缺陷组组织，修复前 19/20 失败）
tests/unit/test_recommendation_m11.py           # 更新：预算发布路径改 decision 通道、live_store 走验证门禁、v1 构建器载荷身份、配置键
tests/unit/test_recommendation_store.py         # 更新：激活走验证门禁、get_binding 拆分后字段断言
tests/unit/test_recommendation_domain.py        # 更新：预算用例落到 decided 组合（含 short 拒绝）
tests/unit/recommendation_fakes.py              # 新增 activate_live（验证+激活+启用的显式动作序列）
docs/strategy-recommendation-m12-report.md      # 本报告（新增）
```

修改：无已跟踪文件。Quant、Market、Host、SDK、试点脚本与测试、历史输入：零改动。
