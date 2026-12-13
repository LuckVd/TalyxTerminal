# 多策略荐股系统｜M1 交付报告

2026-12-12 · 依据 `docs/strategy-recommendation-implementation-v1.md` §10-M1 与修订版 M0 报告执行 · 状态：完成，待独立审阅。
本轮新增文件全部为 `modules/recommendation/` 与 `tests/unit/recommendation_*`；**未修改任何已跟踪文件**（Quant、Market、Host、SDK、回测框架零改动），未运行真实策略、未触发补采、未动生产数据、未装定时器、未重启生产服务。

## 1. M0 修订内容（对应 8 条审查意见）

修订全部落在 `docs/strategy-recommendation-m0-audit.md`：

1. **publishedAt 换算错误**：实测 `1796781967154` = `2026-12-09T02:06:07.154Z`，与 `read_library_values.meta.publishedAt` 一致。E1 改为「撤回」条目并声明无冲突；§1 摘要第 5 条改写为防前视门禁保留（`publishedAt` ≤ 输入封存时点 + 逐行 `recordedAt` 核对）；C5 同步撤回。无遗留裁决项。
2. **materials 模块间客户端**：改为「代码可见 + 待 M2 真实验证」；删除「模块间可用」结论；载荷体积仅作必要条件说明。
3. **copyOf 语义**：§3-B 明确「复制对象当前状态，不是历史冻结 run」；新增副本接入强制条件——冻结源码、参数、设置、因子绑定（含钉版）、引擎指纹与基线 run 一致性核对，不一致即新版本须重验。
4. **sweep `of` 同对象约束**：§3-B 修正为「`object_sweeps.py:310-312` 要求 source.objectId == 调用对象，不能在副本对象上用原对象基线」；隔离用法只能是「副本先产生自有基线 run，再对该副本自身 run 做窗口 sweep」；原有限制（不得在用户对象上运行）不变。
5. **隐式补采**：新增阻断项 **B3**——运行前 Market 覆盖检查不能保证 Quant 不触发隐式补采，M3/M4 必须在隔离环境实测「数据已齐时 run 全程零 Market 抓取任务」。
6. **停牌推断禁止**：A2 与 §3-C 改为「无明确停牌证据一律 `unknown_missing` 并阻断受影响通道；不得以缺行情、日历空档、ST 文本推断」。该规则已作为 M1 领域代码落地（`classify_coverage`，见 §4）。
7. **A3 与 P4 解耦**：A3 增注「任务归属字段（P4）不解决撮合前决策证据缺失」；P4 描述同步限定。
8. **扩展未批准**：§8 标题明确「P1–P4 均未批准，未获批准前不修改 Quant 或 Market」；本轮未改任何 Quant/Market 代码。

## 2. M1 实际新增与修改文件

新增（共 14 个文件，全部新建）：

```text
modules/recommendation/talyx.module.json        # manifest v5：id=recommendation，requires{quant, market}，zh-CN locale
modules/recommendation/__init__.py              # 包标记
modules/recommendation/backend/__init__.py
modules/recommendation/backend/entry.py         # Module 声明 + on_start 打开本模块自有存储并迁移；无 action、无路由、无调度
modules/recommendation/backend/domain.py        # 纯领域逻辑（无 I/O）
modules/recommendation/backend/store.py         # 本模块独立 SQLite 存储
modules/recommendation/backend/providers/__init__.py   # QuantPort/MarketPort/Clock 协议 + FrozenEvidence/Capabilities/ReadinessReceipt
modules/recommendation/backend/adapters/__init__.py    # Adapter 协议（ranked/timing/exposure 按证据类型）
modules/recommendation/locales/zh-CN.json       # manifest name+description 译文（i18n 检查 0 缺失/0 未用/0 shown）
modules/recommendation/public/contract.json     # 生成物（scripts/contracts/generate.py 产出，--check 通过）
modules/recommendation/public/ts/types.tsx      # 生成物
modules/recommendation/public/python/client.py  # 生成物
tests/unit/recommendation_fakes.py              # 合成 fixtures + FakeClock（按审阅要求放测试目录）
tests/unit/test_recommendation_domain.py        # 领域单测（30 个用例）
tests/unit/test_recommendation_store.py         # 存储单测（11 个用例）
docs/strategy-recommendation-m0-audit.md        # 修订（见 §1）
```

