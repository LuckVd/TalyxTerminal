# 多策略荐股系统｜M2-A 真实公开接口验证报告

2026-12-12 · 依据用户任务书第二部分与 M1 最终收尾之后的审阅交接执行 · 状态：完成，待用户与独立审阅确认后停止。本轮为 **只读证据能力验证**：不实施每日滚动计算，不开发 UI，不安装定时任务，不做 M2-B 适配器实现。P1–P4 扩展均未批准，未修改 Quant、Market、Host、SDK。

## 1. 结论摘要

**Recommendation 模块 → Quant 已声明公开接口的真实模块间调用链已验证可用，#8 基线九类证据中八类可经公开契约完整取得（第 9 类"冻结策略配置与版本证据"仅缺公开的代码/配方摘要字段），黄金基准全部核对通过。**`quant.read_run_materials()` 经生成客户端在真实双进程平台上成功返回完整物料引用（1,219 项，约 385.7 MB），此前 MCP 20k 字符上限造成的"不可用"判断正式关闭。`format:"file"` 整表文件通道对 rebalances 仍然损坏（本轮实测复现 `ArrowNotImplementedError`，P2 未实施）。发现一项权限事实：**按 runId 的公开只读读数不按工作区过滤**（详见 §3.4）。隔离环境缺少的能力（公开的代码/配方摘要字段）如实列为缺口，不做绕过。

**明确不声称**：未证明原生重跑等价；未具备每日荐股能力；历史读取正确 ≠ 前向运行正确。

## 2. 验证方法：隔离环境与有界种子

- **真实平台**：`tests/platform/harness.py` 的多进程真实平台（本进程 Host + 每模块独立 Python 进程），加载**真实** `modules/market`、`modules/quant`、`modules/recommendation`（符号链接运行仓库代码），数据目录指向 pytest 临时目录。**未启动指向生产数据目录的第二个 Host，未重启生产服务**。
- **有界种子**（全部记录在测试写入的 `m2a-seed-manifest.json`，已存档于证据链）：生产 Quant 存储中仅复制 ①`records` 表 2 行（#8 对象 + 基线 run 记录，逐字复制）；②`qruns/run-33d4c144…/` 该 run 自己的冻结产物目录（整目录 388,659,888 字节，其中 1,219 项 parquet/json 物料引用合计 385,748,667 字节）；③钉版 `ver-5165bcf4042e` 的库行（items/versions/value_files/days/summaries/occupancy 共 6 表的该版本行）与其 9 MB 值文件。**未复制整个生产数据库**；所核对文件逐一断言与生产原件 sha256 字节一致。
- **真实调用链**：Recommendation 模块进程内的探针（`modules/recommendation/backend/providers/quant_probe.py`）构造生成客户端 `modules/quant/public/python/client.py` 的 `QuantClient(ctx)`，经 Host 桥接到 Quant 进程。不是 MCP 调用，不是 mock，不是直接调后端实现；理论帧容量不作为通过依据——调用真实发生且响应真实返回。
- **红线遵守**：探针只调用声明为 `effects=read` 的公开动作；只打开 `read_run_materials` 返回的引用路径；未拼接 Quant 私有目录、未读 Quant/Market 私有 SQLite、未跨模块 import 私有实现、未调用私有 HTTP 路由、未借 Notebook/代码执行绕过；`source/`、`common/` 等引用之外的相邻文件一律未触碰（测试断言引用清单中不存在这些前缀）。
- **环境事实**：本机 shell `no_proxy` 含 `[::1]` 会使 httpx 抛 `InvalidURL`（M1.2 全量报告已记录的伪影）。测试在进程内移除该一个条目后运行；模块间调用本身走平台管道，与 HTTP 代理无关。

## 3. 核心验证任务逐项结果

### 3.1 真实模块间生成客户端 `QuantClient.read_run_materials()` — 【真实模块间调用通过】

