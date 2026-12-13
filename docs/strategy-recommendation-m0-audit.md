# 多策略荐股系统｜M0 只读核查报告

2026-12-12 · 依据 `docs/strategy-recommendation-implementation-v1.md` §2、§10 执行 · 状态：M0 经独立审查有条件通过；本版已按审查意见修订（§1-1/2/3/5、§3-A/B/C、§5-E1、§6-A/B、§8），修订后作为 M1 的执行基线。
本轮**只读**：未修改任何已跟踪文件，未启动/重启生产 Host，未触发行情抓取，未启动任何回测运行，未写任何用户对象或库版本。新增文件仅本报告。

## 1. 结论摘要

**总体可行，无架构级障碍。** 三视图（watch / decision / simulation）所需的证据面，绝大部分可仅凭 Quant / Market 已声明的公开契约取得；试点脚本的保护措施与 G01 基线全部复核通过。存在 **3 项 M2 前必须解决的证据缺口**（完整排名通道、停牌一等证据、#1 撮合前决策证据）与 **3 项 M4 前必须解决的运行前提**（独立滚动信号版本、每日冻结成本、无隐式补采实测），另有若干实现约束。最小兼容扩展提议 4 条，见 §8；**均未批准，未获批准不修改 Quant / Market**。

关键澄清（纠正旧记录的推断空间）：

1. `quant.read_run_materials` 的 MCP 失败是 **AI 答案 20,000 字符上限**（实测报错 `The answer has 248064 characters`），不是模块通道限制。实际载荷约 218–248 KB，远小于模块间帧上限 16 MiB（`sdk/talyx_sdk/wire.py:22`）。载荷小于帧上限只是必要条件：**模块间生成客户端真实取回全量 materials 尚未实测**，列为 M2 首项验证——不能以 MCP 限制推断模块客户端不可用，也不能以载荷体积推断已验证。
2. materials 返回的是**指向 Quant 私有数据目录的绝对路径**（`paths: {相对路径: 绝对路径}`），不是平台 FileRef（无 sha256/bytes/生命周期）。M2 必须先验证公开返回的物料引用能否在契约允许范围内使用；**禁止自行拼接 Quant 私有目录**（试点脚本的私有路径只读读取仅作独立对照，不构成正式通道）。见 §8-P1。
3. **完整 `Signal ranking`（47,319 行）目前没有已验证的公开通道**：公开表枚举不含 ranking（【代码可见】）；`rebalances` 摘要只给 `targets.largest`（前 10）+ `names` 计数；`format:"file"` 在 rebalances 上崩溃（空 struct，本轮实测复现）。唯一候选公开途径是 materials 物料引用，其可用性待 M2 实测（见第 2 条）；在此之前 G01 全量验收不可宣称可达。
4. `read_library_values` 的 `asOf` 按 **`availableAt`** 过滤，不校验版本实际发布时点：实测 asOf=12-03 仍返回 `recordedAt=12-09` 的行。就绪门禁必须自行比对 `meta.publishedAt` ≤ 输入封存时点。
5. （初版第 5 条撤回）库版本发布时点**无冲突**：初版把 `read_library_item` 返回的 epoch 毫秒误换算为另一时点；`1796781967154` 即 `2026-12-09T02:06:07.154Z`，与 `read_library_values.meta.publishedAt` 一致。防前视检查保留：`publishedAt` ≤ 输入封存时点，且逐行核对 `recordedAt`。

## 2. 基线与工作树

- 分支 `main` @ `b17ccf3`（Record the dividend library root cause and its daily-carry fix），与设计基线一致。
- 未跟踪文件 6 个，与 v1 §2.1 记载一致：`STRATEGY-RECOMMENDATION-PLAN.md`、`docs/handover-strategy-recommendation.md`、`docs/strategy-recommendation-implementation-v1.md`、`scripts/csi500_momentum_study.py`、`scripts/strategy_recommendation.py`、`tests/unit/test_strategy_recommendation.py`。无已跟踪文件改动。
- 生产 Host：system 级 `talyx.service`（127.0.0.1:8000），本轮仅通过 MCP/HTTP 调用 effects=read 的公开动作，未重启、未写入。

