# 交接：十策略回测收尾与 Host 重启

> 2026-12-14：荐股系统已上线为终端面板并启用盘后自动运行，最新进度先读 [每日选股模块交付交接](handover-recommendation-desk.md)。

## 2026-12-09 续跑进度（优先读本节）

### 2026-12-11 补充：行情自动更新已上线

A 股/美股行情此前无每日调度（全库停在 12-04~12-08）。现已挂 systemd 用户级定时器（无 LLM 参与）：交易日 18:30 活跃池日更、周六 10:00 全A对齐，Baostock 红线与运维见[行情更新交接](<handover-market-data-update.md>)。

### 2026-12-11 收尾：#4/#8 完成，十策略只剩 #7 受阻

- **#8 完成**：有效 run `run-33d4c144c9af46a9b674ed26229548e5`，年化 6.82% / Sharpe +0.24 / 回撤 -28.0% / 375 笔；1851 单分页核对，7 拒（涨停开盘 3、停牌 3、最小单位 1）；96 个月度换仓完整。结果已入[报告](<ten-strategies-report.md>)。
- **#4 完成（负结果）**：有效 run `run-3bd8aa96555e4bacbf365051652e4582`，年化 -11.02% / Sharpe -0.45 / 回撤 -76.1% / 980 笔；2000 单核对无重复，2 拒（2020-02-03 跌停开盘拒卖）。中间两次 run 无效（`run-6da140eb` 被停牌股残留挂单阻塞退化成持有 2018 组合 8 年；`run-b4ecdb38` 是同退化复现）。修复=策略 `rebalance` 开头撤掉超过 5 天无事件的挂单、只让近期挂单阻塞（对象 `50ff4d59-…` 版本 5；撤单要传 `client_order_id`）。细节在[报告 #4 节](<ten-strategies-report.md>)。
- Host 重启已于 2026-12-11 15:40 执行完毕：确认宿主是 **system 级 `talyx.service`**（`/etc/systemd/system/talyx.service`，`Restart=always`，原 user 级 `systemctl --user` 查不到它），kill 主进程后 systemd 自动拉起，API/MCP/UI 与一次性目录+假密钥的回收写入验收都过了。**以后重启用 `sudo systemctl restart talyx.service`，不要再手工起第二个进程。** 十策略本论文题已收尾：9 完成、#7 受阻（缺 CN financials 源）。样本外验证与 sweep 不另算策略。
- 审计与 payload 的临时脚本：[`/tmp/talyx_audit_ranked_goal70.py`](</tmp/talyx_audit_ranked_goal70.py>)、[`/tmp/talyx_monthly_ranked_payload_goal70.py`](</tmp/talyx_monthly_ranked_payload_goal70.py>)（tmp 被清需重建）。

### 2026-12-10 晚续跑（接上文）

- #4 因子 `run-ffcd1d7853df4699bbee71ec14ed7139` **完成**（12-09 11:27；1180 标的全部有值，Rank IC 0.0193，t=2.83）。发布 `run-dee9bb04745641fca21eb7dfef579f32` 完成，库名 `中证500反转(月)`，钉版 `ver-5e9bf92caa76`（value_files 1061663 行，2018-02-01→2026-12-08）。策略对象 `50ff4d59-dfbf-468b-98d2-c3d38c2e5870`（Top10、月换仓、codeErrors 空），**回测尚未启动**——等 #8 跑完再开，避免两批 1180 标的采集叠满数据源。用本机临时脚本生成 #4 payload 的方法见上节。
- #8 重试 `run-33d4c144c9af46a9b674ed26229548e5`（23:07 起）**已完成，结果有效**：年化 6.82% / Sharpe +0.24 / 回撤 -28.0% / 375 笔；1851 单分页核对（无重复），7 拒 = 涨停开盘拒买 3 + 停牌无bar 3 + 最小单位 1；每月恰好换仓一次（96 次）。**澄清：terms 阶段的 `leftOut` 只是行情材料重建的瞬时显示，最终 `requested 1180 / traded 1180 / skipped 0`，没有标的被剔除。** #4 回测 `run-6da140eb2cbf46088e94e6b4f721d555` 已启动，等它完成后同样审计并补报告。
- **#4 首次回测结果无效（已定位并重跑）**：`run-6da140eb2cbf46088e94e6b4f721d555` 表面年化 -1.25%/回撤 -54.1%，实际是**退化结果**——2018-12-03 的换仓留下两张在停牌股上的未决卖单（600122/002665），引擎里长期挂起，此后每天 `rebalance` 都被 "Earlier orders are still open" 挡住（decisions 表 1924 条 skipped，2019-01-02→2026-12-08 全是），组合变成"持有 2018 年 12 月的组合 8 年"。两张卖单分别在 2023-05-29/2024-06-28 因退市清算被拒，但引擎的 `open_orders()` 到运行结束仍报有未决单（订单账本与引擎视图不一致，疑似适配层未把终结事件回传）。#8 未触发此问题（96 个月换仓完整）。首轮修复（版本 3，撤单不判新旧）的 `run-51ca1f46e5624aba8a87389feefbb876` 因 `cancel_order` 参数类型报错失败；版本 4 修了参数但僵尸单根本撤不掉（`run-b4ecdb38` 数字与退化版完全一致）；**最终修复见上面 12-11 小节（版本 5，按 5 天无事件判定）**。以后做月度/低频策略都建议加这个防护。

