# 多策略荐股系统｜M1-Fix + M2-A.1 交付报告

2026-12-12 · 依据用户任务书（M1 现场验证门禁收尾 + M2-A.1 公开证据链闭环）执行 · 状态：完成，待独立审阅验收后停止。本轮**不进入 M2-B、不开发日榜、不开发 UI、不安装调度器**。P1–P4 公共能力扩展仍未批准。未启动真实回测、未触发行情补采、未发布因子、未改 autoUpdate、未重启生产服务、未启动指向生产数据目录的第二个 Host、未修改 Quant/Market/Host/SDK、未安装定时器、未提交、未推送。

## 0. 结论摘要

三项 M1 独立审阅反例（A 旧库复活、B replay 租约误伤、C 隔离记录序列下限）已按「先写失败回归测试、再做最小最小必要修复」完成：修复前 9 项新回归真实失败（复现与审阅一致），修复后 12/12 通过，原有 187 项全部保持。M2-A.1 六项（D–I）完成整改：平台测试的生产私有取数全部移除并重构为合成隔离种子（等价验证目标保留），新增引用驱动的证据消费者并在模块内部完成核验，时点成分改为原始冻结 invocation 来源并经本机只读独立对照复核，诊断探针默认不注册且错误净化，执行报表语义矩阵纠正。规定命令全部通过：**213 passed**（原 187 + 新增 26），契约/i18n/ruff/试点 audit 无回退。

**诚实声明**：真实 #8 经公开引用的完整黄金核对在本轮**未执行、不声称通过**——不存在获准的真实证据样本（见 §3 阻断）。本轮对真实数据的引用仅限两类：`scripts/strategy_recommendation.py` 级别的本机只读独立对照（试点已授权的用法），以及设计所需的只读结构勘察；没有复制、没有写入、没有把生产数据变成测试依赖。

## 1. 第一部分：M1 门禁收尾（问题 A/B/C）

全部改动位于 `modules/recommendation/backend/store.py`（新增约 120 行，含两个纯函数与一次启动核验）与新测试文件 `tests/unit/test_recommendation_m2a1.py`（12 项）。schema 版本保持 4，无新迁移版本；数据库兼容性见 §6。

### 1.1 问题 A：旧库未验证租约能够复活

**根因**：M1-final 把 forward 门禁放进了租约/心跳/发布事务（每次重读 `verified_at_ms`），但没有对「已 enabled 的生效修订缺证据」这一**存量状态**做迁移或启动核验——legacy V3 库升级到 V4 后绑定仍是 enabled、迁移前的现场租约和 fencing token 原样保留。`record_revision_validation(passed)` 只写证据列、不做任何恢复动作，旧 token 的发布在事务内重读门禁时看到"证据已恢复"，于是成功。此外门禁只看 `verified_at_ms` 单列，不检查它与 `validation_json` 回执的自洽性（人工改库可造出"有戳无回执""failed 却有戳"等矛盾状态）。

**修复前真实失败**（`tests/unit/test_recommendation_m2a1.py`，未修复代码上运行）：

| 测试 | 真实失败点 |
|---|---|
| `test_legacy_library_cannot_revive_through_a_recorded_pass_alone` | `assert 'enabled' == 'disabled'`——升级后绑定仍是 enabled，旧租约未撤 |
| `test_a_v4_library_is_rechecked_on_the_next_open` | 同上（已是 v4 的库重开也不核验） |
| `test_inconsistent_validation_evidence_is_untrusted_everywhere` ×4 | 四类矛盾证据（有戳无回执/有回执无戳/failed 有戳/回执非 JSON）下租约照发 |

双连接复现路径与审阅一致：`store_a` 建库并持旧租约（不释放）→ 重开 `store_a` 触发升级 → `store_b` 记录 `parity=passed` → 用迁移前旧 token 在 `store_a` 调 `publish_snapshot` → 修复前成功。

**修复**（`store.py`）：

1. **启动核验**（`_verify_persistent_state`，挂在 `migrate()` 末尾、每次打开都跑、幂等、有动作才写审计）：`enabled` 且生效修订证据不可信 → 同事务内 `activation=disabled` + 撤销该绑定的 **forward** 租约 + `lease_token+1`，审计行 `startup_verification` 记录 `disabledBindings/revokedForwardLeases/bindings`。legacy V3 升级与"已运行过当前 V4"的库走同一条路径。
2. **证据可信判定**（`_validation_passed`）：回执 JSON 可解析、`parity=="passed"`、`verified_at_ms` 非空——三者缺一即视为无证据。forward 租约/心跳/发布、`activate_revision`、`set_activation(ENABLED)`、启动核验六处统一使用。
3. **恢复语义（代码/审计/报告一致）**：`record_revision_validation(passed)` 只恢复证据，不恢复运行；恢复现场的显式用户动作是 `set_activation(ENABLED)`——失效修订仍是 `active_revision`，**不需要**重新 `activate_revision`（此前 M1-final 报告把 activate+enable 并列，本轮用测试证实了实际要求仅为 enable，并修正了 store 文档字符串）。恢复后现场必须取新租约，新 token 严格大于旧 token，旧 token 发布/续租一律 `lease_stale`。
4. **不删任何历史**：快照、清单、attempt、已合法提交的 outbox 全部保留（测试断言）。