修改：**无**（`git status --short` 仅新增未跟踪文件）。

## 3. 数据库结构与关键约束

SQLite（WAL，`PRAGMA foreign_keys=ON`，`busy_timeout=5000`，`isolation_level=None` + 显式 `BEGIN IMMEDIATE`），schema 版本表 `meta`，迁移带版本且单事务执行（逐语句执行避免 `executescript` 隐式提交破坏原子性）。表与约束：

| 表 | 关键约束 |
|---|---|
| `bindings` | PK `(workspace_id, binding_id)`；`activation` 默认 `disabled`（create_binding 强制，启用是显式后续动作） |
| `binding_revisions` | PK `(workspace_id, binding_id, revision)`；不可变 `config_json`+`config_digest`；复合外键→bindings |
| `day_slots` | `slot_id` 行 id 主键 + `UNIQUE(workspace_id, slot_id)`；业务唯一键 `UNIQUE(workspace_id, binding_id, revision, market, session_date, channel, mode)`；租约字段 `lease_owner/lease_token/lease_expires_at_ms`；`success_snapshot_id` 当前成功指针 |
| `attempts` | PK `(workspace_id, attempt_id)`；`UNIQUE(workspace_id, slot_id, attempt_no)`（同日多尝试按原始序号追加，永不覆盖）；复合外键→day_slots；`job_state` 变更经领域状态机校验 |
| `input_manifests` | PK `(workspace_id, manifest_id)`；`UNIQUE(workspace_id, slot_id, request_key)`；同 key 不同内容摘要→`nondeterministic` |
| `snapshots` | PK `(workspace_id, snapshot_id)`；`UNIQUE(workspace_id, slot_id, revision_no)` 与 `UNIQUE(workspace_id, slot_id, request_key)`；`content_digest`；`previous_snapshot_id` 前版指针；复合外键→day_slots |
| `snapshot_items` / `snapshot_events` | PK 含 `(workspace_id, snapshot_id, …)`；外键→snapshots |
| `execution_events` | PK `(workspace_id, event_id)`；外键→snapshots（重放去重的落点，M4 使用） |
| `outbox` / `audit_log` | outbox 事件随快照同事务写入，`delivered_at_ms` 去重；audit 记录 create_binding/add_revision/set_activation/ensure_slot/publish |

**工作区隔离**：所有查询与唯一键以 `workspace_id` 为首列；子表复合外键 `(workspace_id, slot_id)`；跨工作区读取一律 `not_found`（不存在「查得到但不可用」的中间态）。

**租约与 fencing**：`acquire_lease` 仅当无活租约或已过期时可取，fencing token 单调递增；`heartbeat`/`release`/`publish_snapshot` 均校验 token 与到期时间；过期被接管后旧 token 发布被拒（`lease_stale`）。绑定 `disabled`/`paused` 时 `acquire_lease` 直接拒绝（默认不启用任何荐股任务）。

**requestKey**：`sha256(canonical_json(语义输入))`；规范化规则——键排序、UTC 整数毫秒、集合排序、`NON_SEMANTIC_KEYS`（observedAt/publishedAt/receivedAt/generatedAt/attemptId/jobId/runId/tookMs/tempPath）剔除、NaN/Inf 拒绝、naive 时间拒绝；语义时钟（dataThrough、availableAt、版本发布时点、日历版本）**保留**在 key 中。同 key 同规范内容→返回原件；同 key 不同内容→`nondeterministic` 阻断；新 key→追加修订号。