- 调用：`await QuantClient(ctx).read_run_materials({"runId": RUN_ID})`，Recommendation 进程 → Host → Quant 进程，响应经 SDK 校验返回。
- **MCP 限制 ≠ 模块通道限制** 得到实测确认：M0 记录 MCP 因 20,000 字符答案上限拒绝（载荷约 218–248 KB）；本轮同一调用经模块通道成功，远小于 16 MiB 帧上限。
- 响应结构（契约 `Materials`）：`kind/object/runId/number/state/settings/metrics/dataTo/failure/paths/data` 全部按契约返回；`state=completed`，`object=策略8 中证500低波动 Top20（月）`，`dataTo=2026-12-07`。

### 3.2 实际响应核对 — 【真实历史数据核对通过】

| 维度 | 实测 |
|---|---|
| 数据大小 | paths 共 **1,219 项**（1,210 parquet + 9 json），合计 **385,748,667 字节 ≈ 385.7 MB** |
| 完整物料清单 | run 冻结目录内全部 `.parquet`/`.json`：`bars/prices/stock-sessions/library-values/info/invocation` 顶层产物、`output/python/…/report-0..17`、`output/strategy/*`、`output/result-index.json`、`output/data/index-exclusions.parquet`（460 行）、`named/` 下的 zip **不在**清单（物料仅 parquet/json） |
| 工作区权限 | 见 §3.4 发现：runId 定向读数不按工作区过滤 |
| 文件引用授权范围 | `files_of()` 恰为 run 目录下 parquet+json，**排除 `source/` 与 `common/`**（冻结源码经 `read_run part="code"` 通道另行提供，见 §3.3）；引用之外的文件未读 |
| 文件生命周期 | **物料引用不是平台 FileRef**：无 sha256/bytes/24h `keep()` 语义；它们是 run 自身的冻结产物，随 run 记录存续。FileRef（`hand_over`，24h）只用于另一条通道——整表文件导出（本轮实测其对 rebalances 损坏，见 §3.3） |
| 可读取的报告种类 | 经引用可读：Signal ranking（report-17）、Signal rebalances（report-16）、orders/fills/trades/positions/account 等 18 张原生报表、调仓账本、冻结信号、ID 映射（info.json）、指数剔除表、结果索引；**`data` 便捷指针（barsPath/infoPath）对该 run 为 `null`**（记录无 `data.key` 且无 `data/` 子目录），bars/info 仍在 `paths` 中可达 |

### 3.3 九类证据判定（问题 3：能否经公开契约获得）

| 证据 | 判定 | 公开通道与实测 |
|---|---|---|
| Signal ranking 完整排名 | **可取得** | 物料引用 `output/python/001---8---500----Top20---/report-17.parquet`：47,319 行（ts_available/instrument/rank/value/weight） |
| Signal rebalances 原始决策 | **可取得** | `report-16.parquet`：96 行，`state=rebalanced × 96`，含 ts_available/reason/version |
| 完整目标权重 | **可取得** | report-17 `weight` 列（正值 1,920 个）＋账本 `targets` JSON（每期全量，含显式 0 权重） |
| 原始调仓账本 | **可取得** | `output/strategy/rebalances.parquet`：96 行；`at/targets/ranks/values/actual/orders/count/unfilled/skipped`（JSON 字符串列需解析） |
| 冻结因子信号 | **可取得** | `library-values.parquet`：**948,056 行**（name/instrument/field/value/version/ts_event/ts_init） |
| 冻结股票 ID 映射 | **可取得** | `info.json` instruments 1,180 项（raw_symbol ↔ 原生 id 如 `600277_SH-CN-edd0994a.SIM_CNY`）；另有 report-13 |
| 决策时点成分 | **可取得（与试点同口径）** | 冻结信号按 `ts_event` 的每日覆盖 + `index-exclusions.parquet`；**没有**独立的"每期成分表"文件，不是缺口而是原系统产物形态（试点亦如此） |
| 冻结策略配置与版本证据 | **大部分可取得** | materials `settings`（account/data/inputs/params/run）；`part=inputVersions`（钉版 ver-5165bcf4042e v1）；`part=code`（strategy.py 12,000 字节，分页 nextCursor 可续读全文）；`read_library_item`（auto=false，health auto_off）；`read_library_values` meta（`publishedAt=2026-12-09T02:06:07.154Z`、`producedByRun=run-b8b4b31b…`）。**仍不可得**：公开 `read_run` 不返回 `code.digest`/`recipe.lockDigest`（M0 灰区维持，P1 未批准） |
| 模拟订单、成交及拒单记录 | **可取得** | `read_run_table orders`：total **1,851**，列带单位，分页 limit/nextCursor 正常；`part=orderStats`：`counts {Filled: 1844, Rejected: 7}` + `notFilled` 7 条含 600277.SH 拒单原因原文；fills/trades 经物料引用 report-4/report-5（1,844 行） |

