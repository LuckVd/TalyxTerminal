# 多策略荐股系统｜M1 最终收尾交付报告

2026-12-12 · 依据 M1.2 独立审阅意见（`docs/handover-recommendation-reviewer.md` §3-A 三项）与用户任务书第一部分执行 · 状态：完成，待独立审阅。本轮为 **M1 最终收尾（三项缺陷先写失败回归测试、再做最小修复），不进入 M2**；P1–P4 扩展仍未批准。未启动真实回测、未补采行情、未修改生产数据库、未重启生产服务、未安装定时器、未发布因子。

## 1. 范围与边界声明

- 全部改动位于 `modules/recommendation/backend/store.py`、`tests/unit/test_recommendation_m1_final.py`（新增）与 `tests/unit/test_recommendation_m12.py`（一处测试场景维护，见 §2.2 末）。`git status --short`：**零已跟踪文件修改**；Quant、Market、Host、SDK、原回测策略、历史输入、试点脚本原样。`domain.py`、`entry.py`、providers、模块 manifest、公开契约、locales 本轮零改动。
- 领域载荷契约不变（`schemaVersion` 仍为 2）；存储 schema 版本由 3 升到 **4**（新增完整 manifest 引用外键），二者是不同概念。

## 2. 每项缺陷的根因与修复（先失败测试，后最小修复）

### 2.1 缺陷一：技术验证失效后仍然可以现场发布（审阅反例已复现）

**根因**：验证证据只在 `activate_revision` 时刻检查一次。`_assert_revision_runnable`（获取租约、续租、发布共用的门禁）读取修订行时只取 `config_json`，从不看 `verified_at_ms`；`record_revision_validation` 记录 `parity="failed"` 也不会对现场做任何事。因此「验证通过 → 激活 → 启用 → 取租约 → 重新记录 failed」之后：`verifiedAtMs=None`，但旧任务仍可 `publish_snapshot`（产生 outbox 事件）、旧租约仍活着、还能重新取租约。本轮在修复前用真实 Store 复现：发布成功 + outbox 增 1 + 再取租约返回 `lease_busy`（旧租约未撤销）。

**修复**（`store.py`，任务书 9 项要求逐条对应）：

1. **失效即撤销现场租约**：`record_revision_validation` 在同一事务内发现「receipt 未通过 且 该修订正是绑定生效修订」时，调用 `_revoke_binding_leases` 撤销全部现场租约，并把绑定置回 `disabled`（附 `updated_at_ms`）。审计行记录 `liveLeasesRevoked / liveSuspended / activation`。
2. **旧 fencing token 失效**：撤销动作即 `lease_token = lease_token + 1` 且清空 owner/expiry——正在执行的旧 token 心跳、发布一律 `lease_stale`（发布事务第一步就是 `_fenced_slot`）。
3. **forward 全链验证检查**：`_assert_revision_runnable` 改为同时读取 `verified_at_ms`；`mode=forward` 时（获取租约、续租、发布三条路径都经过它，且都在各自事务内）若证据为空即抛 `revision_unverified`。历史验证（replay/backfill，含未启用绑定的显式授权验证）不经过此检查，能力不受影响。
4. **启用绑定重新检查**：`set_activation(ENABLED)` 现在读生效修订行的 `verified_at_ms`，为空抛 `revision_unverified`（原 `no_active_revision` 检查保留在前）。
5. **旧库 active_revision 无证据不允许现场运行**：同一 forward 门禁覆盖——迁移过来的生效修订没有验证证据时，取租约/续租/发布全部拒绝，直到重新记录通过的验证回执（见第 9 条的显式恢复语义）。
6. **验证失败不得删除历史推荐**：失效路径零删除、零改写；测试断言失败后快照载荷与 items 逐项可读。
7. **重新验证通过后须明确恢复现场**：重新记录 `parity="passed"` 只恢复证据，不自动恢复运行——绑定仍处 `disabled`，取租约仍被拒；必须显式 `activate_revision`（CAS）+ `set_activation(ENABLED)` 才回到现场。两条路径都写审计。
8. **候选版本失败不影响生效版本**：撤销/停用只在「失败修订 == 生效修订」时发生；候选修订记录 failed 后，绑定仍 enabled、生效修订证据不变、forward 租约与发布照常。
9. **未启用绑定的明确授权历史验证保留**：`explicit_validation` 门禁原样（M1.2 语义），m12 既有测试继续通过；本轮新增的 legacy 反例同时验证了恢复路径。