**修复后**：12/12 通过；审计断言 `startup_verification {disabledBindings:1, revokedForwardLeases:1}`。

### 1.2 问题 B：现场验证失效误撤销历史租约

**根因**：`_revoke_binding_leases` 的 `UPDATE … WHERE lease_owner IS NOT NULL` 不区分 `mode`；`record_revision_validation(failed)` 的同事务撤销因此把明确授权的 replay 租约一并清空（实测 replay token 1→2、owner 置空）。

**修复前真实失败**：`test_live_validation_failure_spares_an_authorized_replay_lease` → `assert 2 == 1`（replay token 被递增）。

**修复**：`_revoke_binding_leases(…, modes=None)` 增加 run-kind 过滤。**仅**"生效修订技术验证失效"这条路径改为 `modes={forward}`；用户主动暂停/禁用、生效版本切换仍无条件全撤（既有安全语义不削弱）。测试同时锁住：

1. 现场失效立即撤 forward（token 递增、owner 清空、旧 token 发布/心跳拒绝、新 forward 租约拒绝）；
2. replay 租约与 token 原样保留；
3. replay 心跳/发布仍必须显式 `explicit_validation=True`（否则 `binding_not_enabled`），暂停后即使带授权也全部拒绝；
4. replay 发布零通知（outbox 空）、不触碰 forward 槽位的现场成功指针（两者本就是不同槽位，模式在槽位身份里）；
5. 候选修订失败不影响已验证生效修订与其上的授权 replay（新增 `test_candidate_validation_failure_spares_the_authorized_replay_lease`）。
6. 「归档」「显式历史验证任务取消」：Store 目前尚无归档操作（M1 范围外）；历史任务取消走既有 `attempts.cancelled` 门禁（心跳/发布拒绝），本轮未改动，如实说明。

### 1.3 问题 C：V3→V4 隔离记录历史序列下限

**根因**：M1-final 的序列下限只在 v2/v3 迁移时计算；v4 迁移不触碰序列。审阅构造的状态——`schema_version=3`、`MAX(day_slots.slot_id)=1`、`sqlite_sequence.seq=1`、`quarantine_v1` 持有已隔离 `slot_id=2`——升级 v4 后 counter 仍为 1，下一次插入复用了已隔离的 id。

**修复前真实失败**：`test_v4_upgrade_recalls_the_quarantined_sequence_floor` → `assert 1 >= 2`；`test_a_v4_library_with_a_fallen_counter_is_repaired_on_the_next_open` → `assert 1 >= 5`。

**修复**：新增 `_known_sequence_floor`（隔离档可证明的历史最大 `slot_id`，表不存在/行为空按 0，无证据不虚构）与 `_recall_sequence_floor`（`_fix_sequence` 单调不减：新序列 = max(当前 `sqlite_sequence`、现存最大主键、隔离记录下限)）。接入两处：`_migrate_v4`（旧 V3 升级路径）与启动核验（**已运行过当前 V4** 的库在下次打开时同样修复）。测试断言的是**迁移后真实插入**的下一行 id（`ensure_slot` 落库读回），不是只看 counter；重复迁移幂等；历史行、子行、四列 manifest 复合外键全部原样（raw 连接 `UPDATE snapshots.manifest_id` 仍被 `IntegrityError` 拒绝，`PRAGMA foreign_key_check` 为空）；无证据的上限不做虚假恢复（对照组测试 `test_no_evidence_means_no_invented_recovery`）。

## 2. 第二部分：M2-A.1 公开证据链整改（问题 D–I）

### 2.1 问题 D：隔离种子访问生产私有数据

**根因**：`tests/platform/test_recommendation_m2a.py`（上一轮）在测试内 `sqlite3.connect(生产 work-records.sqlite3, mode=ro)`、`sqlite3.connect(生产 library.sqlite3)`、`SELECT` 并复制生产私有表、`shutil.copytree(PROD_RUN, …)`、直接构造生产数据目录——隔离环境依赖生产私有数据的复制。

**整改**（本轮未再执行任何生产种子复制）：

