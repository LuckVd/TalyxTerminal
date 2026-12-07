# 交接文档：A 股涨跌停建模（已完成合入）+ 十策略回测（进行中）

> 更新：2026-12-07 下午，供新会话接手。上一版交接里的"未提交改动"已全部收尾提交；
> §8 十策略已完成 7 个，3 个多标的轮动（4/6/8）的数据取数仍在跑，本文写明如何接手。

## 0. 结论速览

| 事项 | 状态 |
|---|---|
| A 股涨跌停建模（terms 供给逐日界 + ST 档 + 原生撮合拒单） | **已完成并提交** `328f442` |
| §6.1 三个回放夹具回归 | **已修**（cn.json 补 isST 列 + key 换新 fields 串；`_same_rows` 的 fields 也换新串——它是第三个回归的真正来源，上一版交接没找到它） |
| §6.2 端到端验证 | **完成**（见 §2） |
| §6.3 收尾（user-guide 中英各加一句、checks、提交） | **完成** |
| 顺带修掉的两个真 bug | `1646201`（Arrow 正指数崩溃：指数回测必挂）、`5fab5d6`（agent 预算测试硬编码月份，12 月起必挂） |
| §8 十策略 | **7 完成 / 1 受阻 / 3 在途**（见 §3） |

## 1. 运行环境速记（新会话先读这个）

- **应用已在跑**：host 起于 2026-12-07 09:34（`python -m host --web-dist web/dist`），API 在 `127.0.0.1:8000`，UI `https://talyx.747868.xyz:7478/`。**不要再起第二个 host**（同数据目录会抢锁）。market / quant 模块已通过 `platform.modules.reload` 热重载过，跑的是已提交的新代码。
- **工作区**：名字「工作区1」，workspaceId `8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0`（注意：不是文件夹名后缀 `8bf7fc553777`，那个只是文件夹名）。真实 id 从 `data/store/platform/workspaces.json` 的 `opened` 键读。
- **驱动方式：MCP**（最顺的路子）：
  - 端点 `http://127.0.0.1:8000/mcp/workspaces/{workspaceId}`，streamable HTTP，仅接受 localhost Host 头，无鉴权；工作区未打开时 404。
  - 工具名 = 契约动作名下划线化（`market_instruments_terms`、`quant_start_run`、`platform_modules_reload` …），共约 180 个；schema 用 MCP `tools/list` 拿。
  - 标准握手：POST initialize → 拿 `mcp-session-id` 头 → notifications/initialized → tools/call。
  - **坑**：本 shell 注入的 `no_proxy` 含 `[::1]`，httpx 会炸 `InvalidURL: Invalid port: ':1]'`。在 Python 进程内 `os.environ` 里剥掉 `[::1]` 再连（`scripts/start-linux.sh` 的同类处理）。
  - /tmp/talyx_mcp.py 有一个现成的临时驱动（`call`/`call-many`/`schema` 三种模式），tmp 被清就照上面四行重写。
- **常见动作**：`quant_read_run {runId, part:"summary"|"orderStats"|...}`、`quant_read_run_table {runId, table:"orders"|"cells"|...}`、`quant_list_runs {objectId}`、失败原因查 `data/store/modules/quant/work-records.sqlite3` 的 `records` 表（`content->error`），比 UI 快。

## 2. 涨跌停端到端验证（已完成，证据在哪）

- **terms 界抽查**（`market_instruments_terms`，002594.SZ 2020-07）：07-03 上界 79.35=前收×1.1 HALF_UP、07-16 下界 85.05=×0.9（当日收盘恰为界）、复权界=raw×scale(1/3)、evidence 文案正确。窗口读取触发了真实 `st_history` 回填，`data/store/modules/market/cn-st/002594.SZ.json` 落盘（spans 覆盖窗口、st 空——比亚迪确实未 ST）。
- **crossover 真实回测**（对象「比亚迪均线交叉策略」run-83bf3a6e…）：14 单全 Filled、0 拒单，且逐单核对 2020-2026 全部成交开盘价都在界限内——比亚迪同期有 12 个涨停收盘日但交叉信号不在其中，**零拒单是正确结果**；关键数字与改动前的 run 4 完全一致（limits 未改变无界限成交的路径）。
- **A/B 探测**（对象「涨跌停拒单验证」`4baa8bc8-f177-4d68-b738-65ea09aad9c2`）：
  - run-b95f39fe：2024-09-30 收盘挂市价买 → 次日开盘恰为 **2024-10-08 涨停开盘**（冻结界 110.935905 与行情开盘一致）→ **Rejected，0 成交**；
  - run-63442cd1：同一策略把起点挪到 10-09（次日开盘在界内）→ **Filled**。唯一变量是界限，链路（Market terms → 冻结 stock.sessions → 原生撮合器）成立。
  - 注意语义：原生撮合是**逐价格点**拒绝（`fill_quantity`），不是整单作废——限价越过界的单子只要成交价在界内仍会成交；市价单在涨停开盘则直接拒（原因串是上游的 "No market for … to convert quote quantity to base"，语义不友好但行为正确）。