## 3. 能力矩阵

标注：【实测】= 本轮通过公开只读调用或本地只读读取验证；【代码可见】= 契约/实现可核对；【未验证】= 留待后续阶段。

### A. Quant 原生证据读取（公开通道）

| 能力 | 声明位置 | 调用方式 | 实际响应（字段/单位） | 副作用 | 完整性 | 结论 |
|---|---|---|---|---|---|---|
| run 摘要与指标 | `entry.py:515-531`，契约 RunSummary | `quant.read_run {runId, part}` | state/numbers（比例为小数）/tested{start,end}/requested/symbols{set,used,dropped}/settings；parts: statistics, orderStats, account, code(分页)… | read | 【实测】#8 摘要：6.82%/0.2392/-27.98%/375，tested 2018-01-01→2026-12-06（bars 止），requested 止 2026-12-07 | **可用**；orderStats 给 1851 单全量状态与 7 拒单明细（含原因原文） |
| 订单/成交/调仓表（分页） | `entry.py:534-547`，`public_runs.py:483-620` | `quant.read_run_table {runId, table, filter, start/end/date, limit≤500, cursor}` | TablePage{columns[带单位], rows, total, nextCursor}；orders 1851 行可分页 | read | 【实测】rebalances(only=all) 共 96 行，但 `targets` 只有 `largest`(前10)+`names` 计数 | **部分可用**：模拟执行证据足够；调仓目标只有 Top10 摘要 |
| 整表 Parquet 文件 | `public_pages.py:38-57` | `read_run_table {format:"file"}` | TableFile{file:FileRef{path,sha256,bytes}, columns, total} | read（写一次临时件→hand_over） | 【实测】rebalances 报 `ArrowNotImplementedError: Cannot write struct type 'ranks' with no child field`，execution=failed | **损坏**（仅 rebalances 表）；daily/orders/trades 未测（M2 验证） |
| 冻结产物索引与路径 | `entry.py:550-556`，`run_materials.py` | `quant.read_run_materials {runId}` | Materials{state, settings, metrics, dataTo, paths{1219 项，约 218KB}, data{barsPath, infoPath}} | read | 【实测】MCP 通道 20k 上限拒绝；载荷 218–248KB < 16MiB 模块帧上限 | **【代码可见+待实测】模块间客户端取回全量 materials 待 M2 真实验证**。paths 是 Quant 私有目录绝对路径，非 FileRef：必须先验证物料引用在契约允许范围内的使用方式，禁止拼接 Quant 私有目录（§8-P1） |
| 完整排名 `Signal ranking` | 产物 `output/python/*/report-17.parquet`（47,319 行） | 公开表枚举不含 ranking；唯一候选公开途径是 materials 物料引用（待 M2 验证） | — | — | 【实测+代码可见】 | **缺口 A1**（未验证前不得宣称全量可达；禁止拼接私有目录） |
| 调仓账本全量（含完整 targets JSON） | `output/strategy/rebalances.parquet`（96 行，列含 targets/actual/orders/unfilled） | 无公开动作（同上） | — | — | 【本地只读核对】 | **缺口 A1**（试点脚本经私有路径读取，仅作对照） |
| 冻结源码 | `read_run {part:"code"}`（分页） | `quant.read_run` | files[{file, text}] | read | 【实测】strategy.py 全文可读 | **可用**；sourceDigest 证据可公开取得 |
| 冻结源码摘要/版本指纹 | run 记录 `code.digest`、`recipe{engine,lockDigest,pythonVersion}` | 私有记录（公开 read_run 不含 digest） | — | — | 【代码可见】 | 灰区；P1 提案可提供冻结摘要 |
| 库值精确查询 | `entry.py:655-666` | `quant.read_library_values {versionId, start=end, symbols, field, asOf, format}` | rows{date, symbol, instrumentId, field, value, availableAt, recordedAt} + meta{versionId, state, publishedAt, producedByRun} | read | 【实测】start=end=2026-12-01 → total=499（缺 1 只，499/500 反例复现）；start=2026-12-08 → 0 行（标签精确） | **可用**；点查必须 versionId+start=end |
| 库条目/版本配置 | `entry.py:636-644` | `quant.read_library_item {name}` | versions[]{versionId, state, auto, publishedAt, rows, cursor, pub{rank_ic…}, users[{how:"research, pinned"}], origin} | read | 【实测】#8 条目 auto=false；users 标注 pinned 策略 | **可用** |
| run 完成/失败/发布事件 | `entry.py:71-84` streams | 订阅 `quant.research_facts` / `library_facts`（cursor+trigger） | 事实流，可从 cursor 续读 | read | 【代码可见】 | **可用**：荐股触发面首选 |

