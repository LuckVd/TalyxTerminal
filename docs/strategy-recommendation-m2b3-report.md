# 多策略荐股系统｜M2-B.3 最终收尾报告

2026-12-13 · 依据 M2-B.2 独立验收结论（341 项测试全部通过、两个原始 P0 反例已修复）后仅剩的两个定向问题定向收尾 · 状态：完成，**停止等待独立验收**。本轮不进入 M3、不新增架构、不扩展功能、不做 UI/调度/实盘、不执行生产物料导出、不重启 Host、未提交/推送/reset/clean；**Quant 原生生产者（`modules/quant/native/strategy_report.py` 等）零改动**（`git diff HEAD` 为空，已跟踪文件零改动）。

规定验收命令全部真实运行并通过：**355 passed**（上轮 341 项语义全部保持 + 本轮 14 项新增回归；14 项在修复前的未修复代码上预跑为 **11 failed / 3 passed**，3 个绿项全部是必须保持绿的正例对照——非推广范围正例、显式 0.0 正例、适配器通用映射正例）、契约零变化（`--check` exit 0）、i18n strict 通过、ruff 通过、试点 `--audit` 与基线一致（96 / 1,920 / 2019-01-11T15:00+08 / 2026-12-01T15:00+08）。

## 0. 结论摘要

**P0（黄金样例零持仓证据）**：上轮的检查 `_finite(post_weight) and float(post_weight) > 0` 把「证据缺失」当成了「已证明为零」——拒单标的的 `actual` 键被删除、或整个 `actual={}` 时，`held_after` 为假，验证整体通过并写入 4 条快照。本轮把黄金样例第四事实收紧为**显式零持仓证据**：目标标的必须键存在于样例截面账本的 `actual` 中，且权重为合法有限数值并**恰好等于零**。证据缺失（缺键 / 空映射 / null / 非数值 / NaN）→ 新专属码 `example_post_order_position_unknown`；有限非零（含负权重）→ 既有码 `example_post_order_position_nonzero`；两码可区分，均整体拒绝、零写入。约束仍严格限定在钉定 `example_decision` 的黄金验收线上（调用点 `if expectations.example_decision:` 结构保证 + 本轮新增跨截面范围正例），不推广为所有策略的拒单都必须零持仓。

**P1（订单方向契约对齐）**：生产者真实契约（`order_rows` 的 side 映射站点：`"Buy" if str(value.get("side")) == "BUY" else "Sell"`，经 `rebalances` 账本行逐字输出）是 **`Buy` / `Sell`** 两个字面量。修复前合成 fixture 的账本订单写 `buy`，消费侧只要求非空字符串（`INVALID` 也通过）。本轮：fixture 账本订单全部改为 `Buy`；消费侧新增 `ORDER_SIDES = frozenset({"Buy", "Sell"})`，方向不在集合内 → 专属码 `execution_order_side_invalid`（结构性非法——非字符串/空串——仍是 `execution_order_invalid`，先行判定）；两个合法方向均验证可入库且逐字保留进事件 payload。生产者方向契约兼容性测试以生产者源码站点为唯一锚点双向锁定（与上轮 `producer_order_keys()` 同型），任一侧漂移即红。

## 1. P0：黄金样例显式零持仓证据（修复前 → 修复后实测）

修复前实测（本轮 5 形态反例在未修复代码上预跑）：缺键、空映射两形态**验证整体通过并入库**（正是验收指出的行为）；null / 非数值 / NaN 三形态虽被 `_section_execution_problem` 的通用 actual 有限性检查以 `execution_actual_invalid` 拒绝，但黄金样例检查自身保持沉默、不出具自己的证据判定码——即黄金线对「无零持仓证据」没有自己的结论，错误码不可区分于其它证据损坏。负权重（-0.001）修复前同样被黄金检查放行（`> 0` 为假即认为无残仓）。

修复后（`evidence.py` `_example_checks`）：

| `actual` 形态（样例截面） | 行为 |
|---|---|
| 键缺失 / `{}` 空映射 / `null` / `"oops"` / `NaN` | `example_post_order_position_unknown`——缺失证据，拒绝、零写入 |
| 有限非零（`0.01`、`-0.001`） | `example_post_order_position_nonzero`——已证明残仓，拒绝、零写入 |
| 显式 `0.0`（含整型 `0`，有限且等于零） | 通过（正例回归保持） |