**公开分页表的既有限制（实测确认）**：`read_run_table rebalances` total=96，但每行 `targets` 只有 `largest`（前 10）+ `names` 计数——完整目标只能经物料引用取得（缺口 A1 的最终答案：**物料引用通道可用，A1 对 #8 已闭合**）。`format:"file"` 整表文件通道对 rebalances **仍然损坏**：本轮实测 `handler_error`，底层 `details.reason = ArrowNotImplementedError: Cannot write struct type 'ranks' with no child field to Parquet…`——P2 提案对应的缺陷原样存在（未批准，未修改）。

### 3.4 工作区权限发现（如实报告）

种子的 run 记录携带生产工作区 id（`8b39c0ed-…`）；隔离 Host 打开了两个**不同**的新工作区，两者的 `read_run_materials` / `read_run` / `read_run_table` 均成功返回。即：**按 runId 的公开只读读数在记录层不按工作区过滤**（工作区过滤作用于对象枚举等面）。本轮只做了读动作，未观察到提权写路径；该事实进入 M2-B 设计约束：Recommendation 以可信调用上下文的 workspaceId 记账，不依赖记录内 workspaceId，也不把"跨工作区可读"当作授权模型。

### 3.5 时钟与格式事实（M2-B 联接前提）

- report-16/17 的 `ts_available` 是**十进制字符串纳秒**（如 `"1557126000000000000"` = 2019-05-06 15:00+08）；账本 `at` 是**毫秒**整数（`1557126000000`）；冻结信号另带 `ts_event/ts_init`。v1 §5.1 "账本毫秒与信号纳秒联接须显式转换并检查唯一性" 在真实数据中成立。
- 账本 `targets`/`orders`/`actual`/`unfilled` 为 JSON 字符串列；`targets` 含全量显式 0 权重（2019-05-06 为 987 项，其中正值恰 20 个）。
- `read_library_values` 的行携带 `availableAt` 与 `recordedAt` 两个时钟，meta 带 `publishedAt`——防前视门禁所需字段齐全（2026-12-01 标签的行 recordedAt=2026-12-09T02:06:06.714Z，即"12-01 模拟、12-09 发布"反例可公开复核）。

## 4. 黄金基准核对（问题：只读提取，逐项而非只数行）

以下全部从**真实模块间调用返回的物料引用**读取，并与生产原件 sha256 字节比对（种子保真）：

| 黄金基准 | 实测 | 判定 |
|---|---|---|
| 96 个有效接受调仓时点 | report-16：96 行全部 `state=rebalanced`；ranking 96 个不同 ts_available | ✓ |
| 47,319 行完整排名 | report-17 行数 47,319 | ✓ |
| 1,920 个正权重目标 | report-17 weight>0 恰 1,920 个 | ✓ |
| 每期 20 只 | 每个 ts_available 的正值行恰 20 个 | ✓ |
| 每只目标 4.75% | 全部正值 weight=0.0475（容差 1e-9） | ✓ |
| 目标现金 5% | 每期正值合计 0.95（现金=5%）；结果索引 `invest_fraction=0.95` | ✓ |
| 首次决策 2019-01-11 | 首 ts = 2019-01-11T07:00Z（15:00+08） | ✓ |
| 最后决策 2026-12-01 | 末 ts = 2026-12-01T07:00Z（15:00+08） | ✓ |
| 每期排名唯一 | 逐期 rank 恰为 1..20 无重复（96 期全查） | ✓ |
| 2019-05-06 特例 | 600277.SH（原生 id `600277_SH-CN-edd0994a.SIM_CNY`）在 report-17 该期 **rank 17、weight 0.0475**；账本该期 orders **22 笔（21 Filled / 1 Rejected）**，拒单原因原文 `"No bar: halted or not trading, the position is kept."`，`unfilled=[600277.SH]`；`part=orderStats` 公开通道同样给出 7 条 notFilled 含此例 | ✓ |