### B. 隔离运行能力（Quant 公开动作）

| 能力 | 入口 | 语义与证据 | 副作用 | 结论 |
|---|---|---|---|---|
| 隔离研究副本 | `quant.create_object {copyOf, name, data, params…}`（`entry.py:267-289`） | **copyOf 复制的是对象当前状态，不是历史冻结 run**；副本上的 run 写 pin 只写副本（`object_runs.py:713-719 pin_inputs`） | write（新对象） | **可复用，但接入有强制条件**：以基线 run 为决策基准时，必须核对副本的冻结源码、参数、设置、因子绑定（含钉版）、引擎指纹与基线 run 的一致性；不一致即视为新版本，须重新验证，不得沿用基线验收结论 |
| 冻结基线上的窗口运行 | `quant.start_sweep {objectId, of:<runId>, axes:[@period]}`（`public_inputs.py:332-337`，`object_sweeps.py:310-312`） | **`of` 要求 source run 属于同一 objectId**（`object_sweeps.py:310-312` 校验 `source.objectId == 调用对象`），因此**不能在副本对象上使用原对象的 sweep 基线**。隔离用法只能是：副本对象先运行产生自有基线 run，再对该副本自身的 run 做窗口 sweep。在原对象上 sweep 会把 sweep/case 记录写进用户可见的 run 历史 → 不构成隔离命名空间 | write+code（运行） | **修正初版判断**：sweep `of` 不是跨对象隔离通道；原有限制不变（生产不得在用户对象上启动 sweep）。sweep 的数据复用机制本身（`prepared_source` 复用父 run 冻结 bars、单元格仅窗口叠加、不触 Market）仍然成立，但仅适用于同一对象 |
| 截止 D 的前向运行 | 副本对象 + 显式 `data.until=D` + `start_run` | `until` 显式则不触发 `resolve_latest` 截短（`object_runs.py:555-558`）；`prepare_reusing` 仅同设置复用（`object_data.py:756-765`），新窗口→新冻结 | write+code | **可行**；成本见 §6-E5 |
| 数据准备是否隐式抓取 | `market_capture.py:75-99` | `fill=missing`（只补缺失）→ export `fill=none` → 修订号前后校验，变化则重试 3 次后 `conflict`（#8 的 000600.SZ 案例） | 可能 external（仅缺失时） | **修订一致性有保障**；但**运行前的 Market 覆盖检查不能保证 Quant 运行路径不触发隐式补采**（`fill=missing` 由 Quant 在数据阶段自行判定）→ **阻断项 B3**：M3/M4 必须在隔离环境实测「数据已齐时 run 全程零 Market 抓取任务」，未实测通过前不得宣布生产打通 |
| 启动/查询/取消 | `start_run`（返回 runId 立即）、`read_run`、`cancel_run`（`object_runs.py:863-894` stop.request 优雅停+120s 兜底） | 事件 `object_run_changed` 可订阅；策略运行进全局内存预算队列（`object_runs.py:483-486`） | write+code | **可用** |
| 关联键/幂等 | 平台 tasks 无 correlationKey（`host/records.py:43`）；Quant run 记录有 `callId/callOrigin`（内部；公开 read_run 不含） | — | — | **自建**：requestKey + 日槽位 + 本模块存储（§6-E7） |
| 任务归属区分 | run 记录 `callOrigin`（本轮基线=ai）；平台 Task.module 字段 | 公开面不暴露 run 的 callOrigin | — | 灰区；用「只运行自有副本对象」+ 自建关联兜底 |

