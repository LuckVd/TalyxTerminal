# 交接：行情自动更新（systemd 定时，无 LLM 参与）

2026-12-11 起生效。背景：此前全库行情停在 12-04~12-08，Market 模块没有每日调度；唯一自动链是库 autoUpdate 循环（港股动量健康，两个沪深300股息率版本 12-08 expired）。

## 现有设施

- 采集脚本：[`scripts/market_daily_update.py`](<../scripts/market_daily_update.py>)，直接调 Host MCP（`http://127.0.0.1:8000/mcp/workspaces/8b39c0ed-…`），`market_fetch` 发起 + `platform_tasks_get` 轮询。fetch 幂等只补缺失，重复跑安全。
- 定时器（用户级 systemd，`~/.config/systemd/user/`，linger 已开）：
  - `talyx-market-daily.timer`：**周一~周五 18:30**（踩 Baostock 日K 17:30 / 复权因子 18:00 入库之后）。范围 = 中证500 全历史成员 1273 + 沪深300 全历史成员 668 + ETF（510300/159915），bars 1d + actions，窗口近 15 天。约 3.9k 请求 / ~130 分钟。
  - `talyx-market-weekly.timer`：**周六 10:00**，ALL.SH 全部A股成员（5567）bars 1d + actions 自 2018-01-01。约 11k 请求 / ~6 小时。
- 日志：[`output/logs/market-update.log`](<../output/logs/market-update.log>)；flock 防重叠；退出码非 0 = 有失败（systemd journal 可查）。
- 管理命令（脚本环境要 `export XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus`）：
  `systemctl --user list-timers | grep market`、`journalctl --user -u talyx-market-daily.service -n 50`。

## Baostock 约束（改动范围前必读）

官方规则（[官网黑名单页](https://www.baostock.com/blacklist)）：**日请求总量 5 万** + **禁止并发**，超限 IP 自动拉黑（6 个并发连接即触发），解封要 QQ 群找管理员。本项目自设预算 45000/日、RPM 30、并发 1，都压在红线内——**不要给采集加并发，不要调高 RPM 超过温和值**。配额计数在 `data/store/modules/market/baostock-quota.json`。

## 待办 / 已知事项

- 数据补齐后：把两个 expired 的沪深300股息率库版本 `quant_retry_library_version` 复活（不行就归档重建），观察月度因子 autoUpdate 是否正常滚动。
- 美股（yfinance，~4302 序列）暂未纳入定时更新；无配额之忧，需要时往脚本加一个 weekly 环节即可。
- 活跃池要扩（自选股、更多 ETF）：改脚本顶部 `DAILY_INDEX` / `DAILY_SYMBOLS`。
- 交易日历：timer 按周一~周五触发，A股法定假日会空跑（fetch 秒完成、约 0 请求），无害。
- 本轮（12-11 晚）日更会自动补 12-09~12-11 缺口；12-12 周六首次全量对齐约 6 小时，属预期。