- 测试全部重写：`tests/unit/recommendation_evidence_fixture.py` 在 pytest 临时目录内**合成**一个 #8 形状的完整 run（invocation/info/冻结信号/结果索引/9 张报表/账本/指数剔除表 + 两条 records 行），平台测试只把这两条合成记录与该合成目录放进隔离 Quant 数据目录。种子清单照旧写入 `m2a1-seed-manifest.json`，显式标注 `productionReads: 0, productionCopies: 0`。
- 等价验证目标保留：真实调用链（Recommendation→QuantClient→Host→Quant）、响应结构、引用集合、引用驱动的核验、双工作区行为——逐项仍在断言，只是数据换成了合成件，并**明确降级为"合成测试通过"**，不冒充真实黄金。
- 上一轮证据存档 `output/recommendation-m2a/`（probe-answer、seed-manifest、全量回归存档）原样保留，未删除未改写。
- 若确需生产数据导出，最小方案见 §8（未执行，等待批准）。

### 2.2 问题 E：黄金验证绕过公开返回引用

**根因**：`check_golden_baseline(data_dir, …)` 用 `data_dir/"modules"/"quant"/"qruns"/RUN_ID` 重新拼接隔离 Quant 私有目录读 parquet；探针侧只做存在性/大小/行数元数据。这不能证明数据来自公开接口——测试的"通过"依据是自己拼出来的私有路径。

**整改**：新增 `modules/recommendation/backend/providers/evidence.py`（引用驱动的只读证据消费者），探针新增 `verify()` 模式，核验发生在 **Recommendation 模块进程内部**：

1. `ReferenceSet` 是模块获取文件路径的**唯一**途径：只认 `read_run_materials` 实际返回的 `paths` 键名 → 绝对路径；拒绝绝对/越界/反斜杠键名；引用之外的文件一律不可见。
2. 结果索引（`output/result-index.json`）只用于**匹配已明确返回的文件**：报表按索引条目的 `title`（精确，唯一前缀回退）+ `kind` + 声明 `rows`/`columns` 识别；**不硬编码 report-16/17 或目录结构**。缺失 → `report_missing`、重复 → `report_title_duplicate`、前缀歧义 → `report_title_ambiguous`、引用未返回 → `reference_missing`、格式非 parquet/json → `format_unsupported`、行数/列与索引声明不符 → `index_row_mismatch`/`index_columns_mismatch`、列签名缺失 → `report_columns_mismatch`。结果索引声明的 `name` 必须逐字出现在返回引用集合中，否则拒绝；绝不以索引相对路径拼接邻近文件。
3. 冻结产物（invocation.json / info.json / library-values.parquet / output/strategy/rebalances.parquet）按**精确规范名**在返回引用集合中解析，附列签名核验（签名不符即拒绝）。
4. 大文件不整读进应答：列投影 + parquet 元数据 + 向量化聚合；返回计数、小样本与 sha256 digest；文件与 parquet 读取经 `asyncio.to_thread` 移出事件循环。
5. 核验结论 `{verdict, checks[], gold, consumedReferences, digests, authorization, limitations}`：任一检查失败 → `rejected`；全部通过但存在未决限制 → 至多 `degraded`（本阶段来源授权恒未证明，故上限即 `degraded`，见 §5）。
6. **材料引用 ≠ 平台 FileRef**（代码文档字符串与本报告 §4 明确）：物料引用是 run 自身冻结产物的绝对路径，仅为"读取该文件内容"这一个用途授权，无 sha256 钉版、无 `keep()` 生命周期，随 run 记录存亡；平台 FileRef（`hand_over`）是一次写入、sha256 钉版、24h 保留的副本通道（整表导出），两者不能混用。技术上可打开的绝对路径**不是**任意文件访问权限——模块只开返回引用、不持久化绝对路径（后续阶段按 run 重新解析）。

**十个独立反例测试**（`tests/unit/test_recommendation_evidence.py`，全部拒绝或降级，无一误判为完整通过）：