**事务顺序（双连接实测）**：失效与发布两个事务两种先后都安全——失效先落库：发布在第一步 `_fenced_slot` 被 `lease_stale` 拒绝，outbox 零事件；发布先落库：该次发布当时合法、作为历史保留（不删），随后失效事务撤销其租约并停用绑定，旧 token 立即不可再心跳或发布。

### 2.2 缺陷二：迁移自增序列回退（审阅反例已复现）

**根因**：`_fix_sequence` 只取 `MAX(列)` 与调用方传入的 `floor` 的最大值，**不看 `sqlite_sequence` 当前值**。`_migrate_v2` 在重建前正确保存了 `seq` 作为 floor，但 `_migrate_v3` 的 floor 只从 `quarantine_v1` 的 day_slots 行推算（无隔离记录时为 0），于是 v1 库 `seq=100 / MAX(slot_id)=1` 在升到 v3 时被写回 1。本轮修复前复现：`seq=3, max=1 → 迁移后 seq=1`。

**修复**：`_fix_sequence` 单点修复为单调不减：新序列 = max(表内现存最大主键, 调用方证明的 floor（含已隔离行）, **当前 `sqlite_sequence.seq`**)。四个要求输入全部覆盖：当前 `sqlite_sequence.seq`（本修复）、现存最大主键（原有）、迁移前保存的历史序列上限（v2 的 floor 捕获保留）、已隔离的最大主键（v3 的 quarantine floor 保留）。任何迁移阶段都不会再降低已知历史上限；无证据的已丢失上限不做凭空恢复（old-v2 场景如实断言，见 §3）。

**回归测试覆盖**：v1 直升（seq=100、仅存 ID=1 → 迁移后实际 `ensure_slot` 下一行 ID>100）、旧 buggy v2（无子行自洽库：进入 v3 前记录其上限，之后不再降低，新 ID > 现存最大）、当前 v3（以现行代码建到 v3 再升 v4）、重复迁移两次不变、以及 `sqlite_sequence` 行整体丢失时从隔离记录恢复 floor（≥60）。迁移后 `foreign_key_check` 全空。

**一处测试场景维护**（非放宽）：`test_a_consistent_v2_database_upgrades_to_v3_cleanly` 原以「pop 掉 MIGRATIONS[3]」模拟上一版本留下的 v2 库；v4 出现后该模拟不再成立（链会跳过 v3 直接对 v2 库跑 v4）。已改为「移除所有 >2 的版本」如实模拟旧版，末次迁移断言升到 4（途经 3），其余断言不变。

### 2.3 缺陷三：manifest_id 数据库级外键不完整（审阅反例已复现）

**根因**：v2 引入的快照复合外键是 `(workspace_id, slot_id, request_key) → input_manifests`，三列都与 `manifest_id` 无关——把合法快照的 `manifest_id` 改成任意值，外键依然成立，`foreign_key_check` 为空。本轮修复前复现：`PRAGMA foreign_keys=ON` 下 `UPDATE snapshots SET manifest_id='totally-bogus'` 成功且检查无错。

**修复**：新增 **schema v4**（`_migrate_v4`，安全事务迁移）：

- `input_manifests` 重建：新增 `UNIQUE (workspace_id, manifest_id, slot_id, request_key)` 作为外键父键（SQLite 要求父列精确对应唯一约束），其余列、主键、既有唯一键逐字保留（无 AUTOINCREMENT，无序列风险）。
- `snapshots` 重建：新增 **四列复合外键** `(workspace_id, manifest_id, slot_id, request_key) → input_manifests(workspace_id, manifest_id, slot_id, request_key)`，替换原三列键（新键严格蕴含旧键），槽位外键、两个唯一键、全部列原样保留。快照引用的清单 ID、workspace、slot、requestKey 四者由此在数据库层强一致。
- 主键、历史证据（payload/manifest 内容字节不变）、关联关系、序列上限全部保留：两张表都无自增主键，`slot_id` 不动；迁移审计行 `migrate_v4` 记录迁移的行数。
- **迁移失败回滚、不猜测修复**：本就错绑的引用（如历史错改的 manifest_id）会让迁移末尾事务内 `foreign_key_check` 报违例 → `migration_fk_violation` → 迁移与版本号一起回滚，版本停在 3，零行变更，错误不自动「修复」。测试断言损坏行原样保留。