零等值比较为**精确等于零**（`float(...) != 0.0`，不用容差）：原生账本对未持有目标写的就是显式 `0.0`（`actual.get(name, 0.0)`），黄金线的语义是「显式写零」，任何非零残量——多小都一样——都是残仓证据。`actual` 列整体缺失 / JSON 损坏 / 非映射形状仍由上轮的 `example_execution_unreadable` 先行拒绝，语义不变。

**范围（不推广）**：该约束只在黄金验收线上核验——`_example_checks` 仅在 `expectations.example_decision` 非空时被调用；新增正例证明另一截面的 `0.01` 残仓（无黄金样例钉定、无对应订单）原样通过并入库。一般截面的事后持仓仍是账本原样事实，合理性由决策通道的预算/目标一致性检查管。

## 2. P1：订单方向契约对齐（生产者 Buy/Sell → fixture + 消费校验）

生产者真实站点（本轮以源码站点读取锁定，**不导入、不修改**）：

```python
# modules/quant/native/strategy_report.py, order_rows():
"side": "Buy" if str(value.get("side")) == "BUY" else "Sell",
```

`rebalances` 账本行逐字输出该值，故账本订单的合法方向域恰为 `{Buy, Sell}`。修复内容：

| 项 | 修复前 | 修复后 |
|---|---|---|
| fixture 账本订单 `side` | `"buy"`（三单） | `"Buy"`（生产者映射字面量） |
| fixture 原始 Orders 报表 `side` | `"buy"` | `"BUY"`——该表建模的是 nautilus `order.to_dict()` 原始层（vendored nautilus 源码 `OrderSide.to_string()` → `BUY`/`SELL`），与账本映射层是两个层；消费侧对该表只核标题/列/行数，从不读值 |
| 消费校验 | 任意非空字符串通过（`INVALID` 可入库） | `ORDER_SIDES = frozenset({"Buy","Sell"})`；不在集合 → `execution_order_side_invalid`，拒绝、零写入 |
| 合法方向 | 仅 Buy 形态出现 | `Sell` 正例验证入库且事件 payload 逐字保留；`Buy` 既有存活回归保持 |
| 契约绑定 | 仅事实键绑定 | 新增 `producer_order_sides()` 以正则读生产者映射站点，断言 ①生产者输出域 = `{"Buy","Sell"}`；②消费者 `ORDER_SIDES` 与之相等；③fixture 账本每单方向都在域内 |

结构性非法（side 非字符串 / 空串）仍先行返回 `execution_order_invalid`（上轮语义保持），域外合法字符串（`INVALID` / 旧 fixture 的 `buy` / 原始层大写 `SELL`）走新专属码——「非法方向拒绝」有自己可定位的码。适配器仍为通用映射（不校验方向），方向随验证通过的事实逐字穿透，专项正例锁定。

## 3. 验收流程执行情况

- **先失败后修复**：14 项新回归先写、先在未修复代码+旧 fixture 上运行：**11 failed / 3 passed**。失败清单（逐名）：零持仓证据缺失 ×5 形态（缺键/空映射/null/字符串/NaN，其中前两形态修复前完全通过入库、后三形态修复前由通用检查拒绝但黄金线不出具自己的码）、负权重按残仓拒绝、非法方向 ×3 形态（`INVALID`/`buy`/`SELL`）、`Sell` 正例（修复前因 fixture 仍是 `buy` 而红——它同时钉住了 fixture 与消费侧）、方向契约绑定测试（修复前消费者无 `ORDER_SIDES`）。3 个绿项均为正例对照：非推广范围正例（他截面残仓通过）、显式 0.0 正例、适配器通用映射正例——修复前后都必须保持绿。
- **341 项语义保持**：`355 = 341 + 14`。旧测试零删除、断言零弱化；`test_recommendation_m2b1.py` 两处、`test_recommendation_m2b2.py` 两处为**机制迁移**——钉住的 side 值随 fixture 校正从 `"buy"` 改 `"Buy"`，每条断言的语义（事实逐字保留/适配器通用映射）不变。
- 复跑结果（本轮全部真实运行）：

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **355 passed**（341 全保持 + 14 新增） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0 |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | 2 texts; 0 untranslated; zh-CN: 0 missing, 0 unused |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1,920 / 2019-01-11T15:00+08 / 2026-12-01T15:00+08`，与基线一致 |
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/platform -q -m 'not timing' -o addopts=''` | 83 passed / 14 failed / 8 skipped / 1 deselected（18m20s）：14 个失败与 M2-B.2 基线记录的既有环境/时序类属**逐名同名**（`test_third_party`×2、`test_workspaces`×4、`test_ai`、`test_http`、`test_quant`×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`、`test_recorded_changes::test_chart_restores…`），无新增类属、无 recommendation 命名命中；`test_recommendation_m2a` 在通过集内 |

- 保护检查：`git status` 仅含既有未跟踪文件清单（recommendation 全部工作文件自 M2-A 起即为未跟踪状态，本轮全部在新文件或未跟踪文件内），`git diff HEAD` 为空——**已跟踪文件零改动**，Quant/Market/Host/SDK、原策略、原始报表、历史运行零改动；未执行导出、未重跑策略、未重启服务、未 commit/push/reset/clean。

## 4. 改动文件

```text
modules/recommendation/backend/providers/evidence.py   # 黄金样例第四事实收紧为显式零持仓证据
                                                       #   （缺键/空映射/null/非数值/NaN → example_post_order_position_unknown，
                                                       #    有限非零含负值 → example_post_order_position_nonzero，精确等于零）；
                                                       #   ORDER_SIDES = {Buy, Sell} + execution_order_side_invalid
