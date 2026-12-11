# 交接：行情自动更新（systemd 定时，无 LLM 参与）

2026-12-11 起生效。背景：此前全库行情停在 12-04~12-08，Market 模块没有每日调度；唯一自动链是库 autoUpdate 循环（港股动量健康，两个沪深300股息率版本 12-08 expired）。

## 现有设施

- 采集脚本：[`scripts/market_daily_update.py`](<../scripts/market_daily_update.py>)，直接调 Host MCP（`http://127.0.0.1:8000/mcp/workspaces/8b39c0ed-…`），`market_fetch` 发起 + `platform_tasks_get` 轮询。fetch 幂等只补缺失，重复跑安全。
- 定时器（用户级 systemd，`~/.config/systemd/user/`，linger 已开）：
  - `talyx-market-daily.timer`：**周一~周五 18:30**（踩 Baostock 日K 17:30 / 复权因子 18:00 入库之后）。范围 = 中证500 全历史成员 1273 + 沪深300 全历史成员 668 + ETF（510300/159915），bars 1d + actions，窗口近 15 天。约 3.9k 请求 / ~130 分钟。
  - `talyx-market-weekly.timer`：**周六 10:00**，ALL.SH 全部A股成员（5567）bars 1d + actions 自 2018-01-01。约 11k 请求 / ~6 小时。
  - `talyx-market-us-weekly.timer`：**周日 10:00**，美股（yfinance，本地已存储的 US 标的，当前 425 个）bars 1d + actions 近 15 天。无配额约束；标的清单从 `data/store/modules/market/series/` 目录列出再经 `market_instruments_get` 过滤 US（注意该接口 MCP 分页每页约 30 条，脚本已跟随 nextCursor）。
- 日志：[`output/logs/market-update.log`](<../output/logs/market-update.log>)；flock 防重叠；退出码非 0 = 有失败（systemd journal 可查）。
- 管理命令（脚本环境要 `export XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus`）：
  `systemctl --user list-timers | grep market`、`journalctl --user -u talyx-market-daily.service -n 50`。

## Baostock 约束（改动范围前必读）

官方规则（[官网黑名单页](https://www.baostock.com/blacklist)）：**日请求总量 5 万** + **禁止并发**，超限 IP 自动拉黑（6 个并发连接即触发），解封要 QQ 群找管理员。本项目自设预算 45000/日、RPM 30、并发 1，都压在红线内——**不要给采集加并发，不要调高 RPM 超过温和值**。配额计数在 `data/store/modules/market/baostock-quota.json`。

## 待办 / 已知事项

- 沪深300股息率库复活（12-11 深夜完成）：**根因不是数据，是结构错配**——该因子代码只输出月末标签，而库按日线周期跟踪，每个非月末日都记 miss，连击到阈值必然 expired（数据缺口只是加速器）。**修复**：因子代码把月末值按标签顺序 `reindex(closes.index, method="ffill")` 带到每个交易日（对齐港股动量 formula 因子的日频模式），run 9 `run-e70ccc44936f4cf4b20ba89a26dd9a0e`（Rank IC 0.0583/t=2.88，277 标的 2107 日）→ 发布 **v3 `ver-2d93325a8ec9`**（shown 版本，auto=true），首轮即产出 12-04~12-11 每日 275 标的的值。
- v1 `ver-3a1c93065e5b` 已显式停用并归档；**v2 `ver-1d3d7750215a` 保持 expired+钉版状态**——策略6 钉的就是它（`research, pinned`），历史值完好，不要动。
- `quant_retry_library_version` 只接受「持续产出」中的版本——production 被停（miss 连击超限）后要先 `quant_update_library_version {producing:true}` 恢复，再 retry；归档则要显式 `producing:false` 停用后才允许。
- 活跃池要扩（自选股、更多 ETF）：改脚本顶部 `DAILY_INDEX` / `DAILY_SYMBOLS`。
- 交易日历：timer 按周一~周五触发，A股法定假日会空跑（fetch 秒完成、约 0 请求），无害。
- 美股周更已纳入（12-11 新增）：`talyx-market-us-weekly.timer` 周日 10:00，脚本 `us` 模式，首跑会补 12-04 以来的缺口。
- 12-11 经验：手动日更要踩在 Baostock 当日入库（17:30/18:00）之后，15:44 的手动跑只能补到 12-10；日更里沪深300 作业曾出现 117 项「连不上 Baostock」瞬时失败（60 只标的的 bars+actions），对同清单再跑一次 fetch 即补齐，属网络抖动不是退市语义。另：**大范围冻结（run/重试）与日更定时任务共享 Baostock 队列时会互相拖慢数倍**，能错开就错开。