**"推荐目标不是从订单、成交、事后持仓反推"的证明**：目标取自 report-16/17（撮合前、按 `ts_available` 截面组织）与账本 `targets`（独立于 `orders/actual` 列）；600277.SH 在目标权重列与账本 targets 中均有 0.0475，而其订单 `filled=0`、事后 `actual` 权重为 0——目标先于执行存在，且与执行列可区分。逐项核对：股票原生 ID、rank、value（分值）、weight、时间戳均已核对（2019-05-06 期逐字段 + 全体 96 期 rank 唯一性与 20 只/4.75% 结构），不是只对行数。

冻结信号与映射：`library-values.parquet` 948,056 行、`info.json` instruments 1,180 项，均经物料引用读取成功。

## 5. 阶段交付状态标注（报告必须区分的六类）

| 状态 | 内容 |
|---|---|
| 代码可见 | Quant 公开契约（read_run_materials/read_run/read_run_table/read_library_item/read_library_values）声明与实现；生成客户端；物料引用构造逻辑 `files_of()` |
| 合成数据测试通过 | M1 全部 186 项存储/领域回归（见 M1 最终报告）；本阶段无新增合成测试 |
| 真实模块间调用通过 | `read_run_materials`、`read_run`（summary/orderStats/code/inputVersions）、`read_run_table`（orders/rebalances 行分页；format=file 失败如实记录）、`read_library_item`、`read_library_values`——全部经生成客户端在双进程真实平台完成 |
| 真实历史数据核对通过 | §4 黄金基准全部项（含 2019-05-06 特例与反推排除）；种子与生产原件 sha256 一致 |
| 尚未验证 | `read_run_table format=file` 在 daily/orders/trades 上的可用性（本轮只实测 rebalances=损坏）；`materials.data` 指针在带 `data.key` 的 run 上的行为（#8 该 run 为 null）；`trades` 表分页（report-5 经物料已核，公开表分页未重复调用）；公开通道的 `code.digest`/`lockDigest`（不存在）；原生重跑等价（**不属于 M2-A 目标**） |
| 存在阻断 | 无阻断项。P1（read_run_evidence）经本轮实测对 #8 **非必需**；P2（format=file 修复）对应缺陷仍在；P3（停牌证据）M3+ 才需要；P4（归属字段）可选——四项均维持"未批准，未修改" |

## 6. 实际改动文件、测试命令与结果

```text
modules/recommendation/backend/providers/quant_probe.py   # 新增：M2-A 只读探针（仅生成客户端公开只读动作 + 引用元数据）
modules/recommendation/backend/entry.py                   # 新增：私有路由 POST /probe/quant（模块自身进程内发起真实调用）
modules/recommendation/parity.json                        # 新增：私有路由 parity 映射（userOnly 诊断理由）
tests/platform/test_recommendation_m2a.py                 # 新增：隔离集成测试（有界种子 + 真实平台 + 黄金基准断言）
output/recommendation-m2a/probe-answer.json               # 证据链：本轮真实探针完整响应存档
docs/strategy-recommendation-m2a-report.md                # 本报告
```

- 已跟踪文件修改：零。Quant、Market、Host、SDK、试点脚本、历史输入：零字节改动。
- M1 收尾的 store.py 修复不在本轮范围内重复列出（见 M1 最终报告 §8）。