## 4. 领域模型与状态机（domain.py，纯函数）

- 枚举：`JobState`（queued→checking→waiting_market/waiting_data→checking→running→validating→succeeded；blocked/failed/cancelled/unknown 终态）+ `assert_transition` 状态机校验；`Outcome`（selected/decided/no_event/skipped/empty/updated/unsupported）；`Validity`；`Channel`；`Mode`（forward/replay/backfill）；`CoverageClass`（valid/confirmed_suspended/insufficient_history/not_applicable/unknown_missing/invalid）；`ReasonCode`（v1 §5.4 全部 14 个）；`AdapterKind`；`Activation`（默认 disabled）；`Publication`（固定 research_only）。
- `BindingConfig`：冻结五要素（source/params/settings/engine/signalPins）必填校验；`to_dict/from_dict/digest` 往返稳定。
- `validate_snapshot_payload`：schemaVersion=2、身份字段齐全、channel/mode/outcome/validity/publication 枚举合法、sessionDate 严格解析、目标行 instrumentId 唯一、rank 唯一且为正整数、score/weight 有限数、weight∈[0,1]、direction 合法、reasonCodes 必须是已知码；`long_only_equal` 预算规则校验（正权重逐个 = 配置等权、正权重和 + 现金 = 1，容差 `1e-8`）。
- `classify_decision`：无事件→`no_event`；接受事件→`decided`（`targetCashWeight=1` 标 `explicitCash`，明确清仓是决策不是空集）；仅跳过→`skipped`；同时间戳双事件→`duplicate_event` 拒绝。
- `classify_coverage`：**只认显式证据**——None/缺行/日历空档/ST 文本/无证据的 suspended 一律 `unknown_missing`；有证据的 suspended 才是 `confirmed_suspended`（落实 M0 修订第 6 条）。
- `diff_watch`：仅同 workspace/binding/revision/channel/recipe/mode 可比（跨版本拒绝）；仅 `current+selected` 可作比较端点（失败日不当空集）；新增/退出/持续按 instrumentId 集合差与交；`rankChange = 前次名次 − 本次名次`（正数上升）；首次观察单独标记。

## 5. 测试命令与真实结果

