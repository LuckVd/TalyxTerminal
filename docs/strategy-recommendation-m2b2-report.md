# 多策略荐股系统｜M2-B.2 定向整改报告

2026-12-13 · 依据 M2-B.1 独立验收的两个已复现 P0 发现（原生订单字段契约、G02 拒单样例第四事实）与 fixture 数据契约校正定向整改 · 状态：完成，**停止等待独立验收**。本轮不进入 M3、不做 UI/调度/实盘、不执行生产物料导出、不重跑原策略、不重启 Host、未提交/推送/reset/clean；**Quant 原生计算与报表逻辑零改动**（仅消费侧对齐生产者契约）。真实 #8 黄金链路保持独立待验（blocked），试点 `--audit` 只读对照输出与基线一致。

规定验收命令全部通过：**341 passed**（上一轮 328 项语义全部保持 + 本轮 13 项新增回归；13 项中 12 项**先在修复前跑出失败**、1 项为「消费者与 fixture 共享同一错误假设」的宽松检查在修复前也通过——这正是验收指出的盲区形态，修复后该检查改为绑定生产者站点并严格通过）、契约零变化（`--check` exit 0）、i18n strict 通过、ruff 通过、试点 `--audit` 与基线一致（96 / 1,920 / 2019-01-11 / 2026-12-01）、全量平台集成复跑见 §5。

## 0. 结论摘要

两个 P0 的共同根因是验收指出的「测试数据和消费者采用了相同的错误假设」：消费侧的事实键（`quantity`）与合成 fixture 的订单字段都是自造形状，而真实生产者（`modules/quant/native/strategy_report.py` 的 `rebalances` 账本行，验收引用的 1095 行）输出的是 `name/side/qty/filled/price/status/reason` ——委托数量字段是 **`qty`**，且 `actual` 是**持仓权重**（数量×价格/权益，对未持有目标显式写 0.0）。本轮把消费者与 fixture 同时绑定到生产者的真实契约上：事实键元组直接以生产者序列化站点为准（由生产者契约兼容性测试从生产者源码站点解析锁定，永久防止两侧再共享错误假设），`qty` 成为必需的、必须有限非负的订单证据，`filled > qty` 的超量成交是结构化拒绝，`price=None` 是生产者对未成交订单的合法未知形态（原样保留，不再当缺失丢弃）；G02 黄金样例补齐第四项独立事实——拒单标的事后实际权重必须为零，残仓 1% 拒绝（该约束严格限定在黄金样例，不推广为「一切拒单无持仓」）。fixture 全量改写为原生字段与单位，13 项新回归先红后绿。

## 1. P0-1：原生订单字段契约（修复前 → 修复后实测）

验收者实测（修复前）：原生 `qty=100` → 通过且写入 4 快照、数量丢失；`qty="oops"` → 通过入库；`quantity=1, filled=100`（超量成交）→ 通过入库。三项在修复前全部成立（本轮先红运行的对应回归 12/12 失败复现了同一行为）。

修复后（`evidence.py`）：

| 项 | 行为 |
|---|---|
| `ORDER_FACT_KEYS` | 改为 `("name", "side", "qty", "filled", "price", "status", "reason")` — 与生产者站点逐键一致，**`quantity` 字样从消费侧全部消失**（消费者不再认识该键：只带 `quantity` 不带 `qty` 的证据因缺必需数量被拒） |
| 数量保留 | 提取件 `simulation.orders` 与逐单事件 payload 原样保留 `qty`（含 None 值键：原生形态恒带全 7 键，None 是生产者的「无此事实证据」，不再静默丢弃） |
| 非法数量 | `qty` 缺失 / `null` / 字符串 / 负数 / NaN / 非有限 → `execution_order_quantity_invalid`，整体拒绝、零写入（参数化 5 形态回归） |
| 超量成交 | `filled > qty`（1e-9 容差内的部分成交与等量成交合法）→ `execution_order_overfill`，拒绝 |
| `price` | 生产者对未成交订单合法写 `None`：None 通过并原样保留；非数值/负数 → `execution_order_quantity_invalid` |
| 结构 | `name/side/status` 必须非空字符串、`reason` 为 None 或字符串（原生恒写全字段）→ 违反 → `execution_order_invalid` |

## 2. P0-2：G02 拒单样例第四事实

黄金样例检查（`example_decision`，仅在期望集钉定 `example_decision` 时运行——即只在黄金验收线上生效）在原有「目标保留、拒单、零成交、unfilled 有名」之外补齐第四项独立事实：

- 严格解析样例截面账本 `actual`（损坏/缺失/形状错 → `example_execution_unreadable`，与执行证据检查同码系）；
- 拒单标的事后实际权重必须为零（原生账本对全部目标符号写 `actual.get(name, 0.0)`，未持有即显式 0.0）；
- 残留权重 > 0 → **`example_post_order_position_nonzero`**，验证整体拒绝、零写入（回归：`0.01` 拒绝）；显式 0.0 通过（回归：正例）。

该检查**不**推广到非样例截面——一般截面的事后持仓是账本原样事实（`actualWeights` 随模拟快照入库），是否合理由预算/目标一致性检查在决策通道管，不由拒单形态推断。

## 3. fixture 与生产者契约绑定（finding 3）

`recommendation_evidence_fixture` 的账本行全量改写为原生契约与单位：