### C. Market 数据就绪证据（公开通道）

| 能力 | 入口 | 实测样例 | 结论 |
|---|---|---|---|
| 交易日历 | `market.calendar.sessions {calendarId, start, end}`（`calendars.py:142-166`） | 【实测】XSHG 2026-11-30→12-12：evidence=verified，covered 1991-01-02→2027-12-31，ISO 开收+breaks+short；闭市日不入序列 | **够**；窗口 ≤3660 天；coveredUntil 外=unknown 当未定 |
| 精确覆盖/修订号 | `market.read_coverage {symbols, data, timeframe}` | 【实测】510300.SH 1d：local.range/rows/gaps(reason)/`revision=4`/`publishedThrough=2026-12-12T05:53:52Z`/status；`market+symbols` 混用报 invalid_input | **够**；注意 market 与 symbols 互斥 |
| 禁补采读取 | `market.read_series {fill:"none"}`、`market.read_research {fill:"none"}`、`market.export {fill:"none"}`；**`read_data` 无 fill 参数，恒补采**（>50 请求报 fill_too_large） | 【代码可见】`$defs/ReadSeries`/`Research-Input` fill 枚举 none/await | **可用**；荐股一律 fill:"none"，禁裸调 read_data |
| 成分时点 | `market.read_research {data:"members", index:{symbol, at}, asOf}` | 【实测】000905.SH：knownAt/start/end/weight/unmapped=0/meta.revision，total=500 | **结构够**；中证500 knownAt 粒度（Baostock 源）M3 实测 |
| 公司行动/复权因子 | `market.read_research {data:"actions"|"factors", asOf}` | 【代码可见】CorporateAction 含 effectiveTime/publishedAt/exDate 等 | **够** |
| 停牌证据 | 无一等公开查询；仅 `Gap.reason="halted"` 间接 + `instruments.terms` 的 priceLimitEvidence 文本含 "(ST)"（仅 Baostock 源有 st_history） | 【代码可见】contract:3114 | **缺口 A2**：无明确停牌证据时，readiness 一律归类 `unknown_missing` 并**阻断受影响通道**；**不允许**凭缺行情、日历空档或 ST 文本推断停牌（v1 §5.2-4）。修复途径 P3（未批准） |
| 采集任务 | `market.fetch`（taskId）→ `platform.tasks.get`；`market.downloads {op:list/cancel/resume, jobId}`；FetchResult{failures≤20, failureCounts, state: completed/interrupted/cancelled} | 【代码可见+交接记录】fetch 只补缺失、断点续跑、同 key 同 workspace join | **够**；平台终态仅 4 值且留存 1 小时；Download.state 契约未枚举（勿穷举匹配） |
| 数据源与配额 | `market.read_source`（requestUsage/SourceCoverage/concurrency） | 【代码可见】 | **够**（错峰判断用） |
| 财务数据 | `market.read_coverage {market:"CN", data:"financials"}` | 【实测】0 行 | **#7 阻断复现**（保持） |

### D. 平台、通道与文件机制