**数据库层拒绝测试**（直接第二连接 + `PRAGMA foreign_keys=ON`，快照原 workspace_id/slot_id/request_key 三列保持合法，仅替换 `manifest_id`）：不存在值、其他工作区清单、其他槽位清单、同槽不同 requestKey 清单——四类全部 `IntegrityError: FOREIGN KEY constraint failed`，且原值未被改写。新鲜 schema 的 DDL 本身也被断言（sqlite_master 中可见四列键）。

## 3. 修复前失败证据

回归文件 `tests/unit/test_recommendation_m1_final.py` **先于修复编写**（13 项测试），在未修复的 M1.2 代码上运行：**12 失败 / 1 通过**。失败与三缺陷一一对应；通过的一项是 `test_candidate_validation_failure_spares_the_live_revision`——旧代码对候选失败不做任何事，该测试守护的是「不过度撤销」，修复后继续通过。失败抽样（全部真实 SQLite，非 mock）：

- 缺陷一组（4 失败）：失效后发布成功、旧 token 仍可心跳、`set_activation(ENABLED)` 不检查证据、legacy 库 forward 可取租约。
- 缺陷二组（4 失败）：`[v1]`/`[v3]` 迁移后 `sqlite_sequence.seq` 回落到现存最大主键；缺失计数行与 old-v2 场景断言同样无实现支撑。
- 缺陷三组（4 失败）：四类坏 `manifest_id` 更新全部被数据库接受、v4 迁移不存在、新鲜 schema 无四列键。

## 4. 修复后实际测试结果

（仓库根，Linux，`.venv/bin/python`；下表为修复完成后实际运行结果）

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -B -m pytest tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance -q` | **186 passed**（原 173 + 本轮新增 13；修复前 12/13 失败，见 §3。M2-A 探针加入后，同一命令为 187：governance 的 private-parity 用例按"有私有路由的模块"参数化，recommendation 新增 1 例） |
| `.venv/bin/python -B -m ruff check modules/recommendation/ tests/unit/test_recommendation_*.py tests/unit/recommendation_fakes.py` | **All checks passed** |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0**（模块无公共动作，契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation` | 2 texts; 0 untranslated; 0 dynamic; zh-CN 0 missing, 0 unused |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`——与 G01 基线一致，无回退 |
| 全量回归 `.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'` | 见 §5 |

## 5. 全量回归与基线对照

命令 `.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'`（本轮修复后实测，两跑；第二跑运行于 M1 收尾与 M2-A 探针改动全部就位后的最终工作树）：

| 指标 | M1.2 基线 | 本轮第一跑 | 本轮第二跑（附失败清单） |
|---|---|---|---|
| failed | 22 | 23 | **22** |
| errors（收集错误） | 40 | 40 | **40**（全部 `httpx.InvalidURL: Invalid port ':1]'` 即 `no_proxy=[::1]` 伪影） |
| passed | 2343 | 2355 | **2357** |
| skipped | 432 | 435 | **436** |