| 反例 | 结果 |
|---|---|
| A 删除 invocation.json 引用（文件仍在磁盘） | `artifact:invocation → reference_missing`，verdict=rejected，未消费该文件，下游不猜 |
| B 删除 output/result-index.json 引用 | `result_index_readable → reference_missing`，rejected |
| C Signal rebalances 零行 | `index_row_mismatch`（索引仍声明真实行数）+ `decisions_structure_mismatch`，rejected |
| D 冻结信号零行 | `signals_row_mismatch`，rejected |
| E 引用指向错误内容 / 错误 run / 错误版本 | 错误内容：`index_row_mismatch + index_columns_mismatch + report_columns_mismatch`；错误 run：`run_identity_mismatch`；错误版本：`decisions_structure_mismatch`（expectedVersion），均 rejected |
| F 报表标题重复 / 缺失 | `report_title_duplicate` / `report_missing`，rejected |
| G 行数列名相同、改一行权重 | 结构检查通过、`targets_structure_mismatch` 拒绝（内容期望抓到篡改；全报告无任何行数类失败码） |
| H 公开引用缺失但私有目录文件仍在 | `artifact:signals → reference_missing`，rejected；**Python audit hook 证明**消费期间打开的每一个 run 目录内文件 ⊆ 返回引用集合，未返回的文件从未被打开 |
| I 只返回 Top10 摘要 | `index_row_mismatch + decisions_ranking_mismatch + targets_structure_mismatch + ranked_at_example_mismatch`，rejected |
| J format=file 出现 timeout（而非已知 Arrow 空 struct 错误） | `apply_limitations` 将 finding 并入报告：passed→degraded、degraded 保持、rejected 不升级——任何通道性失败都不允许"完整证据核对通过" |

**平台层证明**（`tests/platform/test_recommendation_m2a.py`）：真实三模块平台上，模块 `verify()` 的一次 `read_run_materials` 后，应答内 `consumedReferences ⊆ returnedReferences`、digest 与消耗一一对应、报告 JSON 中不出现任何绝对路径；注册的真实基线期望集 `pilot8` 对合成 run 明确拒绝（`run_identity_mismatch`），证明核验不会"自我成全"。

### 2.3 问题 F：时点成分来源不正确

**根因**：上一轮把「冻结信号按 ts_event 的覆盖 + index-exclusions」当作决策时点成分的等价替代，没有核验原始时点成分及其时间/版本证据。

**整改**：消费者从 **`invocation.json` 引用**读取 `index.members`（原始冻结成员区间）与 `index.exclusions`（原始剔除记录），按试点同口径规则 `knownAt <= decisionAt`、`effectiveTime <= decisionAt <= effectiveUntil` 计算每个决策时点的真实成分；检查方向是**单向**的——"每个实际排名标的都必须已在当时成分集内"（`ranked_within_constituents`），**绝不以当期排名反推成分**，也不以当期成分替代历史成分（每个时点独立计算）。映射链：`invocation.display`（引擎原生 ID ↔ 展示代码）→ 成员 `symbol`；`info.json` instruments 复核同映射（`display_matches_info`）；剔除记录内联条数与剔除表 parquet 行数交叉核对（`exclusions_cross_check`）；样例标的必须属于当时成分（`example_symbol_is_member`）。

**真实内容验证结果（本机只读独立对照，试点授权用法，非模块通道）**：#8 原件 `invocation.json` 含 **1,360** 条成员区间；按上述规则 **2019-05-06** 时点成分 **500**，该截面实际排名 **488** 且 488 ⊆ 500（无越界）；`600277.SH`（原生 `600277_SH-CN-edd0994a.SIM_CNY`，display 映射核实）rank **17**、weight **0.0475**，其成员区间 2018-01-01→2021-08-01、`knownAt=2016-11-27` 早于决策时点；内联剔除 460 条与剔除表 460 行一致。这些数字与消费者对合成件的同类检查一一对应；经**公开模块通道**的同样核对仍属未验证（见 §7）。

### 2.4 问题 I：执行报表语义

**根因**：上一轮把 report-5 当作 Trades，用"行数相同"混同了业务语义不同的原生报表。

**整改**：报表识别改为按结果索引 `title` + 列签名；`REQUIRED_REPORTS` 明确列出本轮消费的报表及其**最小列签名**，`Order fills`（订单级成交汇总）与 `Fills`（成交事件）作为两个独立报表分别解析、分别计数、列签名不同。纠正后的证据矩阵（真实 #8 结果索引原生声明，本轮只读核对一致）：

| 结果索引 title | report 文件 | 行数 | 业务语义 |
|---|---|---|---|
| Orders | report-3 | 1,851 | 订单（撮合请求，含被拒） |
| Order fills | report-4 | 1,844 | 订单的成交汇总 |
| Fills | report-5 | 1,844 | 成交事件（逐笔） |
| Positions | report-6 | 375 | 持仓（平仓即"交易"的事实来源；试点 375 笔 trades 来自这里/账本，**不是** report-5） |
| Account · SIM_CNY | report-7 | 1,845 | 账户状态 |
| Order events | report-8 | 5,553 | 订单事件流 |
| Signal rebalances / Signal ranking | report-16 / report-17 | 96 / 47,319 | 接受事件 / 完整排名（撮合前事实） |

