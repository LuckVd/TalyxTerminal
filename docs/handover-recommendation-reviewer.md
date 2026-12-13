# 多策略荐股｜独立审阅者跨会话交接

交接时间：2026-12-12，M1.2 独立审阅之后。仓库 `/opt/pro/TalyxTerminal`，当时 HEAD `b17ccf3`。**这是交接时的状态，不是后续工作的验收结论。** 用户将另开会话监督 GLM 5.3 Flash 的实施。先核对最新工作树和交付报告；若已有更新，按实际成果审阅，不要重复布置已完成事项。

## 1. 你的角色和用户目标

用户负责决策，GLM 5.3 Flash 负责实现，你是独立技术审阅者。用户说“继续审阅”“完成了一个阶段”时，主动定位最新改动、对照需求、读源码、复跑针对性验证、独立构造反例。默认不改代码、不替 GLM 实施，不把报告当事实。给出是否通过、是否可进入下阶段、问题证据及一段可转发给 GLM 的下一步指令。优先解决会影响推荐正确性、原回测完整性和可追溯性的缺陷，不为追求架构完美反复扩范围。

这是用户 fork 的终端。目标是让已回测策略每天产生可查看的研究结果，尽量配置接入，不为每条策略重写计算逻辑。三条通道永远分开：

- `watch`：每日盘后选股榜。月频策略需要独立日频派生配方，不能把复制的月值当每日新排名，不能编造仓位或套用月频历史收益。
- `decision`：原策略撮合前目标，保留原频率、排序、接受条件、挂单与账户状态；无新事件、跳过、明确清仓、历史锚点、沿用目标不能混淆。
- `simulation`：原生订单、成交、拒单、持仓、现金及费用；不能从事后结果倒推原始目标。只做研究，不接券商。

## 2. 必读顺序和工作区注意事项