- **港股对照**（策略 5，见 §3）：1987 单零涨跌停拒单，5 个拒单全是港股每手股数（board lot）约束 ✓。

## 3. 十策略进度（§8 执行情况）

全部 `shorts=false`，日线。对象都在工作区里，UI 可看。

| # | 策略 | objectId | 结果（截至本文） |
|---|---|---|---|
| 1 | 趋势过滤持有 | `ff88ca23-8e08-4f9a-ab2f-7cf9b11fead2` | 510300.SH 2018→，MA200：年化 4.09% / Sharpe 0.073 / 回撤 -28.5% / 22 笔。**sweep 已完成**（run-32708ad7…，100~250 七格：200 最优，180/220 同为正 Sharpe，基准同期 -2%） |
| 2 | 通道突破 | `2789b2c7-b8a9-47da-a918-4de3daaa3392` | 55 入 / 20 出 / ATR 风险定仓：年化 1.41% / Sharpe -0.27 / 16 笔 |
| 3 | 布林带均值回归 | `30529572-4ed0-4746-ba89-d7d51367dcc1` | 159915.SZ：年化 -6.09% / Sharpe -0.51 / 37 笔（负结果） |
| 5 | 港股动量轮动 | `febf2aa1-f92b-4dc5-b9de-75b0b5eb837c` | 30 只显式池（** adaptations：无港股指数成分数据**），月度 Top10：年化 10.72% / Sharpe 0.44 / 1987 单 |
| 9 | 春节日历效应 | `981a7d57-2ae0-418e-9cd2-8977161d35d2` | heldOutFrom=2023：样本内年化 -1.30%/Sharpe -0.77；**held-out 验证已跑**（run-c8d7bbd3…）：年化 +2.91% / Sharpe -0.33 → 无稳定效应 |
| 10 | 目标波动率仓位 | `1e92eb9c-e330-4cd6-a7cd-033678877bbf` | 12% 目标：年化 2.20% / Sharpe -0.05 / 回撤 -36.3%（已修掉重复挂单瑕疵后复跑，数字不变——被拒的重复单本就不成交） |
| 7 | 质量价值 ROE/PB | — | **受阻**：CN financials 无任何本地源（`market_read_coverage {market:"CN", data:"financials"}` 为空；Baostock descriptor kinds 不含 financials）。除非接入新数据源，否则做不了 |
| 4 | 中证500 反转 | 因子 `4ac8dcf8-96f9-4b79-b49f-7baeec11093c`（run-27b2da49… **running**） | 见 §4 接手法 |
| 8 | 中证500 低波动 | 因子 `ab6c9480-ef31-4ce9-b919-feb9fb007960`（run-41d753b8… **running**） | 同上 |
| 6 | 沪深300 红利 | 因子 `ed47a251-235e-43f8-93c4-e5e2d569a659`（run-d8f6f366… **running**） | 同上 |

因子公式（#4/8 为 formula，#6 为代码）：
- F4：`TResample(-($close/Ref($close,20)-1), "1m")`，index 000905.SH，2018→
- F8：`TResample(Std($close/Ref($close,1)-1, 250), "1m")`，同上（**adaptation**：中证800 成分无本地数据，用中证500 近似）
- F6：代码因子（股息率 = TTM 现金分红 ÷ 月末价，读 Market actions），index 000300.SH；**actions 已全部拉本地**（668/668），因子代码经本机 MCP 用 `fill:"none"` 秒读

## 4. 在途因子如何接手（新会话第一步）

```bash
cd /opt/pro/TalyxTerminal
git status                      # 应只剩 ?? docs/handover-cn-price-limits.md
.venv/bin/python -m pytest tests/unit/test_market_cn_limits.py -q   # 4 passed
```

然后（MCP，见 §1 的驱动要点）：

1. `quant_list_runs {objectId}` 逐个查 F4/F8/F6 的最新 run 状态：
   - `completed` → 直接第 2 步；
   - `failed` → 查 work-records.sqlite3 的 error：若 stage=data/fetch 类失败，`quant_resume_run` 可续（仅取数阶段可续）；compute 阶段失败直接重新 `quant_start_run`（行情已本地缓存，很快）；
   - 仍 `running` → 继续等（Baostock 限速 30 rpm，全市场日线拉取以小时计，属正常）。