| 项 | 事实 | 证据 |
|---|---|---|
| 模块间客户端 | `modules/quant/public/python/client.py`：`QuantClient(ctx).read_run_materials(...)`；示例 `modules/chart/backend/marketdata.py:10,44` | 【代码可见】 |
| 帧上限 | 模块↔Host 16 MiB（`wire.py:22`）；窗口桥 32 MB；MCP/AI 答案 20,000 字符（实测报错） | 【实测+代码可见】 |
| FileRef | `{path, sha256, bytes}`；提供方 `hand_over` 保留 24h；消费方必须 `keep` 硬链接（`runtime.py:167-193`）；平台无读取 API，按 path 本机直读+校验 | 【代码可见】 |
| 平台任务 | `tasks.start/get/cancel`；终态 running/completed/failed/cancelled；**无 correlationKey**；终态仅存 3600s（`host/records.py:24`）；Task.module 标注发起模块 | 【代码可见】 |
| 模块数据域 | `ctx.platform.storage()` 分配模块自有目录（`entry.py:104` 模式） | 【代码可见】 |
| 边界强制 | `scripts/checks/check_boundaries.py`：模块只能 import 他模块 `public/`；import 即须在 requires 声明；required 禁环。运行时 `host/app.py:404-419`：origin=module 调他模块能力须 requires；callers 白名单 | 【代码可见】 |
| 最小模块模板 | `examples/example_addon`（manifest 19 行 + 5 行 entry.py）；manifest v5 必填 manifestVersion/id/name/version/entries；推荐 `requires {"quant":{}, "market":{}}` | 【代码可见】 |
| 私有路由 | 挂 `/m/<id>/`，不进契约/AI 目录；需 `parity.json` 映射 | 【代码可见】 |

## 4. 已复核的基线证据（G01/G02/G03 现状）

- 试点 audit：【实测】`96` 个接受时点、`1,920` 正目标、首 `2019-01-11T15:00+08`、末 `2026-12-01T15:00+08`——与 G01 全部吻合。
- `Signal ranking` 47,319 行、96 个截面；`Signal rebalances` 报表 96 行；调仓账本 96 行（列含 targets/actual/orders/unfilled）；冻结信号 948,056 行（=钉版行数）。均在本地只读核对。
- orders 1851（1844 Filled / 7 Rejected）、trades 375：公开 `read_run part=orderStats` 实测吻合（含 600277.SH 2019-05-06 拒单原因原文 "No bar: halted or not trading, the position is kept."——G02 反例可公开复核）。
- 12-01 决策 / 12-09 发布反例：【实测】`read_library_values {versionId:"ver-5165bcf4042e", start=end=2026-12-01}` → 499 行，`availableAt=2026-12-01T07:00Z`、`recordedAt=2026-12-09T02:06:06.714Z`、`meta.publishedAt=2026-12-09T02:06:07.154Z`、`producedByRun=run-b8b4b31b…`。
- `tests/unit/test_strategy_recommendation.py` + `tests/governance/test_boundaries.py`：【实测】全部通过（8 passed）。

## 5. 已识别的实现级风险与待裁决项

- **E1（撤回）**：初版把 `read_library_item` 返回的 epoch 毫秒 `1796781967154` 误换算为另一时点；实际即 `2026-12-09T02:06:07.154Z`，与 `read_library_values.meta.publishedAt` **一致**。库版本发布时点读数无冲突，无需裁决。防前视门禁保留：`publishedAt` ≤ 输入封存时点，且逐行核对 `recordedAt`（见 E2）。
- **E2 asOf 语义**：按 `availableAt` 过滤，不校验版本发布——荐股不得以 asOf 代替发布时点门禁（§1-4）。
- **E3 `resolve_latest` 截短**：`until="latest"` 按信号止日截短（`object_runs.py:683-688`）。荐股一律显式 `until=D`。
- **E4 `pin_inputs` 自动回写**：run 会把解析出的 pin 写回**运行对象**（`object_runs.py:607-608,713-719`）。绝不能用用户原对象启动每日 run；副本对象可接受。
- **E5 每日冻结成本**：#8 全历史运行实测 `prices` 阶段 1627.6s（含 1180 标的抓取，最坏情形）、峰值内存 ~7.0GB、冻结产物 ~350MB（bars 116 + prices 129 + stock-sessions 103）。`prepare_reusing` 只复用完全相同设置；每日 `until=D` 变化 → 每日新冻结。M4 需实测「Market 已有数据、无抓取」时延；超次日有效窗口先测瓶颈，增量引擎属 P2。
- **E6 `sweep` 记录归属**：`start_sweep`/case 运行挂在调用对象的 run 历史；虽不改对象设置/代码，但出现在用户可见历史。生产仅用副本对象。
- **E7 无 correlationKey/终态 1h**：幂等（slot+requestKey）、认领、及时取结果全部自建（v1 §6.3 设计成立）。
- **E8 平台 code 调用不做 requires 检查**（`host/app.py:404-414` 仅 origin=module 检查）：荐股不给策略代码发 run token 即可规避；记录在案。
- **E9 库条目 users 公开可查**（`research, pinned`）：注册来源关系/依赖审计有公开证据面。