1. [实现与验收规格 v1](strategy-recommendation-implementation-v1.md)，尤其 §1、§2、§5、§9–11。§12 是旧 M0 启动指令，**不要重新开始 M0**。
2. [原始 #8 试点交接](handover-strategy-recommendation.md)、[架构边界](architecture.md#L40-L79)、[M0 核查修订](strategy-recommendation-m0-audit.md)。根目录 [v0.1 计划](../STRATEGY-RECOMMENDATION-PLAN.md)仅作旧背景。
3. [M1](strategy-recommendation-m1-report.md)、[M1.1](strategy-recommendation-m11-report.md)、[M1.2](strategy-recommendation-m12-report.md) 是实施方自述；再查 `docs/*recommend*`、`docs/*m2*`、模块和测试的最新文件，优先审阅本次交付。
4. 操作前按本机会话规则加载适用技能，涉及本机行情运维先查 `/opt/knowledge/目录.md` 和 TalyxTerminal 条目。不要把项目进度写进长期知识库。

交接时模块、原试点脚本、测试和报告均为**未跟踪文件**，`git diff` 为空不代表没有改动，也不能证明这些文件未改。先 `pwd; git status --short --untracked-files=all; git log -3 --oneline`，结合文件清单、源码、实际测试核查。不可 reset/clean、擅自提交或覆盖在途修改。用户可能让 GLM 同时操作本机，避免并发写入。

## 3. 已到哪里，下一轮要验收什么

M0 已修订；M1/M1.1/M1.2 已实现独立模块基础、协议、领域模型、SQLite、租约和验证状态。M1.2 **有条件通过**。上轮独立运行 173 项相关测试通过（非全量），但另用内存库复现下列三项。已给用户 GLM 指令：**先做 M1 最终收尾，通过后仅做 M2-A 公开只读证据探针，停下待审。** 未确认 GLM 已执行，不能预先宣称完成。

### A. 三项必验，均在 [Store](../modules/recommendation/backend/store.py)，行号为 M1.2 时的位置

1. **复验失败仍可现场发布**：[记录/激活](../modules/recommendation/backend/store.py#L661-L739)仅在激活时检查通过，[运行检查](../modules/recommendation/backend/store.py#L575-L601)未重查。原反例：验证通过、激活、启用、forward 取租约、准备 validating attempt 与清单，重新记录 `parity=failed`，此时 `verifiedAtMs=None` 但旧任务仍发布、outbox 增一，释放后还能取新租约。验收：失效即撤销现场租约；旧 token、新申请、续租、发布、重新启用都不能绕过；旧库 active 但无验证也拒绝；再次通过需显式恢复，历史验证不被误禁。候选版本失败不能误伤仍通过的现场版本。用两个连接测试失效和发布的事务顺序。
2. **自增序列回退**：[序列函数](../modules/recommendation/backend/store.py#L197-L204)与 [v3 调用](../modules/recommendation/backend/store.py#L419-L425)。构造内存 v1，`day_slots` 存活最大 ID=1，`sqlite_sequence.seq=100`，迁完 v3 变回 1。验收要实际插入下一行，ID 必须 >100；检查从 v1、旧 v2、当前 v3 升级和重复迁移。取已知历史上限、当前 sqlite_sequence、现存最大 ID、隔离记录上限的最大值。已经丢失且无证据的历史上限不能凭空恢复，不作虚假保证。
3. **清单外键没约束 manifest_id**：[旧表定义](../modules/recommendation/backend/store.py#L156-L167)只有 workspace+slot+requestKey 外键。正常发布后，在临时库确认 `PRAGMA foreign_keys=1`，直接 SQL 将该快照 `manifest_id` 改为不存在的值，原实现成功且 `foreign_key_check` 为空。新测试必须保留原三列有效，仅替换 ID，分别指向不存在、其他工作区、其他槽位、同槽另一请求的清单，数据库应拒绝。注意测试不能仅制造错误 requestKey。现有 v3 也要升级，迁移失败不改变版本和原始数据；保留 slot_id、子行、序列、指针，不能丢证据。M1.2 报告 §2.1 第9条没有解决这个问题。

回归重点：带预算的 #8 日榜及非调仓日仍可发布，真实目标才校验 20×4.75%+5%；仅运行元数据变化的重试复用首发，真实分值/权重变化须阻断；activeConfig 与 latestConfig 分离；明确授权的 disabled 历史验证可跑但不能现场发布或通知。不要把已修好的老问题重新列为未修。

### B. M2-A 只读探针

- 只验证从新模块通过生成的 [QuantClient](../modules/quant/public/python/client.py#L205-L207) 实际调用 [read_run_materials](../modules/quant/backend/entry.py#L550-L556)及必要公开只读接口。要求真实调用链、工作区与权限、响应结构/大小、返回路径的授权含义与生命周期、缺失字段、能够证明的覆盖范围。看 [物料返回逻辑](../modules/quant/backend/run_materials.py#L154-L169)。不要把 MCP 的 20k 限制等同于模块间限制，帧容量够也不是调用通过证据。模块间客户端不等于一次 mock 或直接调后端实现。
- 公开分页调仓摘要只给前十，不能当完整目标。`format=file` 曾遇空 struct；不应为此立刻改公共接口。只消费契约明确授权的引用；不得拼私有目录、枚举相邻文件、访问其他模块私有 SQLite、私有 HTTP 或私有 import。物料授权不清、隔离实例无真实基线等需标“未验证/阻断”，不为通过而绕过。不要求用户生产目录拷入开发实例。
- #8 中证500低波动基线对象 `eee4c390-00c0-40c4-b8d1-bdebdadcb27f`，run `run-33d4c144c9af46a9b674ed26229548e5`，钉版 `ver-5165bcf4042e`。96 个接受截面、47,319 行排名、1,920 个正目标，首 2019-01-11，末 2026-12-01。每期 20×4.75% 加现金 5%。2019-05-06：600277.SH 在目标但被拒，22 单、21 完成。检查完整 `Signal ranking`、`Signal rebalances`、账本、冻结信号、ID 映射、时点成分、参数及版本，不只数行。12-01 模拟、12-09 实际发布，`1796781967154` 即 `2026-12-09T02:06:07.154Z`；不允许历史回放冒充现场。
- [试点脚本](../scripts/strategy_recommendation.py)允许作本机历史只读核对工具，不是生产跨模块方案。M2-A 只验证证据入口；M2-B 才做完整 ranked 适配器、逐行核对、入库查询。能读历史不等于已证明原生重跑等价、无补采或每日滚动可行。M3 再做派生日榜；M4 原版连续运行；M5 多策略；M6 面板和调度。不要提前做 UI、策略优化或实盘。

## 4. 复查命令与边界

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance -o addopts='' -q
.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit
.venv/bin/python -B scripts/contracts/generate.py --check
.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation
```

按实际文件增补新测试。可用 [M1.2 测试辅助](../tests/unit/test_recommendation_m12.py#L41-L92) 和 [合成数据](../tests/unit/recommendation_fakes.py)，用 `Store(':memory:')` 或隔离临时库验证；`activate_live` 在上轮只记录通过并激活，仍需 `set_activation(..., Activation.ENABLED)`。既有全量报告 22 failed / 40 errors，涉及 no_proxy 中 `[::1]`、平台差异等。不能仅凭数量相同断言无回归；审阅时区分自己复跑与报告引用。

P1–P4 扩展**均未获批准**。不可修改 Quant、Market、Host、SDK、原策略、原绑定或历史原件；不重启生产服务、不新开指向生产数据的 Host、不触发补采/真实回测/发布/定时器。`effects=read` 不一定无副作用，带 objectId 的公式预检曾触发补采。`copyOf` 复制当前对象而非冻结版本，sweep `of` 要求同对象。真实探针仅限隔离环境，若需用户额外授权则明确停止条件。

## 5. 给用户的审阅输出

先写结论和是否放行；缺陷按严重性列出源码位置、复现方法、实际/预期、修复验收，区分已证事实与推测。若三项收尾通过且 M2-A 证据完整，建议进入 M2-B；若通道有缺口，给最小兼容提案待用户裁决，不直接批准扩展。不要为了“多一轮审阅”无限引入新任务。用户通常需要可复制的中文 GLM 提示词。