不得仅凭行数相同认定同义（Orders 与 Order fills 行数 1851/1844 不同即自证；Fills 与 Order fills 同为 1,844 但列签名不同、语义不同）；成交或持仓不得反推原策略目标（消费者对目标只信 ranking 正权重行与账本 `targets`，样例检查明确断言"目标存在而订单被拒、filled=0"）。

### 2.5 问题 H：诊断探针暴露与性能

**根因**：`POST /probe/quant` 无条件注册；异常应答带 `traceback.format_exc()`（实测 1,399 字符含绝对路径）；引用枚举与读取在事件循环上。

**整改**（`entry.py`、`quant_probe.py`）：

1. 路由**默认不注册**：`TALYX_RECOMMENDATION_PROBE=1` 之外 `routes()` 返回无探针路由的 app，杂散请求得到 404（测试 `test_the_probe_route_is_not_registered_by_default` 在无 flag 平台上断言 404）。
2. 不暴露内部堆栈、机器路径、凭据、跨工作区信息：错误应答仅 `{error: {code, stage, message?}}`，`message` 只取受控错误对象自带的文本，异常原文/`details`/traceback 一律不出（pyarrow/OS 错误常含路径）。
3. 路由校验可信工作区（只信 Host 重打的 `x-talyx-workspace` 头，缺失拒绝）与输入（runId/libraryVersion 白名单正则、expectations 只收注册名或白名单键对象、mode 枚举）。
4. 文件与 parquet 访问全部 `asyncio.to_thread`（引用枚举与证据消费者）。
5. 探针不接收任意外部文件路径（输入只有 runId/版本/期望集名）。
6. 模块启动只做 store 迁移，不发起任何 Quant 读取或研究计算。
7. 契约与 private parity 治理保持通过（parity.json 说明同步更新为"默认不注册"语义）。

### 2.6 问题 G：工作区与来源授权（语义审阅 + 行为测试 + 缺口）

**只读审阅结论**（代码位置见文件清单注释）：

- run/qobject 记录携带记录生成时的 `workspaceId`；工作区复制（`workspace.owned`）按它圈定资产。
- 公开枚举按调用方工作区过滤：`list_runs` 默认 `r["workspaceId"] == workspace`，`scope:"all"` 显式放开（`object_routes.py` L573-577）。
- **按 runId 的定向只读**（`read_run` / `read_run_table` / `read_run_materials`）不做调用方工作区校验——上一轮实测、本轮平台双工作区测试再次重现：两个不同隔离工作区对同一 runId 的 `read_run_materials` 都成功。
- 平台层面，前端**不能**自由传入可信 workspaceId：Host 从窗口会话重打 `x-talyx-workspace` 且校验该工作区处于打开状态（`host/server.py window_workspace`）；模块侧探针只信该头。
- 结论：**Quant 运行是"记录归属工作区、但按 runId 全局可读"的研究资产**；当前公开契约**没有**"证明本工作区有权消费该 run"的来源授权入口。

**模块行为**：每次探针应答携带可信 `workspace`；核验报告恒带 `authorization: {verified: false, code: "source_authorization_unproven", note: …}` 并把 verdict 上限压在 `degraded`——读取成功本身不构成授权。**正式来源接入在本缺口解决前必须阻断**；本轮只有诊断性只读消费，无任何正式接入代码。

**最小兼容提案（未批准、未修改 Quant）**：在 `read_run` / `read_run_materials` 响应中增加一个只读派生字段 `workspaceOwned: bool`（= `record.workspaceId == 调用方可信 workspaceId`），或新增 `quant.read_run_access {runId} -> {workspaceOwned, ownerWorkspaceKnown}` 只读动作；零行为变化、向后兼容、调用方用平台盖章的 workspaceId 比对。获批后 Recommendation 的来源接入才可解除阻断。

## 3. 数据库兼容与迁移回滚

- **全新库**：v1→v4 直升；启动核验对正常库是 no-op（正常库的 enabled 绑定必有可信证据）。
- **legacy V3 库**（enabled + active_revision + 无验证证据，审阅构造）：升级 v4 时启动核验同事务内置 `disabled`、撤 forward 租约、token+1；恢复 = 重新记录 passed 回执 + 显式 `set_activation(ENABLED)`；新租约 token 严格更大。
- **已运行当前 V4 的库**：下次打开的启动核验做同样核对（测试 `test_a_v4_library_is_rechecked_on_the_next_open`）；幂等，重复 `migrate()` 无动作。
- **counter 已受损的库**（v3 或 v4）：迁移或启动核验按"当前 seq ∨ 现存最大主键 ∨ 隔离档下限"单调抬高；无证据的已丢失上限不虚构恢复。
- **迁移失败回滚**：机制不变（每版本独立事务、事务内 `foreign_key_check`、失败连同版本号回滚）；启动核验自身在一个独立事务内，失败同样回滚。
- **四列 manifest 复合外键不受影响**：新增测试在 raw 连接上以 `PRAGMA foreign_keys=ON` 断言错误 `manifest_id` 更新仍被数据库拒绝。
- **不删历史**：快照/清单/attempt/已合法提交的 outbox/隔离档在所有路径下零删除。
- 既有损坏库行为不变：v4 对引用损坏库仍 `migration_fk_violation` 硬阻断（M1-final 测试继续通过）。