## 6. 阻断项（分级）

**A 组——M2 前必须解决**

- **A1 完整排名与调仓账本缺已验证的公开通道**：公开表枚举无 ranking；rebalances 摘要只到 Top10；format=file 对 rebalances 损坏。唯一候选途径是 materials 物料引用——M2 首先验证其契约内可用性（含大小/生命周期/权限限制），禁止拼接 Quant 私有目录；若验证不可用，则按 v1 §2.3 走扩展提案审批（P1/P2，均未批准）。未解决前 M2 按 §10 交付「已验证部分 + 缺口清单」，G01 全量验收不可宣称可达。
- **A2 停牌无一等公开证据**。按 v1 §5.2-4：**无明确停牌证据一律 `unknown_missing` 并阻断受影响通道**；不允许以缺行情、日历空档或 ST 文本推断停牌。修复途径 P3（未批准）。
- **A3 #1 冻结产物无撮合前决策证据**：`run-dbd4d13bb3…` 产物只有 orders/fills/positions/trades 与 native reports，无 decisions/ranking/rebalances 报表。#1 的 decision 通道按 v1 §4.3 只能降级（`execution_only`，订单/持仓级证据）；不能从均线另写逻辑。**注意：任务归属字段（P4）不解决此缺口**——它只能区分发起方，不能产生撮合前决策证据；此缺口与 P1 类证据通道扩展才相关。

**B 组——M4 前必须解决**

- **B1 独立滚动信号版本**：原版钉版 `ver-5165bcf4042e`（auto=false，最后值 2026-12-08）不得打开 autoUpdate；日榜与原版决策各自需要独立配方与版本（写动作：create_object/start_run/publish_run，需授权）。
- **B2 前向运行成本与队列**：见 E5；另策略运行占全局内存队列（interactive）。
- **B3 无隐式补采能力待验证**：运行前 Market 覆盖检查不能保证 Quant 运行路径不触发隐式补采。M3/M4 必须在隔离环境实测「数据已齐时 run 全程零 Market 抓取任务」，并核对 Market 任务/配额记录；未通过前不得进入现场。

**C 组——实现约束（记录，不阻断）**

- C1 平台任务无幂等键、终态 1h；C2 read_data 不可禁补采；C3 FileRef 24h 需 keep；C4 MCP/AI 20k 不约束模块通道（16MB）；C5（撤回）库版本发布时点无冲突（见 E1）；C6 Host 无面板时的模块生命周期与 workspace 上下文【未验证，M6 实测】；C7 `calendar.sessions` 超过 coveredUntil 的 unknown 处理；C8 Baostock 配额/串行红线（荐股无独立下载器）。

## 7. #1 候选清单（须用户选定，不猜）

对象 `ff88ca23-8e08-4f9a-ab2f-7cf9b11fead2`「策略1 趋势过滤持有」（v3，自定义代码：MA(window) 趋势过滤，收盘上/下均线进出，标的 510300.SH，2018-01-01 起，资本 100 万，日线）：