全部命令在仓库根执行（Linux，`.venv/bin/python`）：

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -B -m pytest -q tests/unit/test_recommendation_domain.py tests/unit/test_recommendation_store.py` | **41 passed** |
| `.venv/bin/python -B -m pytest -q tests/governance` | **47 passed**（含边界反例、manifest 校验、parity） |
| `.venv/bin/python -B -m ruff check modules/recommendation/ tests/unit/test_recommendation_*.py tests/unit/recommendation_fakes.py` | **All checks passed** |
| `.venv/bin/python -B -m ruff check .` | 1 error——**基线既有**：`scripts/market_daily_update.py:169 B904`（该文件本轮未改动，ruff 版本对 `raise SystemExit` 的新判罚）；新增代码 0 违规 |
| `.venv/bin/python -B scripts/contracts/generate.py recommendation` | 生成 contract.json/ts/python 客户端 |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **OK**（全模块一致） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation` | **0 shown / 0 missing / 0 unused** |
| `.venv/bin/python -B scripts/checks/check_i18n.py --strict` | exit 1——**基线既有**：quant 1 missing（`packages.py:342` 深度学习文案，未触碰文件）、market 1 unused（zh-CN 旧键）；recommendation 归零 |
| `.venv/bin/python -B -m pytest -q tests/unit/test_strategy_recommendation.py tests/governance/test_boundaries.py` | **8 passed**（试点保护对照） |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`——与 G01 基线一致 |
| 全量回归 `.venv/bin/python -B -m pytest tests -n 4 -m 'not timing'` | 首跑 18m02s：**2265 passed / 22 failed / 435 skipped / 40 errors**。40 errors + 大部分 failures 是 shell 环境伪影（`no_proxy` 含 `[::1]` → `httpx.InvalidURL`，知识库已记载的坑）；剔除该环境项后仅重跑失败集（163 项）：约 150 项转为通过，**剩 13 项失败，全部与荐股模块无关**：`uv` 未安装（third_party ×2、proxy_transports ×2）、Windows-only 路径 `ctypes.WinDLL`（quant_dl wheel、market_read_benchmark ×2、block1 activity）、PAC 代理环境（market_network）、多进程关闭/重启时序（workspaces ×3）、并发时序（block1 toasts）。失败文件均不 import 本模块；本轮改动为纯新增文件，不含任何对既有测试的修改 → 判定为**基线/环境既有失败**，按要求如实记录、不屏蔽 |

G09–G12 中属于 M1 的部分与用例对应：G09=payload 校验族（NaN/重复/越界/预算/枚举/日期共 10 个拒绝用例）；G10=状态机 + classify_decision + classify_coverage + diff_watch（含失败日不当空集、跨版本拒绝、首次观察）；G11=迁移幂等、清单/快照幂等与 nondeterministic、租约过期接管、事务回滚（写盘失败中途→零残留且租约 token 不变）、同日多尝试保留；G12=双工作区同名隔离、跨域 ID `not_found`、修订 CAS 防串版本、停用/暂停禁止启动任务。

## 6. 原回测系统保护检查

- `git status --short`：**零已跟踪文件修改**；Quant/Market/Host/SDK/试点文件原样（新增仅 `modules/recommendation/`、三个测试文件、两份 docs）。
- 试点只读对照与单测全部复跑通过（数字与 M0 一致，见 §5）。
- 本模块没有任何对 Quant/Market 的调用代码：`providers/` 只定义协议；`entry.py` 只打开本模块数据域（`ctx.platform.storage()` 分配目录）下的 SQLite；无定时器、无后台任务、无通知、无面板路由。
- Host 发现时机：`host/catalog.py` 的 `discover()` 仅在 `host/app.py:288`（Host 启动序列）调用——**运行中的生产 Host 不会加载新模块目录**；若未来重启，模块将默认启用但为惰性（无 action/无任务/仅建自身存储），且契约已通过生成与治理校验。实际启用仍按 v1 §11 部署审批另行执行。
- G03 基线不变验证所需的原对象/钉版/历史结果未以任何方式触碰（本轮无任何 Quant 写动作）。

## 7. 未解决问题与 M2 建议

**未解决（均已在 M0 报告登记，M1 未扩大）**：A1 完整排名通道待 M2 验证 materials 物料引用的契约内可用性（P1/P2 未批准，不改 Quant）；A2 停牌证据缺失（P3 未批准；M1 已按 `unknown_missing` 阻断策略落地）；A3 #1 无撮合前决策证据；B1/B2/B3 属 M3/M4。

**M2 建议（按依赖顺序）**：
1. 在独立开发实例（`scripts.dev_host` + 独立数据目录）中实测：模块间 `QuantClient.read_run_materials` 真实取回、返回结构与大小上限、物料引用的使用边界——**禁止拼接 Quant 私有目录**。
2. 用同一冻结输入做「原运行 vs 提取结果」的原生对照骨架（G01–G04 的读取正确性部分），先证读取、不证重跑。
3. `read_run_table format=file` 在 daily/orders/trades 上的可用性实测（rebalances 已证损坏）；若 ranking 仍无通道，按 M0-P1 提案走审批，未批准则只交付已验证部分。
4. `create_object copyOf` 副本接入的强制一致性核对实现（冻结源码/参数/设置/钉版/引擎指纹 vs 基线 run），作为 registry 能力探测的一部分。
5. providers 真实现（生成客户端封装 + 错误映射 + 取消/超时约定）与黄金测试的显式启用开关（缺数据标未验证，不用 mock 顶替）。