tests/unit/recommendation_evidence_fixture.py          # 账本订单 side: buy→Buy（生产者映射层）；原始 Orders 报表
                                                       #   side: buy→BUY（nautilus to_dict 原始层，消费侧不读值）
tests/unit/test_recommendation_m2b3.py                 # 新增 14 项 M2-B.3 回归（11 项先红）+ 生产者方向契约绑定测试
tests/unit/test_recommendation_m2b1.py                 # 两处钉住值机制迁移（buy→Buy，断言语义不变）
tests/unit/test_recommendation_m2b2.py                 # 两处钉住值机制迁移（buy→Buy，断言语义不变）
docs/strategy-recommendation-m2b3-report.md            # 本报告
```

## 5. 平台集成复跑记录

M2-B.2 基线记录的既有环境/时序类失败属共 14 个。本轮复跑（18m20s）结果 **83 passed / 14 failed / 8 skipped / 1 deselected**，失败逐名与该清单完全一致（`test_third_party`×2、`test_workspaces`×4、`test_ai`、`test_http`、`test_quant`×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`、`test_recorded_changes::test_chart_restores…`）——无新增类属、无 recommendation 命名命中、`test_recommendation_m2a` 在通过集内。

## 6. 边界与风险

- **精确零语义**：黄金线要求权重恰好等于零，不用容差。原生账本对未持有目标写显式 `0.0`，正例不受影响；真实 #8 黄金链路导出后若出现极小非零残量（真实部分成交），将按残仓拒绝——这是黄金线的本意，届时按验收语义处理。
- **整型零**：`actual` 中的 `0`（整型）按有限且等于零通过（`_finite` 接受 int，bool 显式排除）；原生 `num(…, 6)` 恒写浮点，该形态仅为防御性宽松。
- **原始 Orders 报表层**：fixture 该表 side 改为 `BUY`（nautilus `to_dict` 原始层字面量，vendored 源码 `OrderSide.to_string()` 佐证）。消费侧对该表只核标题/列/行数，从不读值；若后续需要把原始层也纳入值域校验，属新验收事项，本轮未做。
- **黄金样例约束范围**：只在钉定 `example_decision` 的黄金验收线上核验（调用点结构性保证 + 跨截面正例回归锁定）。
- **真实 #8 黄金链路**：仍独立待验（blocked），本轮不影响其状态。
- **下一阶段**：M3 暂缓，等待本轮独立验收签收。

## 7. 停止点

M2-B 最终收尾完成，在此停止等待独立验收：不进入 M3、不新增架构、不扩展功能、不执行生产物料导出、不重启服务、不提交/推送/reset/clean。验收关注建议：①黄金线 5 类缺失证据形态与两码可区分性（`example_post_order_position_unknown` ≠ `example_post_order_position_nonzero`，负权重归残仓码）；②零持仓约束仅限黄金线的结构证据（调用点门 + 他截面残仓正例）；③方向契约三方一致（生产者站点 ↔ `ORDER_SIDES` ↔ fixture），改任一侧即红；④`Sell` 正例入库且事件 payload 逐字保留；⑤355 = 341 + 14 的语义保持核对，及 4 处 side 钉住值机制迁移的语义不变性。