| 案例 | runId | window | cagr | 状态 |
|---|---|---|---|---|
| 主案例 | `run-dbd4d13bb3e845798d8b2f05050197a2` | 200 | 4.094% | completed（对象 representative） |
| sweep | `run-32708ad7496244e8a92d5f027ee65903` | — | — | completed，of=主案例 |
| sweep#1 | `run-869632520a654082b68216db69c67b31` | 100 | 1.051% | completed |
| sweep#2 | `run-b861ce0945ca4db6926615f0c42052cc` | 120 | 1.111% | completed |
| sweep#3 | `run-8baa1d019b1542818c56630eaca2964e` | 150 | 1.175% | completed |
| sweep#4 | `run-5ca88f5388684587b7927be501dfb3b3` | 180 | 3.156% | completed |
| sweep#5 | `run-9e714bff8fd34272b535cbb9204fdd62` | 200 | 4.094% | completed |
| sweep#6 | `run-352951610c834fcb823485d2c2f5537e` | 220 | 3.899% | completed（报告速览 case「3.90%」对应此格） |
| sweep#7 | `run-3d7844c10cd9445b8bbba56a8f1cb10c` | 250 | 2.409% | completed（报告速览 case「2.41%」对应此格） |

冻结源码语义（`source/strategy.py`）：仅订单级证据（市价单 tag `entry:trend_up` / `close(reason="trend_down")`），无目标/信号报表——与 A3 一致。冻结 code digest：`63de94cde3fd5464a1a6af868612b063f8a29bdb68fd9b3a80ce5169ba7104ba`。

其他策略定位（供 M5）：#4=`50ff4d59-dfbf-468b-98d2-c3d38c2e5870`（v5，钉版 `ver-5e9bf92caa76`，有效 run `run-3bd8aa96555e4bacbf365051652e4582`，因子公式 `TResample(-($close/Ref($close,20)-1), "1m")`——负号在因子内，日榜派生禁止重复取反；冻结源含 5 天无事件撤单防护，撤单传 `client_order_id`）；#8 存在旧草稿对象 `c0f681f2-…`（v1）与基线 `eee4c390-…`（v2）两份，绑定必须用后者；#6=`6aff3b7a-…`（半年换仓，钉版 `ver-1d3d7750215a` expired+钉版，勿动）；#5=`febf2aa1-…`（港股，显式 30 只池）；#10=`1e92eb9c-…`（目标波动率仓位，exposure 适配器）；#7 无对象（financials=0 行，保持阻断）。

#8 冻结处理配置（日榜配方 `lowvol-daily-v1` 必须逐项等价，来自发布 run `run-b8b4b31b…` settings）：`neutralize=industry+size`、`scale=zscore`、`extremes=mad3`、`demeaned=true`、`grouping={equal×5}`、`leaveOut={halted:true, newListings:true}`、holding 20、delay 1；公式 `TResample(Std($close/Ref($close,1)-1, 250), "1m")`。

## 8. 最小兼容扩展提议（提案；**截至本修订，P1–P4 均未批准，未获批准前不修改 Quant 或 Market 任何代码**）

按 v1 §2.3：每项为独立提交、只在能力所有方增加向后兼容动作、沿用现有声明/权限/任务/结果验证，不改变现有表结构或默认分页，并通过原调用方兼容、无新增隐式网络/写入、契约生成与回归。

- **P1（Quant，建议受理——决定 M2 能否全量验收 G01）**：新增只读 `read_run_evidence(runId, kinds, cursor, limit)`：仅 completed 且调用方可读的 run；kinds 白名单（如 `ranking`、`rebalances_ledger`、`decisions`、`source_digest`、`input_manifest`）；返回分页 TablePage 或 TableFile（FileRef，走 hand_over，绕开帧限制）；Quant 负责索引解析与路径校验。可附「冻结源摘要而非源码」。
- **P2（Quant，可与 P1 合并或独立）**：修复 `read_run_table format:"file"` 对空 struct（rebalances 的 `ranks` 列）的 Parquet 写出失败；不改变 rows 模式与现有列。
- **P3（Market）**：公开停牌状态查询（`read_research` 增加 `suspensions` kind 或独立只读动作）：按 instrumentId+日期区间返回状态与证据来源；数据仅 Baostock 有源，覆盖缺口如实标注。未落地前 readiness 对停牌一律 `unknown_missing` 阻断（A2）。
- **P4（Quant，可选）**：`read_run` summary 增补只读 `callOrigin/workspaceId`（或等价只读归属字段），供荐股区分自有任务。**仅解决任务归属，不解决 A3 的撮合前决策证据缺失**；不加则靠「只运行自有副本对象 + 自建关联」兜底。