## 4. 公开证据引用实际消费路径（本轮实现）

```text
Recommendation 模块进程（隔离平台）
  POST /probe/quant {runId, mode:"verify", expectations?}      ← 仅 TALYX_RECOMMENDATION_PROBE=1 注册
    校验 Host 盖章的 workspace 头 + 输入白名单
    QuantClient(ctx).read_run_materials({runId})              ← 生成客户端，真实调用链 模块→Host→Quant
    asyncio.to_thread:
      ReferenceSet(materials.paths)                           ← 授权引用的唯一来源
      result-index.json（引用集合内精确名）→ 按 title/kind/rows/columns 识别报表
      必需报表 ×8 + 规范冻结产物 ×4 + 剔除表（可选）→ 行数/列签名/内容期望逐项核验
      invocation.index.members → 时点成分（knownAt/effectiveTime/effectiveUntil，单向子集检查）
      账本样例截面 → 目标存在而执行被拒（撮合前/后分界）
      每个被消费文件 sha256 → digests
    返回 {verdict, checks, gold, consumedReferences, digests, authorization, limitations, returnedReferences}
      verdict 上限 degraded（source_authorization_unproven）
```

测试侧从不拼接 Quant 私有目录：平台测试的全部断言来自模块应答；单元反例 H 另用 Python audit hook 证明"消费期间打开的 run 目录内文件 ⊆ 返回引用集合"。

## 5. 黄金基线与时间真实性

- 试点 `--audit` 实测：`96 决策时点 / 1,920 正目标 / 首 2019-01-11T15:00+08 / 末 2026-12-01T15:00+08`——与真实 #8 基线一致，无回退。
- `pilot8` 期望集（96/47,319/1,920/每期 20×4.75%/现金 5%/首末/1360 区间/500 成员/488 排名/600277.SH rank17/22-21-1）已注册在模块中，**仅供获准的真实证据通道使用**；本轮在平台上它对合成 run 明确拒绝，未以合成数据冒充真实黄金通过。
- 时间真实性：本轮没有把历史回放写成 forward，没有把 12-09 发布的版本伪装为 12-01 现场可用；`libraryValues.meta.publishedAt` 类防前视证据仍是上一轮的存档事实（本轮 verify 模式未调用该通道，如实列入 §7 未验证项）。

## 6. 状态分类（报告必须区分的七类）

| 状态 | 内容 |
|---|---|
| 源码可见 | store.py 三项修复与启动核验；`evidence.py` 消费者与 `PILOT8` 期望集；探针 verify 模式；入口门控与错误净化；`authorization` 语义与 FileRef 区别说明 |
| 合成测试通过 | 新增 26 项：`tests/unit/test_recommendation_m2a1.py` 12 项（A/B/C 全部反例+恢复语义）、`tests/unit/test_recommendation_evidence.py` 12 项（反例 A–J + 正例 + 期望集解析）、`tests/platform/test_recommendation_m2a.py` 2 项（合成隔离种子真实平台 + 默认不注册）。原有 187 项全部保持通过（合计 213） |
| 真实模块调用通过 | 真实 Market+Quant+Recommendation 三进程平台上，`read_run_materials` 经生成客户端真实调用并在模块内完成引用消费核验——**对象是合成种子**，因此归此类而非"真实历史核对"。上一轮对真实 #8 的调用链证据见 M2-A 报告存档，本轮未重复执行 |
| 真实历史内容核对通过 | 本轮以**本机只读独立对照**（试点授权用法，`scripts/strategy_recommendation.py` 同级别）复核：audit 96/1,920/首末日期；invocation 1,360 区间、2019-05-06 成分 500、排名 488⊆500、600277.SH rank17/0.0475、剔除 460 一致。此为对照工具级核对，**不等于**经公开模块通道的核对 |
| 原生重跑等价已验证 | 无（本轮目标外；试点断网重放记录保留在试点文档，未改动） |
| 尚未验证 | 真实 #8 经公开引用通道的逐项黄金核对；`read_run_table`（orders/rebalances 分页）在新种子上的复验（上一轮存档事实未重跑）；`format=file` 修复；`read_library_*`/`part=code/inputVersions` 在本轮种子上的行为；来源工作区授权；M2-B ranked 适配器、历史入库与查询 |
| 存在阻断 | ①真实黄金证据通道：无获准的真实样本/导出，真实黄金测试明确 skip（§8 方案待批）；②来源授权缺口（问题 G）：正式来源接入阻断，直至 Quant 侧提供可证明的授权事实或用户裁决 |