第二跑的 22 条失败逐名核对，全部落在 M1/M1.1/M1.2 记录过的既有类属：uv 依赖/环境构建（`test_block2_quant_dl`、`test_third_party`×2、`test_proxy_transports`×2）、PAC/代理（`test_market_network`、`test_market_read_benchmark`×2）、workspaces 多进程关闭/重启时序（×4）、block1 并发 toasts 与活动停止（×2）、依赖完整应用启动的平台集成项（`test_ai`、`test_http`、`test_quant`×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`、`test_recorded_changes`）——**无一条属于推荐模块**；两跑失败数相差的 1 条即该时序敏感组的固有抖动。passed 漂移（+14）= 本轮新增 13 项 M1 收尾回归 + 时序组抖动；skipped 漂移（+4）含本轮新增的环境门控黄金测试（未设 `TALYX_M2A_PROBE=1` 时 skip 并注明未验证）与收集错误文件集合的既有逐轮漂移。推荐模块相关测试全部通过（§4 第一行 186 项），试点 audit 与 G01 基线逐项一致。本轮以逐项断言为准，不以数量相同单独断言无回归。

## 6. 数据迁移兼容性说明

- **全新数据库**：v1 → v2 → v3 → v4 一次 `migrate()` 完成；新鲜 schema 即含四列 manifest 引用键。
- **v1 旧库**：按修复后链路直升 v4；v2 的槽位 id/序列上限保持，v3 的隔离/核验照旧，v4 补完整引用键。
- **已升 v2/v3 的库**：`migrate()` 依次补齐 v3（如未升）与 v4；v4 只重建 `input_manifests`/`snapshots` 两表，逐列复制，失败整体回滚。
- **引用已损坏的库**（如被外部改过 `manifest_id`）：v4 拒绝升级（`migration_fk_violation`），版本停在原值，零行变更——交人工审阅，不猜测、不改写。
- **序列安全**：`_fix_sequence` 全程单调不减；被隔离/退休的 id 永不再发。
- **载荷契约不受影响**：`schemaVersion=2` 不变；存储 schema 版本（现为 4）与载荷版本是两个概念。
- **迁移原子性**：每版本独立事务、事务内完整性检查；失败版本连同版本号一起回滚。

## 7. 原回测保护检查

- `git status --short`：零已跟踪文件修改；改动全部位于未跟踪的 `modules/recommendation/backend/store.py`、推荐模块测试与 docs。Quant、Market、Host、SDK、`scripts/strategy_recommendation.py`（试点原件）零字节改动。
- 试点只读对照复核：`--audit` 输出 `96 决策时点 / 1,920 正目标 / 首 2019-01-11 / 末 2026-12-01`，与 G01 基线逐项一致。
- `tests/unit/test_strategy_recommendation.py`（试点保护测试）与 `tests/governance/`（边界治理）全部通过。
- 未启动真实回测、未补采行情、未修改生产数据库、未重启生产服务、未安装定时器、未发布因子。

## 8. 改动文件清单

```text
modules/recommendation/backend/store.py         # forward 全链验证门禁（租约/续租/发布事务内重读 verified_at_ms）、
                                                #   失效事务内撤销现场租约+令牌+停用、启用重查证据、
                                                #   _fix_sequence 单调不减（sqlite_sequence 计入）、
                                                #   新增 schema v4（四列 manifest 引用复合外键，安全事务迁移）
tests/unit/test_recommendation_m1_final.py      # 新增：13 项回归（修复前 12/13 失败）
tests/unit/test_recommendation_m12.py           # 测试场景维护：v2 升级模拟改为移除全部 >2 版本（其余断言不变）
docs/strategy-recommendation-m1-final-report.md # 本报告（新增）
```

修改：无已跟踪文件。Quant、Market、Host、SDK、试点脚本与测试、历史输入：零改动。

## 9. 剩余风险与诚实声明

1. **legacy 状态的「明确恢复」语义**：`record_revision_validation(failed)` 路径的恢复是显式 activate+enable；而「迁移来的 active_revision 无证据」路径中绑定保持 enabled，恢复证据的手段是重新记录通过回执（`record_revision_validation` 调用本身即显式动作并入审计）。两条路径的门禁语义一致（无证据绝不 forward），但恢复动作的形态不同，已在 §2.1 如实区分。
2. **v4 迁移对损坏库是硬阻断**：拒绝升级并保留原样是设计选择（不猜测修复）；此类库需要人工审阅后才能进入新版本，属于 M1.2 已声明语义的延续。
3. **P1–P4、A1/A2/A3**：与 M1.2 交付时一致，未获批未动。M2-A 只读证据探针为下一步。