## 9. M1 文件级计划（待批准后执行）

```text
modules/recommendation/
  talyx.module.json        # id=recommendation, requires{quant:{},market:{}}, panels.workspace, zh-CN
  backend/
    __init__.py
    entry.py               # Module("recommendation")、on_start(ctx)、私有路由挂载占位、ctx.platform.storage()
    domain.py              # schemaVersion=2 载荷、绑定/修订、jobState/outcome/validity 状态机、原因码、requestKey 规范化——纯函数
    store.py               # SQLite 于模块数据域：bindings/binding_revisions/day_slots/attempts/input_manifests/snapshots/
                           #   events/items/execution_events/outbox/audit_log；唯一键 (slot,requestKey)、(slot,revisionNo)；
                           #   短事务租约 + fencing token；迁移带版本
    registry.py            # 能力探测：冻结 run 材料 → FrozenEvidence/Capabilities；版本指纹（code/settings/engine digests）
    providers/__init__.py  # QuantPort/MarketPort/Clock 协议 + 生成客户端封装（QuantClient/MarketClient）+ 假 provider
    adapters/__init__.py   # ranked/timing/exposure 协议与合成 fixtures（本阶段只定义协议与假实现）
  locales/zh-CN.json
  public/                  # 仅 scripts/contracts/generate.py 生成
  parity.json              # 私有路由映射（若面板先行）
tests/
  unit/test_recommendation_domain.py    # G09 纯逻辑子集 + G10 状态语义 + 权重容差 1e-8 + requestKey 稳定性
  unit/test_recommendation_store.py     # G11 存储子集：迁移、租约、幂等、崩溃恢复、CAS
```

验收命令（仓库根，Linux 环境 `.venv/bin/python`）：

```sh
.venv/bin/python -B -m ruff check .
.venv/bin/python -B -m pytest -q tests/unit/test_recommendation_domain.py tests/unit/test_recommendation_store.py tests/governance
.venv/bin/python -B scripts/contracts/generate.py --check
.venv/bin/python -B scripts/checks/check_i18n.py --strict
```

M1 退出条件（§10）：G09–G12 的纯逻辑/存储部分通过；模块默认禁用；无生产接入，不显示任何成功推荐；边界/契约/i18n 检查通过。合成 fixtures 不依赖个人数据或联网。

## 10. 遗留未知项（如实标注）

1. Host 无面板时模块是否加载、如何取 workspace 上下文（M6 实测，§8-C6）。
2. `read_run_table format=file` 在 daily/orders/trades 上的实际可用性（M2 实测；rebalances 已证损坏）。
3. 中证 500 成员 knownAt 的实际粒度/深度（M3 数据门禁实测）。
4. 「Market 已有数据、无抓取」时的单日冻结时延（M4 实测）。
5. 双工作区隔离行为（G12）未实测——本轮只有单一工作区 `8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0`。
6. P1–P4 是否受理（用户/维护者裁决）。

## 11. 本轮探针记录（只读）

- 命令：`.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` → `{"decisions":96,"targets":1920,"first":"2019-01-11T15:00+08","last":"2026-12-01T15:00+08"}`。
- MCP 只读调用（effects=read）：`quant_list_objects`、`quant_read_run`（summary/orderStats/code）、`quant_read_run_table`（orders、rebalances rows/file）、`quant_read_run_materials`（20k 拒绝）、`quant_read_library_values`（×3，含 asOf）、`quant_read_library_item`、`market_calendar_sessions`、`market_read_coverage`（×3）、`market_read_research`（members）。全部命中预期，无写入、无抓取。
- 本地只读：`work-records.sqlite3`（mode=ro）17 对象/62 run 记录；run 产物 parquet 行数核对；materials 载荷体积测算（~218KB）。