## 7. 测试与检查命令（真实运行结果）

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q -rs` | **213 passed**（基线 187 全保持；新增 26 全过；无 skip——平台测试已改为合成隔离种子，不再依赖生产基线开关） |
| 修复前（新回归先行） | `test_recommendation_m2a1.py`：**9 failed / 3 passed**（A 组 6、B 组 1、C 组 2；3 项通过的是"不过度撤销""enable 即恢复"等既有正确行为护栏） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0（模块无公共动作变化，契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation` | 2 texts; 0 shown untranslated; 0 dynamic; zh-CN 0 missing, 0 unused（`--strict` 亦通过） |
| `.venv/bin/python -B -m ruff check modules/recommendation/ tests/unit/test_recommendation_*.py tests/unit/recommendation_fakes.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`，与 G01 基线一致 |
| 全量回归 `.venv/bin/python -B pytest tests -n 4 -m 'not timing'` | 见 `output/recommendation-m2a1-full-regression.txt` 存档；失败逐项核对见 §7.1 |

### 7.1 全量回归逐项记录（命令：`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest tests -n 4 -m 'not timing'`，实测 18:48）

| 指标 | M1-final 基线（第二跑） | 本轮实测 | 差异说明 |
|---|---|---|---|
| failed | 22 | **22** | 逐名核对见下，全部落在既有类属；数量相同仅作线索，逐项核对如下 |
| errors | 40 | **40** | 全部为 agent 组 `httpx.InvalidURL: Invalid port ':1]'`（本机 `no_proxy=[::1]` 伪影，M1.2 起记录的环境问题） |
| passed | 2,357 | **2,383** | +26 = 本轮新增 26 项测试（12 store + 12 evidence + 2 platform），逐项吻合 |
| skipped | 436 | **435** | −1 = 原环境门控的平台探针 skip 消失（本轮该测试已重构为合成隔离种子、无条件运行，全部通过） |

本轮 22 条失败逐名（存档 `output/recommendation-m2a1-full-regression.txt`）：

1. uv/环境构建：`test_block2_quant_dl::test_rebuilt_pyqlib_wheel_contains_all_dl_fixes`、`test_third_party::test_extra_packages_get_their_own_environment`、`test_third_party::test_an_environment_that_cannot_be_built_says_what_is_missing`（后者 `FileNotFoundError: 'uv'`）；
2. PAC/代理：`test_market_network::test_pac_enabled_flag…`、`test_market_read_benchmark` ×2、`test_proxy_transports::test_uv_resolves…[http]/[socks]`（同为 `uv` 可执行缺失）；
3. workspaces 多进程关闭/重启/复制时序 ×4（`copying_a_closed_workspace`、`closing_a_workspace_stops…`、`a_stuck_module_is_restarted…`、`stopping_the_work_ai_asked_for…`，均 300 s pytest-timeout 时序）；
4. block1 并发 toasts 与活动停止 ×2；
5. 平台集成：`test_ai`（catalog）、`test_http`（error body）、`test_quant` ×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`；
6. 时序敏感组抖动 1 条：本轮为 `test_quant_model_check_run::test_a_check_waiting_behind_another_fetch…`——M1-final 基线记录的"两跑相差 1 条的固有抖动"（基线该条为 `test_recorded_changes`），同一组已记录时序敏感用例互换，非新增类属。

**推荐模块相关测试 0 失败**（存档文件中无任何 recommendation 命中）；不以"数量相同"单独断言无回归，以上为逐项核对结论。本轮未重新开启任何生产复制测试来换取绿色结果。

## 8. 生产数据导出最小方案（未执行，等待批准）

如独立审阅确认必须以真实 #8 复验公开消费链，建议的单次最小导出（一次、只读、有界、可校验、可清理）：

1. **来源**：仅 `qruns/run-33d4c144…/` 冻结目录中结果索引声明的 21 个工件 + `invocation.json` + `info.json` + `library-values.parquet`（合计约 25 MB，不含 bars/prices/stock-sessions 三张大表）；不读任何生产 SQLite。
2. **授权**：用户明确批准后，由用户（或获准脚本）在仓库外生成只读 tar，放入约定路径并附 sha256 清单。
3. **校验**：测试只断言清单内 sha256 与清单存在，不拼接生产路径。
4. **生命周期**：进入 git 忽略目录；验收完成后由用户删除；模块与测试不持久化任何绝对路径。
在批准前，真实黄金链路保持 skip/blocked 状态。

## 9. 实际修改文件清单

```text
modules/recommendation/backend/store.py                  # A/B/C 最小修复：启动核验（旧库停用+forward 撤租+token 递增）、
                                                         #   _validation_passed 证据自洽、_revoke_binding_leases 按 mode、
                                                         #   _known/_recall_sequence_floor（v4 迁移 + 启动核验两处接入）
