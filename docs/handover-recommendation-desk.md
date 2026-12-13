# 每日选股模块交付交接

2026-12-14 01:50（UTC+8）｜`main`，HEAD `b17ccf3`，验收对象是**工作树**：`modules/recommendation/`、相关测试与本文均未提交。本轮把多策略荐股系统从历史验证推进到终端可用：模块作为官方模块随 `talyx.service` 启动，面板「每日选股」已上线，#8 低波日榜已启用盘后自动运行。

## 1. 现在能做什么

| 功能 | 入口 | 状态 |
|---|---|---|
| 每日观察榜（完整排名、上期名次、新进/退出、依据） | 面板「今日」→ 观察榜 | 已验证：12-10 回放发布，苏泊尔第 1（-1.8109，原始波动率 1.43%），与 M3-A 验收一致 |
| 原策略调仓决策（96 期 #8、107 期 #4） | 「今日」→ 原策略决策，或「历史与策略」 | 已从 Quant 公开接口导入，权重 4.75%/只，名称来自 Market 身份记录（读取时补充，不改快照） |
| 模拟执行（订单/成交/事后权重） | 「今日」→ 模拟执行 | 同上导入，和观察榜严格分栏 |
| 历史回放、策略共振、个股反查 | 「历史与策略」 | 407 份快照可按配方/绑定/通道/模式筛选 |
| 管理页：绑定启停、Quant 来源预检/导入、任务队列与取消、通知开关 | 「管理」 | 预检、导入（二次确认）、启用、暂停均已在生产面板实测 |
| 盘后自动运行 | 模块内调度器（无需开着页面） | #8 已启用；**首个真实盘后运行待 2026-12-14 收盘后验证**（见 §4） |

访问：`https://talyx.747868.xyz:7478/`，工作区「工作区1」，顶部「+」→ 每日选股。

## 2. 本轮改动

- 后端新增：`backend/desk_store.py`（任务表、启动对账、通知水位）、`backend/desk.py`（队列执行、调度、全部私有路由）、`backend/forward.py`（真实盘后运行：日历时段、行情完成凭据、租约内发布）、`backend/catalog.py`（经公开 QuantClient 预检/导入历史）、`backend/continuous.py`（原策略连续运行能力预检）、`backend/insights.py`（共振、反查）。`backend/entry.py` 改为打开 `DeskStore` 并启动调度器。
- `backend/store.py`：`publish_snapshot(valid_until_ms=)` 在事务内拒绝过期发布；`_tx` 的 COMMIT 进入 try，失败时回滚。`backend/watch.py`：发布路径透传 `valid_until_ms`、失败尝试收口为 `failed`、`held_lease` 由调用方释放。
- `modules/market/backend/actions.py`、`research.py`：M3-A.4 两个 P0 的修复（事件缺 `knownAt` 报 `no_data`；带 `asOf` 的复权读先按 `exDate <= asOf` 筛选）及 int64 边界，见 [M3-A.4 交接](handover-recommendation-m3a4-review.md)。
- 前端 `modules/recommendation/frontend/*`：终端内面板，遵循 [方向契约](../modules/recommendation/.impeccable/surfaces/frontend-module-tsx.md)。`parity.json` 列出全部私有路由。
- `web/dist` 由 `output/recommendation-build/frontend.mjs` 重建（仓库内已提交的清单指向 `installed.js`，原 `installer/frontend.mjs` 不能直接重跑）；各模块 `installed.js` 版本号统一为 `?v=20261214d`。回滚副本 `output/backup/web-dist-20261214/`（12-03 原版）。

## 3. 关键行为

- **队列与水位**：面板发起的任务写入 `desk_jobs`，单进程顺序执行；同一绑定同时只跑一个；进入发布阶段后不可取消；重启时按审计收据对账（有收据→成功，无→阻断 `interrupted`），不靠猜测。盘后自动运行以任务表为水位，一个交易日只跑一次。
- **盘后运行门禁**：交易日且已收盘 → 公开 `market.downloads` 中当日 000905.SH 单目标 bars+actions 批次全部完成且 ≥1000 项 → 才读取 500 只股票 → 数据门禁 → 事务内发布（过期拒绝）。行情 18:30 定时器完成后约 2 分钟内触发，通常 21:15 左右。
- **现场运行前提**：绑定需先有一次成功的历史回放（`verified`），再「启用」。通知默认关闭，开启后只对现场发布/阻断/恢复各记一次。
- **诚实阻断**：12-11 因 301611.SZ 缺当日行情（`coverage_unexplained`）阻断，面板显示上一有效榜（12-10）只读参考、不报退出。

## 4. 未完成与下一步

1. **真实盘后验收**：2026-12-14 是首个可验证的交易日。次日检查：管理页任务列表应出现 `forward / succeeded` 快照；若阻断，看 `blockingCodes`。若 `market.downloads` 对单目标批次的形状与预期不符（`forward_ready` 的判定见 `forward.py`），按实测调整，不要放宽门禁。
2. **原策略连续运行（M4）**：Quant 公开接口无法以封存输入、禁止补采、可认领的方式提交原生运行，`continuous_preflight` 明确阻断并列出所需条件；未伪造任何前向决策或模拟成交。
3. **表现跟踪**：未实现观察收益统计（需真实现场样本）。
4. **#1 趋势策略**：来源列表中为 `execution_only`，可在管理页导入其模拟订单；未导入。
5. 全部代码未提交。`git status --short` 见 §5。

## 5. 验证记录

- `pytest tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_*.py tests/platform/test_catalog_history.py tests/unit/test_market_{factors_as_of,research,quant_inputs,public_contract,cn}.py`：508 passed, 1 skipped（opt-in 本机只读用例）；最终 lint 后复跑单元与治理测试 445 passed，平台测试 6 passed。
- 真实模块平台测试 `tests/platform/test_recommendation_desk_platform.py`：仪表板、门禁、队列、取消、通知、404。
- 浏览器实测（无头 Chromium 经本机 TLS 代理）：回放 12-11 阻断、12-10 发布、#8/#4 导入、启用、三通道视图、历史页、手机宽度。截图在 `output/recommendation-build/shots/`。
- `check_i18n --owner recommendation --strict`、`contracts/generate.py --check`、`test_private_parity`、`typecheck.mjs`、前端 17 项规则与单测均通过。
- 服务：`talyx.service` 01:43:54 重启后全部模块 `ready`，HTTP 200。

## 6. 运维备忘

- 重启：`sudo systemctl restart talyx.service`（不要另起 Host）。模块数据：`data/store/modules/recommendation/recommendation.sqlite3`。
- 回退：`modules/platform.modules_disable` 停用 recommendation，或 `mv web/dist output/backup/web-dist-new && mv output/backup/web-dist-20261214 web/dist` 后重启；行情定时器不受影响。
- 重建前端：`cd web && cp ../output/recommendation-build/frontend.mjs . && node --max-old-space-size=4096 frontend.mjs && rm frontend.mjs`，产物在 `output/backup/web-dist-new`，再与 `web/dist` 交换。