- **订单**：每单恒带生产者 7 键；`qty=100.0`（委托数量）、`filled=100.0/0.0`、`price=10.0`（成交单）/**`None`**（拒单——原生对未成交订单无价格证据）、`side="buy"`、`reason=None/停牌文案`、`status`；
- **`actual`**：全部目标符号的**持仓权重**图（`数量×价格/权益 = 100×10/1,000,000 = 0.001`，六位舍入，与生产者 `num(quantity×price/equity, 6)` 同式），未持有的 18 个目标显式 0.0（含拒单的停牌标的）；
- **`skipped`**：`None`（原生在无跳过截面时写 None），不再写自造的 `[]`。

**生产者契约兼容性测试**（防再次共谋错误假设）：`producer_order_keys()` 直接以正则读取生产者源码中 `"orders": [{…} for row in mine]` 序列化站点的键列表（**读文本、不导入**——该模块只在原生运行环境中可导入），并断言 ①消费者 `ORDER_FACT_KEYS` 与之逐键相等；②fixture 每条账本订单的键集与之相等；③fixture `actual` 为 ≤1 的权重图、覆盖全部非 CASH 目标、零权重目标显式 0.0、`skipped is None`、`0 ≤ filled ≤ qty`、`price` 为 None 或非负。生产者契约变化或任一侧漂移都会使该测试失败并强制对齐。

## 4. 验收流程执行情况

- **先失败后修复**：13 项回归先写、先在修复前代码+旧 fixture 上运行（12 failed / 1 passed，逐名对应 §1/§2/§3 场景），再修复转绿。失败清单：qty 存活、非法数量×4 形态、超量成交、非法价格、G02 残仓拒绝、G02 原生零仓正例、事实键契约、fixture 契约、适配器通用映射；唯一 pre-fix 通过项是宽松的合同检查（即验收指出的「共享错误假设」本身）。
- **328 项语义保持**：`341 = 328 + 13`。旧测试零删除、断言零弱化；`test_recommendation_m2b1.py` 三处**机制迁移**（fixture 现已原生携带 side/qty/price，删除测试内临时 enrich 步骤、改断言原生字段；actual 断言从持股数改为权重；通用映射用例订单键改原生形状）——每条断言的语义（事实保留/显式未知/通用映射）不变，钉住的值随 fixture 校正而校正，已在报告 §3 说明。
- 复跑结果（本轮全部真实运行）：

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **341 passed**（328 全保持 + 13 新增） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0 |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | 0 untranslated; 0 missing; 0 unused |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144… --audit` | `96 / 1,920 / 2019-01-11T15:00+08 / 2026-12-01T15:00+08`，与基线一致（Quant 侧零改动） |
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/platform -q -m 'not timing' -o addopts=''` | 83 passed / 14 failed / 8 skipped / 1 deselected：14 个失败与 M2-A.2 基线记录的既有环境/时序类属逐名同名（`test_third_party`×2、`test_workspaces`×4、`test_ai`、`test_http`、`test_quant`×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`、`test_recorded_changes::test_chart_restores…`），无新增类属、无 recommendation 命中；`test_recommendation_m2a` 在通过集内 |

- 保护检查：`git diff HEAD` 为空（已跟踪文件零改动）；Quant/Market/Host/SDK、原策略、原绑定、原始报表、历史运行零改动；未执行导出、未重跑策略、未重启服务、未 commit/push/reset/clean。

## 5. 改动文件

```text
modules/recommendation/backend/providers/evidence.py       # ORDER_FACT_KEYS 绑定生产者站点（qty 取代 quantity）、
                                                           #   _order_problem 返回专属码（qty 必需/非法/超量成交/
                                                           #   price=None 合法）、黄金样例第四事实（actual 严格解析 +
                                                           #   example_post_order_position_nonzero）、订单事实保留 None 键
modules/recommendation/backend/adapters/ranked.py          # 逐单事件按原生键集保留（None 保留，不静默丢弃）
tests/unit/recommendation_evidence_fixture.py              # 账本订单改为生产者 7 键原生形状（qty/price=None 拒单）、
                                                           #   actual 改为权重图（未持有目标显式 0.0）、skipped=None
tests/unit/test_recommendation_m2b2.py                     # 新增 13 项 M2-B.2 回归（12 项先红）+ 生产者契约兼容测试
tests/unit/test_recommendation_m2b1.py                     # 三处机制迁移至原生契约（断言语义不变，见 §4）
docs/strategy-recommendation-m2b2-report.md                # 本报告
```

## 6. 边界与风险

- **未知附加键**：订单对象中不属于生产者契约的附加键不进入载荷（原生证据本体仍由封存清单的 sha256 完整封存）；缺少 `qty` 键则因必需数量被拒——自造形状的证据无法再入库。
- **`filled ≤ qty` 容差**：1e-9，覆盖生产者 `num(…,10)` 十位舍入的合法部分成交；等量成交合法。
- **黄金样例约束范围**：第四事实只在钉定 `example_decision` 的黄金验收线上核验；一般截面拒单与持仓关系不受此约束（§2）。
- **真实 #8 黄金链路**：仍 blocked，本轮修复使消费侧与真实生产者契约对齐，为获准导出后的逐期逐标的核对消除了一类已知偏差。
- **下一阶段**：M3 暂缓，等待本轮独立验收签收。

## 7. 停止点

M2-B.2 定向整改完成，在此停止等待独立验收：不进入 M3、不做 UI/调度/实盘、不执行导出、不提交/推送/reset/clean。验收关注建议：①以真实 `qty` 证据复验存活路径（`test_native_order_qty_survives_into_history`）与三类拒绝（非法/缺失/超量）；②G02 残仓 1% 反例与显式 0.0 正例（`example_post_order_position_nonzero` 仅限黄金样例的边界）；③生产者契约兼容测试的双向锁定（改任一侧键集即红）；④fixture 权重语义（0.001 ≠ 100 股）与 `skipped=None`；⑤341 项中 328 项语义零变化核对。
