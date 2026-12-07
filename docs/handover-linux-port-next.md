# 交接文档：Linux 移植修复完成 + 十策略收尾（待办）

> 更新：2026-12-07 晚，接手上一份交接《handover-cn-price-limits.md》（A 股涨跌停建模 + 十策略，仍有效）。
> 本份记录本轮 Linux 修复的落地情况、运行环境现状，以及接下来的事。

## 0. 结论速览

| 事项 | 状态 |
|---|---|
| Pine 图表引擎 Linux 补丁 wheel | **已修复并提交** `651afa6`（此前每个指标都挂 `_talyx_context` AttributeError） |
| 回收站变永久删除（含 AI 撤销） | **已修复** `9001b3e`：Linux 走 freedesktop 回收站，拒绝时原地保留，绝不静默删 |
| 密钥保存原子性 | **已修复** `9001b3e`（文件锁 + 原子替换 + 目录 fsync） |
| Agent 附件 explorer.exe | **已修复** `9001b3e`（无编辑器扩展时用桌面 opener 打开所在文件夹） |
| 启动脚本 wait / 清理误杀 | **已修复** `9001b3e`（独立进程组、退出码传播） |
| Quant 深度学习锁仅 Windows | **已修复** `9001b3e`：新增 Linux CPU/CUDA 锁，后端按本机平台选锁 |
| 用户包解析锁死 Windows | **已修复** `9001b3e`（按运行平台解析；锁合并保留双平台条目） |
| 研究锁重建抹掉 Linux | **已修复** `9001b3e`（双平台各编一次合并；实测与现有锁零差异） |
| Nautilus Linux wheel 要 glibc 2.43 | **构建链已修**：强制 manylinux_2_28 基线 + 分平台发布记录；**旧 wheel 未重建**（见 §3） |
| 股本数据（因子 4/6/8 依赖） | **全部拉齐**：`afe2319` 的 includePreviousShares 让两批 1180+564 全 done |
| 十策略 #4/#6/#8 | **待续跑**（数据已备好，见 §2） |

## 1. 运行环境现状

- host 自 09:34 跑到现在（`python -m host --web-dist web/dist`），API `127.0.0.1:8000`，UI `https://talyx.747868.xyz:7478/`。**不要起第二个 host**。
- **模块热重载状态**：market / quant / agent / developer 已热重载跑新代码；chart 的 4 个 pine worker 已用补丁引擎重启（16:57 前后）。
- **host 进程本身仍是旧代码**：recycle（host/workspaces.py）和 FileSecrets 在 host 进程内，下次重启 host 才生效。在那之前**避免删除自动创建的工作区目录**（模块侧的 Developer 项目回收已是新逻辑）。
- MCP 驱动照旧：`/tmp/talyx_mcp.py`（workspaceId `8b39c0ed-5b0f-4877-a0f1-761a1f2dd1c0`）；`no_proxy` 含 `[::1]` 的坑见上一份交接 §1。
- 代码已提交到本地 main（领先 origin 14+ 个提交），**尚未 push**。

## 2. 接下来要做（按优先级）

1. **续跑因子 4/6/8 并收尾十策略**（上一份交接 §4 的步骤原样可用）：
   - F4 `4ac8dcf8…`、F8 `ab6c9480…`、F6 `ed47a251…` 的旧 run 都是 failed/interrupted（market 重启所致）；股本数据现已齐（含 includePreviousShares 的种子回扫），直接 `quant_start_run` 重跑即可（行情已缓存，取数很快）。
   - 跑完 → `quant_publish_run` → 建 ranked Top-N 策略（F4 top10 / F8 top20 / F6 top15、半年换仓）→ 每个看 `orderStats` 的涨跌停拒单 → 汇总十策略最终报告（含 #7 受阻：CN 无 financials 数据源）。
2. **重启一次 host**（挑无任务时段）让回收/密钥新逻辑在 host 进程生效；重启前确认 market 无 running 任务（现在两批 shares 都 completed，随时可重启）。
3. **（可选）manylinux_2_28 里重建 Nautilus Linux wheel**：`build/nautilus.py` 已强制基线并会拒绝错误环境；需要 docker + manylinux_2_28 镜像，产出替换 `runtime/wheels/` 里现存的 linux wheel 并走 publish/adopt。当前机器 glibc 2.43 跑旧 wheel 没有问题，不急。
4. **（可选）测试卫生**：全量 `pytest tests/unit -n 4` 在 Linux 还有几类**移植前就有**的失败（`test_updates` 的 pythonw 用例、`test_agent_runtime` 的 ntpath 用例、`test_quant_factor_names` 的 Windows 路径脱敏断言、talyx_quant 裸导入的收集顺序问题）。都已在 HEAD 对照确认与修复无关，留着待清理：给纯 Windows 用例加 skipif、脱敏逻辑按平台归一、给裸 `import talyx_quant` 的文件统一加 sys.path 兜底。

## 3. 本轮验证证据（抽查入口）

- 回收端到端：目录 → `~/.local/share/Trash/files/<id>/` + `info/<id>.trashinfo`（Path/DeletionDate 可读），还原即 `mv` 回来；跨盘（/tmp → home）实测 EXDEV 拒绝且原文件不动。
- 引擎：港股比亚迪 `01211.HK` 日线 volume 指标经运行中服务返回正常（6041 根 bar）；`tests/unit/chart/` 32 项全过；两平台 wheel/manifest 与提交内容逐字节可复现。
- 深度锁：`deep-cpu-linux-x86_64.lock` / `deep-cuda-linux-x86_64.lock` 生成时 dry-run 全过；torch 指 manylinux_2_28_x86_64 直链；无 Windows 包混入。
- 研究锁：按新流程重编 windows+linux 合并，与库内 `research.lock` **218/218 条目一致**。
- 回归面：改动涉及的 agent / developer / quant / host / sdk 全部单文件及子集并行跑绿；全量 `-n 4` 剩余失败项均已对照 HEAD 确认为移植前已存在的 Windows 专用用例（见 §2.4），且 HEAD 同跑法多挂十几项。

## 4. 踩坑记录（本轮新增）

- 仓库源文件是 CRLF；用脚本整文件重写后必须把换行恢复成 CRLF，否则 diff 全文件膨胀。新文件跟随所在目录惯例。
- `uv pip compile --universal` 不能用于这里的双平台锁（file: wheel 在另一平台校验直接无解）；按平台各编一次再合并条目是可行路子。
- uv 合并 linux 平台条目时会把哈希列全架构（含 aarch64）；直链改写时必须按 `x86_64` 过滤并排除其他架构，否则锁里写进 arm wheel（已在 build_deep_locks.py 处理）。
- `download.pytorch.org` 主站在本机代理下 TLS 失败，`download-r2.pytorch.org` 可用（构建脚本已用后者）。
- 环境里 `no_proxy` 的 `[::1]` 会让 httpx 炸；跑测试统一 `no_proxy='localhost,127.0.0.1,::1'`。
- pytorch 索引页上每个包一个目录，翻页找 wheel 时注意 `%2B` 转义 `+`（`torch-2.15.0%2Bcpu-…`）。
- git worktree + `ln -s` 主仓 .venv 的办法可以在不动当前工作区的情况下做 HEAD 对照回归。

## 5. 未跟踪/未提交说明

- 本文档与上一份《handover-cn-price-limits.md》随本次提交入库；后续接手者可按 §2 继续并把交接更新。