| 命令 | 结果 |
|---|---|
| `TALYX_M2A_PROBE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **1 passed**（约 6 s；未设环境变量或本机缺基线时 skip 并注明"显示未验证"，不以 mock 通过——v1 §9.1 黄金测试单独显式启用） |
| `.venv/bin/python -B -m pytest tests/governance -q` | 48 passed（含 private-parity 治理：recommendation 私有路由已映射） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0（模块无公共动作新增，契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation` | 2 texts; 0 untranslated; 0 dynamic; zh-CN 0 missing, 0 unused |
| `.venv/bin/python -B -m ruff check modules/recommendation/ tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B -m pytest tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py -q` | 139 passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144… --audit` | `96 / 1,920 / 2019-01-11 / 2026-12-01`（试点原件无回退） |
| 全量回归 `pytest tests -n 4 -m 'not timing'` | 见 M1 最终报告 §5 对照（推荐模块 186 项通过；环境伪影与基线同源） |

**证据链**：`output/recommendation-m2a/probe-answer.json`（真实探针完整响应：references 逐文件 exists/bytes/rows、orderStats、分页首页、library 元数据、extras）；`output/recommendation-m2a/m2a-seed-manifest.json`（有界种子逐项清单：2 条记录行、run 目录字节数、钉版 6 表行数与值文件）；`full-regression-summary.txt` / `full-regression-failed.txt`（最终工作树全量回归存档）；测试内 sha256 断言（种子 ⇔ 生产原件）。

## 7. M2-B 具体实施建议（供审阅确认，不在本轮实施）

1. **Provider 落地**：`providers/quant.py` 实现真实 `QuantPort`（describe/evidence），封装本轮已验证的五个公开动作；物料引用读取器按需打开 parquet（列投影 + 行窗），大表不整读进事件循环。
2. **Ranked 适配器**：输入 = report-16（接受事件）⊗ report-17（同 `ts_available` 截面，正值行即目标）⊗ 账本 targets 三方核对；显式 0 权重行不进目标；`ts_available` 字符串纳秒 → UTC 毫秒显式转换并检查期唯一性；拒单/成交只进 simulation 视图。
3. **防前视门禁**：`read_library_values` meta.`publishedAt` ≤ 输入封存时点，逐行核对 `recordedAt`（字段本轮已验证齐备）。
4. **requestKey 语义输入**：materials.settings 摘要（account/data/inputs/params/run）+ `dataTo` + 钉版 versionId + 适配器版本——本轮确认全部可从公开响应取得。
5. **黄金验证复用**：M2-B 的 G01–G04 验收可直接复用本测试的三方核对 + sha256 种子保真模式（保持环境门控）。
6. **不提案新扩展**：#8 提取不需要 P1；`format=file`（P2）保持不修不用（荐股走物料引用）；停牌证据（P3）到 M3 数据门禁再议；任务归属（P4）暂以"只读不受影响"搁置。
7. **权限事实处理**：按 §3.4，M2-B 在服务层以调用上下文 workspaceId 记账与隔离索引，不依赖也不传播记录内 workspaceId；该发现建议交由 Quant 维护者知悉（是否收紧为工作区过滤属其裁量，不在本模块范围）。

## 8. 诚实声明

- 本轮证明的是"**只读提取正确**"：经公开契约取得的历史证据与黄金基准逐项一致。**未证明**原生重跑等价（那需要隔离重跑对照，属 M2-B/M4 的原生运行验证）；**未具备**每日荐股能力（无滚动计算、无现场运行、无调度）。
- 隔离种子是生产数据的**有界副本**（清单留档、字节一致断言），不是生产数据库复制；隔离环境只发起过读动作，无抓取、无回测、无因子发布、无定时器。
- 试点脚本 `scripts/strategy_recommendation.py` 仅作独立历史对照（其 G01 输出与公开通道核对结论一致），未作为 Recommendation 模块实现移植。