#### 更早的过程记录（细节已被上两小节取代）
- 两项回测完成后：用 [`/tmp/talyx_audit_ranked_goal70.py`](</tmp/talyx_audit_ranked_goal70.py>)（只读分页审计，含 #6 已验证）核对订单状态/拒单原因/每月换仓次数，再把年化/Sharpe/回撤/笔数与拒单分类补进[报告草稿](<ten-strategies-report.md>)并更新本交接。本轮仍未重启 Host。

- **#8 首次回测已失败，等 #4 行情采集结束再重试，不要并行反复重开。** 原 run `run-76c9823fae8b4063b5b07ab1303e5d15` 报 `000600.SZ：采集期间复权历史数据发生变更`。冻结复权行情写于 10:08:20，000600.SZ 的公司行动记录更新于 10:11:07；新增一笔 12 月 8 日生效的每股 0.05 元现金分红，复权乘数 `0.9912587117`。六段抽样共 107 个交易日的实时 terms 与冻结行情差值符合这个乘数（例如冻结开盘 6.50、最新 terms 6.44318）。[一致性校验](<../modules/quant/backend/object_data.py#L554-L568>)因此拒绝此运行，未进入撮合，不应绕开校验或剔除该标的。#4 八日行情仍在跑；继续观察，行情采集安定后在同一个 #8 对象重试，`quant_list_runs` 排除已有重试。
- 旧 #4 run `run-bd154660ffcd4878aa633cd4a8cacc60` 因 Baostock 连通错误失败。随后相同范围的股本任务 `job_bc6f76f8dc1e48bbacfd68fca4a43655` 已 **1180/1180 done**，包含上一批失败的全部 152 个 instrumentId；不必重复拉旧窗口。按原对象启动的新 #4 run：`run-ffcd1d7853df4699bbee71ec14ed7139`，本次截至 2026-12-08，正在取行情。等完成后验因子值、发布（历史回测关闭 autoUpdate），再建 Top10 月度策略。
- #8 因子 `run-b8b4b31b3d2f4fb0990566f3dfa90cd4` 完成（1179 个标的有有限值）；发布 `run-aa3c8bca97fe4d9a82168b6fb0bb471d` 已完成，名称 `中证500低波动(月)`，钉版 `ver-5165bcf4042e`，库中实存 948056 行。策略 `eee4c390-00c0-40c4-b8d1-bdebdadcb27f` 已建且 `codeErrors` 为空，回测 `run-76c9823fae8b4063b5b07ab1303e5d15` 已启动，窗口截至 2026-12-07。先查现有 run，不要重开。
- **不要直接拿默认 ranked 做月度回测。** `TResample` 上一完整月值会在下一月开始后按日向前填充，#8 发布版有 1916 个交易日信号；`rebalance_every=1` 自身会逐信号尝试换仓。现有 #8 策略每个自然月只允许一次成功换仓，按波动率从低到高选前 20；#4 同样要加月度限制，但按反转分值从高到低选前 10。可查看 #8 策略对象，或用本机临时 [`/tmp/talyx_monthly_ranked_payload_goal70.py`](</tmp/talyx_monthly_ranked_payload_goal70.py>) 生成 #4 payload（参数 `4 <versionId> <end>`，不要重复创建对象）。两项结果出来后核对实际换仓频率及拒单原因，再更新报告；本轮不重启 Host。

## 2026-12-08 交接背景（运行 ID 以新节为准）

截至 2026-12-08 16:14（UTC+8），仓库 `/opt/pro/TalyxTerminal`。以本文的进度为准；[Linux 移植交接](<handover-linux-port-next.md>)保留运行环境背景，[涨跌停交接](<handover-cn-price-limits.md>)保留验证证据和建策略参数，[十策略报告草稿](<ten-strategies-report.md>)保留已有结果。策略口径：**7 项已有结果（#1/#2/#3/#5/#6/#9/#10）、2 项未完成、1 项受阻**；样本外验证和 sweep 不另算策略。

## 新会话先做什么

1. 先查下表 F4/F8 的 run，不要重复开跑，也不要先重启 Host。MCP 助手 [/tmp/talyx_mcp.py](</tmp/talyx_mcp.py>)（临时文件），用 `.venv/bin/python /tmp/talyx_mcp.py call quant_read_run '{"runId":"…"}'`。输出首行 `== quant_read_run` 是前缀，不是 JSON。Host API `http://127.0.0.1:8000`，工作区 `8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0`；`no_proxy` 里的 `[::1]` 会让 httpx 报错。
2. 两个 run 最后确认均为 `running`：行情 1180/1180，`facts` 显示 0/1180。这个计数不能用于估时。此前把 Baostock 配额记录的 `day` 误当成上限；不要沿用旧 ETA。若长时间不变，先确认 Market 侧实际请求与缓存进展，查 `factor_data` 的 facts 批次何时回填进度；失败时从 Quant 的 [work-records.sqlite3](<../data/store/modules/quant/work-records.sqlite3>)只读检查 `failure` / `error`，再决定续跑还是重跑。