2. 发布：`quant_publish_run {runId, name:"<因子名>", autoUpdate:true}`（会新起一个 publication run 重算三个截断点，等它 completed）→ `quant_list_library` 拿 `shownVersionId`。
3. 建 Top N 策略（preset "ranked"，注意 `libraryInputs` 钉版本）：
   - 策略4：`data:{index:{symbol:"000905.SH"}, timeframe:"1d", start:"2018-01-01"}`，`params:{signal:"中证500反转(月)", top_n:10, short_n:0, rebalance_every:1}`，`libraryInputs:{"中证500反转(月)":"<versionId>"}`，`run:{capital:1000000}`
   - 策略8：同上，signal 用 F8 库名，`top_n:20`
   - 策略6：`data:{index:{symbol:"000300.SH"}, …}`，signal 用 F6 库名，`top_n:15`，`rebalance_every:6`（半年换仓）
   - create 后先看 `codeErrors` 再 `start_run`
4. 每个跑完后：`read_run part:"orderStats"` 看拒单数与原因（CN 成分股现在会有涨跌停拒单——这正是建模的意义，§8 计划里"Results 里拒单数值得看"），顺带抽几单对照行情涨停日。
5. 汇总十策略最终报告（含 #7 受阻说明、#5/#8 的 adaptation 说明）。

## 5. 数据面现状（本会话拉好的，别重复拉）

- 指数/ETF 日线：000905 / 000906 / 000016（2010→）、510300（2012→）、159915（2011→）✓
- 中证500 历史成分 members ✓（104 spans；中证800 无 members）
- 沪深300 全体历史成分 **actions**（分红）668/668 ✓（`t_584951b8d6f4e207` 已 completed）
- CN 全市场 1d bars 已达 5551 只 / 1800 万行（F4/F6 取数带下来的），CN financials / 港股指数成分仍无源

## 6. 踩坑记录（本轮新增）

- **策略回测不能交易指数**：`symbols:["000300.SH"]` 会报 "spot 类型的 index，策略回测支持现货、线性永续合约和股票"。指数级策略用 ETF 代理（510300）。
- `decimal_scale` 的 Arrow 正指数崩溃已修（`1646201`）；若再见到 `Failed to parse string: '+…' as int32`，查同类 float→string→int 管道。
- 回放夹具回放是**完整请求串精确匹配**（含页号）；改 fields 时 key 和响应里两处 fields 回显都要换，且每行补第 8 列。`_same_rows`（代码变更检测）自带一份 fields 串，别漏。
- ranked 模板拒单原因里 "Quantity … violates minimum/increment" 是港股每手股数，不是涨跌停。
- ranked 模板的 HK 显式池在 F5 用过；`q.data()` 的 index 成员是时点的（"members only while they were members"），因子自动避免前视。
- 本 shell 的 `no_proxy` 含 `[::1]`：所有自写 httpx 调用要在进程内剥掉（测试里 agent 系用例同样中招，清 env 后全绿）。
- 全量 `tests -n 4 -m "not timing"` 在本机带载情况下远超文档的 6 分钟（约 1 小时），收尾时用 `output/pt` 看 basetemp，失败摘要用 `tail -40` 别只看最后几行。
- S10 的教训：策略里提交订单前查 `self.cache.orders_open(instrument_id=…)`，否则调仓型策略会在成交前一根 bar 重复挂单（被余额/持仓风控拒掉，脏日志）。
- `deque` 不支持切片——S2 的 `self.bars[-55:-1]` 直接 TypeError，先 `list(...)`。

## 7. 遗留小事（不阻塞）

- 交接文档本身（本文件）未提交：内容属于会话产物，留给你处置（收尾后可删或归档）。
- 策略 1-10 的对象都留在工作区里（含「涨跌停拒单验证」探测对象），UI 里可删；运行记录是本轮验证证据，删对象会连带删运行。
- ranked 模板预设的 `signal` 是 `q.library_param`：名字首次使用自动绑定，`libraryInputs` 钉版本更稳。

## 8. 附：原十策略计划（§8 原文，供对照偏差）

> 全部 shorts=false；API 序列 create_object → codeErrors → start_run → read_run / start_sweep。

| # | 计划 | 实际执行偏差 |
|---|---|---|
| 1 | 沪深300 指数 200 日线 | 不可交易指数 → 510300.SH 代理 |
| 2 | 指数级通道突破 | 同上 |
| 3 | 宽基 ETF 布林带 | 159915.SZ |
| 4 | 中证500 历史成分反转 Top10 | 按计划（formula 因子月度重采样） |
| 5 | 恒生综指成分动量 Top10 | 无港股成分 → 30 只蓝筹/中坚显式池 |
| 6 | 红利 Top15（actions 股息率） | 按计划（代码因子 + 本地 actions） |
| 7 | ROE/负债/PB 质量价值 Top10 | 受阻：无 financials 数据源 |
| 8 | 中证800 低波动 Top20 | 无 800 成分 → 中证500 成员近似 |
| 9 | 春节日历 + held-out | 按计划（含 held-out 验证） |
| 10 | 目标波动率 12% | 按计划 |