modules/recommendation/backend/providers/evidence.py     # 新增：引用驱动只读证据消费者（报表按索引 title 识别、时点成分、
                                                         #   期望核验、digests、授权与 FileRef 语义、apply_limitations）
modules/recommendation/backend/providers/quant_probe.py  # verify 模式、describe_references/consume 移出事件循环
modules/recommendation/backend/entry.py                  # 探针默认不注册（env 门控）、输入校验、错误净化、verification 信封
modules/recommendation/parity.json                       # userOnly 说明同步（默认不注册、只读、无堆栈）
tests/unit/test_recommendation_m2a1.py                   # 新增：12 项 M1 反例回归（修复前 9 失败）
tests/unit/test_recommendation_evidence.py               # 新增：12 项证据消费测试（反例 A–J）
tests/unit/recommendation_evidence_fixture.py            # 新增：合成隔离 run fixture（零生产依赖）
tests/platform/test_recommendation_m2a.py                # 重写：合成种子 + 真实平台 + 模块内核验 + 双工作区 + 默认不注册
docs/strategy-recommendation-m2a1-report.md              # 本报告（新增；不改写任何旧报告）
output/recommendation-m2a1-full-regression.txt           # 全量回归存档（新增）
```

已跟踪文件修改：**零**。Quant、Market、Host、SDK、原策略、因子配方、回测输入绑定、运行记录、历史数据、定时器、试点脚本（`scripts/strategy_recommendation.py`、`scripts/csi500_momentum_study.py`）：零字节改动。上一轮证据存档 `output/recommendation-m2a/`：原样。

## 10. 原回测框架保护检查

- `git status --short --untracked-files=all`：仅未跟踪文件（整个 recommendation 模块、试点文档与测试均为既存未跟踪文件，本轮只增改这些未跟踪文件），无任何已跟踪文件改动，无 reset/clean/commit/push。
- 试点只读对照与试点保护测试（`tests/unit/test_strategy_recommendation.py`）全部通过，输出与 G01 基线逐项一致。
- 未启动真实回测、未触发行情补采、未发布因子、未改 autoUpdate、未重启生产服务、未指向生产数据目录开第二个 Host、未装定时器、未跨模块调私有 HTTP、未 import 其他模块私有实现、未读写生产私有 SQLite。
- 撮合、挂单、停牌、涨跌停、整手、手续费、复权、交易日历行为：未触碰（本轮全部改动位于 recommendation 模块私有存储与其测试）。

## 11. 需要修改上游模块的最小提案（均未批准、未实施）

1. **来源授权（问题 G）**：`read_run`/`read_run_materials` 响应增加只读派生字段 `workspaceOwned`（或新增 `read_run_access` 只读动作）；详见 §2.6。影响：零行为变化、向后兼容；不批准则 Recommendation 正式来源接入维持阻断。
2. **真实黄金证据通道（问题 D）**：批准 §8 的单次只读导出方案；不批准则真实黄金核对维持 skip，公开消费链的"真实历史内容核对"保持未验证。
3. （沿袭，无新增）P1 `read_run_evidence`、P2 `format=file` 空 struct 修复、P3 停牌证据、P4 任务归属：维持"未批准、未修改"。

## 12. git status --short --untracked-files=all

HEAD 仍为 `b17ccf3`，已跟踪文件零改动，以下为报告写入后的实测输出（全部为未跟踪文件）：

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
?? tests/unit/test_recommendation_store.py
?? tests/unit/test_strategy_recommendation.py
```

与轮初相比仅新增本轮交付文件（evidence.py、三个测试文件、本报告、全量回归存档）；其余为上一轮既存未跟踪文件，本轮未改动。`output/` 与 `data/` 为 git 忽略目录，不在列表内；`output/recommendation-m2a/`（上一轮存档）原样保留。

## 13. 停止点

M1-Fix 与 M2-A.1 交付完成，在此停止等待独立审阅者验收：不进入 M2-B、不开发日榜、不开发 UI、不安装调度器。验收关注建议：①A/B/C 反例在修复后代码上的双连接/双库复跑；②反例 H 的"不回私有目录"证明（audit hook + `consumedReferences ⊆ returnedReferences`）；③来源授权缺口与 §11 两个提案的裁决。