| 因子 | objectId | 当前 runId | 策略参数 |
|---|---|---|---|
| F4 中证500反转(月) | `4ac8dcf8-96f9-4b79-b49f-7baeec11093c` | `run-bd154660ffcd4878aa633cd4a8cacc60` | Top10，月换仓 |
| F8 中证500低波动(月) | `ab6c9480-ef31-4ce9-b919-feb9fb007960` | `run-b8b4b31b3d2f4fb0990566f3dfa90cd4` | Top20，月换仓；中证500代替缺成分数据的中证800 |

## 完成 F4/F8 后

- **先验值再发布**：`completed` 不代表有因子值（F6 曾完成但矩阵全 NaN）。抽查输出 `values.npy` 的有限值，再用 `quant_publish_run`，记下返回的 publication runId 等它完成。用 `quant_list_library` 取 `shownVersionId`，确认该版本确有历史值（可读库值或只读查 `value_files`）。月度因子可能显示 `miss` / `expired`，有历史值仍可做历史回测，不代表自动更新健康。旧临时发布脚本有过时 ID 和按名称跳过的逻辑，不建议直接执行。
- 建 `ranked` 策略：`data.index.symbol="000905.SH"`、日线、`start="2018-01-01"`，`run.capital=1000000`；`params` 用 `signal`（与发布名完全相同）、`top_n`（10/20）、`short_n=0`、`rebalance_every=1`；`libraryInputs` 用 `{发布名: shownVersionId}` 钉版本。查同名对象避免重复创建，确认 `codeErrors` 空再启动。
- 回测完成后，读取摘要与订单。若 `orderStats` 只返回目录，就用 `quant_read_run_table` 的 `orders` 表，按 `nextCursor` 拉齐，按 `columns` 定位状态和原因。区分涨跌停、余额、整手等拒单，抽样对照成交日 Market terms/行情；零拒单不等于已逐单比对涨跌停边界。最后补全[报告草稿](<ten-strategies-report.md>)；#7 缺 A 股财务数据源，保留受阻说明。
- **最后重启 Host**（2026-12-11 已完成，无需再做）：当时盘点 Market/Quant 任务确认空闲后 kill 旧主进程，system 级 `talyx.service`（`Restart=always`）自动拉起同一服务；重启后确认了 API、MCP、UI，并用一次性测试目录和假密钥验证回收与写入，未操作真实工作区目录或真实密钥。此后重启一律 `sudo systemctl restart talyx.service`。

## 已完成，不必重做

- **#6 沪深300红利 Top15**：日线，月度信号每 6 期换仓。因子 run `run-90f546921d2c4ef29aa3465fb3d768eb`，发布 run `run-5a29e5956e98463086c6df01fcb495e8`，钉版 `ver-1d3d7750215a`（19494 行历史值）。旧 `ver-3a1c93065e5b` 无值，不用。最终策略 objectId `6aff3b7a-4ffd-40bb-a136-d43987c1dae7`，回测 `run-8a41c4d50c0242029ae4108f3cf107a7`；年化 2.386%，Sharpe -0.01112，回撤 -30.96%，114 笔交易；分页核对 273 单全部 Filled，0 拒单。因子代码是[工作区对象文件](<../data/store/modules/quant/objects/ed47a251-235e-43f8-93c4-e5e2d569a659/factor.py>)，不在 Git 中。其直接依赖本地 actions 缓存，全 NaN 的已验证原因是 pandas 月末标签时区不一致；网络拦截没有得到验证。当前结果按现有实现留档，正式比较前还应复核分红 `knownAt`、复权口径及完整 12 个自然月窗口。
- PyneCore 导入钩子修复 `45c9aca`：双平台 wheel 升为 `9talyx`，Linux 已安装；Chart 单测通过，全量 unit **收集**错误清零，不等于全量测试通过。Windows 专属测试跳过及展示错误文案断言调整 `8cafbae`。
- Nautilus `manylinux_2_28` wheel `7f5bcf6`：本机构建、更新 Linux 锁与身份记录，安装干跑和独立环境导入通过；[wheel](<../modules/quant/runtime/wheels/nautilus_trader-2.0.0rc8+talyx.21-cp313-cp313-manylinux_2_28_x86_64.whl>)是未跟踪产物，换机需另取，未做完整发布验收。

开新会话可直接说：**「阅读 @docs/handover-ten-strategies-next.md，先查 F4/F8 的现有 run 状态，再按交接收尾，不要新起第二个 Host。」**
