# 多策略荐股系统｜M2-B.5 定向收口报告

2026-12-13 · 针对 M2-B.4 独立验收复现出的 2 项 P1 问题做最小范围收口 · 状态：完成，**停止等待独立复验**。本轮不扩范围、不动 Quant / Market / Host / SDK / 原策略 / 原运行、不做 UI / 调度 / 实盘、不执行 33 件导出、不进入 M3、未提交 / 推送 / reset / clean；**已跟踪文件零改动**（`git diff HEAD` 为空）；既有 **372 项测试零改动、零删除、零弱化**。

全部验收命令真实运行通过：**397 passed**（既有 372 项语义原样保持 + 本轮 25 项新增回归；25 项在未修复代码上预跑为 **21 failed / 4 passed**，4 个绿项为正例/契约对照——显式零合法、原生额外持仓合法、原生 `strategy_report.py:1094` 并集契约锚点、正常无重复键映射）、`ruff` 通过、`scripts/contracts/generate.py --check` exit 0、`scripts/checks/check_i18n.py --owner recommendation --strict` 通过、试点 `--audit` 与基线一致（`96 / 1,920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00`）。

## 1. 两项定向修复（修复前实测 → 修复后实测）

### 1.1 [P1] 实际持仓证据完整性（逐截面验证目标标的覆盖）

- **根因**：原生 `modules/quant/native/strategy_report.py:1094` 明确以 `{name: actual.get(name, 0.0) for name in {*targets, *actual}}` 输出每个调仓截面的 `actual`，对未持有的目标标的显式写入 `0.0`（真实 #8 基线 96 个截面实查 `targets - actual == ∅`）。修复前 `evidence.py` 的 `_section_execution_problem` 仅校验 `actual` 中**已出现键**的数值合法性（有限非负），未逐截面核验全部目标标的在 `actual` 中的覆盖完整性，导致非黄金样例期（以及黄金样例期非样例标的）缺失目标键或 `actual == {}` 仍可通过验证并写入快照。
- **修复前实测**：
  - 独立反例复现（经 `record_run_history` 走完整入库链）：
    - 反例 1（非黄金样例期 `2019-01-11` 将 `actual` 清空为 `{}`）：`verdict=passed, total=4, simulation=2`（仍通过并入库）；
    - 反例 2（非黄金样例期删除 `600220.SH` 原有实际权重 `0.001`）：`verdict=passed, total=4, simulation=2`（仍写入 2 条 `simulation` + 2 条 `decision` 快照）。
  - 新增 9 项 P1-1 回归在未修复代码上预跑：**6 failed / 3 passed**（6 项缺失反例全部失败，3 项正例/契约锚点通过）。
- **修复内容**（`modules/recommendation/backend/providers/evidence.py` `_section_execution_problem` + `_execution_evidence_checks`）：
  - `_execution_evidence_checks` 投影 `targets` 列（连同 `ranks`/`values`），对全部接受截面在 `actual` 数值合法性检查之后逐截面解析本行 `targets`；
  - 按原生现金字段契约构造目标标的集合 `required_actual = {key for key in targets if key != CASH_KEY}`：既覆盖无 `CASH` 行的原生账本（`strategy_presets.py` / `ledger_cash=False`），也兼容显式携带 `CASH` 行的账本（不把 `CASH` 误当持仓标的），同时涵盖全部正权重目标与显式零权重目标（当期排名零目标 + 冻结宇宙非排名零目标）；
  - 逐截面校验 `missing_actual = sorted(required_actual - actual.keys())`：缺失即以稳定拒绝码 `execution_actual_missing_targets` 失败（并附 `missingActualSymbols` 前 5 个代码，严格 JSON 字符串），`verdict == "rejected"`，入库门拒绝且整批零写入；
  - 保持单向包含关系（`required_actual <= actual.keys()`），允许原生 `{*targets, *actual}` 下的合法额外持仓（仍须满足键非空、值有限非负）；显式 `0.0` 仍合法且与键缺失严格区分。
- **修复后实测**：9 项 P1-1 回归全部 **PASSED**：
  - 非黄金样例期 `actual == {}`、删正目标 `600220.SH`、删排名零目标 `600201.SH`、删前成分零目标 `600223.SH`、仅含 `CASH` 的 `actual`、原生无 `CASH` 账本删目标 6 项均以 `execution_actual_missing_targets` 拒绝，SQLite `snapshots / attempts / day_slots` 全部零写入；
  - 显式 `0.0`、`CASH` 契约、原生额外合法持仓（含额外持仓非法负权重仍拒 `execution_actual_invalid`）及 `strategy_report.py:1094` 源码契约锚点全部通过。

### 1.2 [P1] 账本 JSON 重复键严格解析

- **根因**：`evidence.py` 原先通过普通 `json.loads` 解析 `targets`（`_ledger_target_checks` 独立调用 `json.loads`）、`actual`/`orders`/`unfilled`（`_strict_json_value` 调用 `json.loads`）以及 JSON 冻结文档（`ReferenceSet.read_json`）。普通 `json.loads` 对重复键执行静默后值覆盖（last-write-wins），导致同一股票先写 `0.0`、再写原始正确权重 `0.0475` 时仍可通过并成功入库。
- **修复前实测**：
  - 独立反例复现（非黄金样例期 `targets` 对 `600220.SH` 先写 `0.0`、再写 `0.0475`）：`verdict=passed, total=4, simulation=2`（静默覆盖后通过并入库）。
  - 新增 16 项 P1-2 回归在未修复代码上预跑：**15 failed / 1 passed**（15 项重复键用例全部失败：冲突键/相同值重复键/`actual` 全序/黄金样例期/`orders`/`unfilled`/`ranks`/`values` 全部静默通过，反向顺序仅因后值覆盖误报 `ledger_targets_mismatch`/`ledger_cash_mismatch` 而非重复键拒绝；1 项正常无重复键映射正例通过）。
- **修复内容**（`modules/recommendation/backend/providers/evidence.py`）：
  - 新增 `DuplicateJsonKeyError(ValueError)`、`_strict_object_pairs` 与 `_strict_json_loads(raw)`（使用 `json.loads(raw, object_pairs_hook=_strict_object_pairs)`，在任意对象嵌套层级遇到重复键即拒绝，无论值相同或不同，不依赖后值覆盖前值；保持既有非有限浮点交由下游数值合法性检查处理，不破坏既有 372 项拒绝码语义）；
  - `_strict_json_value` 统一走 `_strict_json_loads`，新增明确错误态 `"duplicate_key"`；
  - `_ledger_target_checks` 取消私自 `json.loads`，统一经 `_strict_json_value(..., kind="map")` 解析，重复键返回稳定拒绝码 `ledger_targets_duplicate_key`（附 `duplicateKeySections`）；
  - `_section_execution_problem` 对 `orders`、`unfilled`、`actual`、`targets` 以及账本辅助 JSON 映射 `ranks`、`values` 统一严格解析，重复键分别返回 `execution_{col}_duplicate_key`；
  - `_example_checks` 移除宽容 `_json_map`，对 `targets`/`orders`/`unfilled`/`actual` 全部统一 `_strict_json_value`，任一列含重复键或损坏时以 `example_execution_unreadable` 明确拒绝并标明 `duplicate_key`；
  - `ReferenceSet.read_json` 同步改用 `_strict_json_loads`，`evidence.py` 全文件不再残留任何无 `object_pairs_hook` 的普通 `json.loads` 调用。
- **修复后实测**：16 项 P1-2 回归全部 **PASSED**（`targets` 冲突键 0→有效值、相同值重复键、反向顺序有效值→0、重复 `CASH` 三形态、`actual` 冲突/相同/反向三形态、黄金样例期 `targets`/`actual` 重复键、`orders`/`unfilled`/`ranks`/`values` 重复键全部以明确 `*_duplicate_key` 拒绝且 SQLite 零写入；正常映射含非空 `ranks`/`values` 全部通过并入库）。

## 2. 新增测试清单（`tests/unit/test_recommendation_m2b5.py`，共 25 项）

| 类别 | 测试项 | 预跑（修复前） | 实测（修复后） |
|---|---|---:|---:|
| P1-1 反例 1 | `test_empty_actual_map_in_non_example_section_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-1 反例 2 | `test_missing_positive_target_in_non_example_actual_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-1 零目标缺失 | `test_missing_ranked_zero_target_in_actual_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-1 零目标缺失 | `test_missing_former_universe_zero_target_in_actual_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-1 现金契约 | `test_cash_only_actual_map_is_rejected_as_missing_targets` | FAILED | PASSED |
| P1-1 现金契约 | `test_native_no_cash_ledger_passes_when_complete_and_refuses_when_missing` | FAILED | PASSED |
| P1-1 显式零正例 | `test_explicit_zero_in_actual_is_valid_and_distinct_from_missing` | PASSED | PASSED |
| P1-1 额外持仓 | `test_native_valid_extra_holdings_in_actual_are_allowed_and_preserved` | PASSED | PASSED |
| P1-1 契约锚点 | `test_native_producer_writes_actual_for_union_of_targets_and_actual` | PASSED | PASSED |
| P1-2 冲突键 | `test_duplicate_conflicting_key_in_targets_zero_then_valid_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-2 相同值 | `test_duplicate_identical_value_key_in_targets_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-2 反向顺序 | `test_duplicate_reverse_order_key_in_targets_valid_then_zero_is_rejected_with_zero_writes` | FAILED | PASSED |
| P1-2 CASH 重复 | `test_duplicate_cash_key_in_targets_is_rejected_with_zero_writes`（3 参数化） | 3 FAILED | 3 PASSED |
| P1-2 actual 重复 | `test_duplicate_key_in_actual_all_orders_and_values_rejected_with_zero_writes`（3 参数化） | 3 FAILED | 3 PASSED |
| P1-2 黄金期重复 | `test_duplicate_key_in_example_section_rejected_with_zero_writes`（`targets`/`actual`） | 2 FAILED | 2 PASSED |
| P1-2 其余账本列 | `test_duplicate_key_in_other_ledger_json_columns_rejected_with_zero_writes`（4 列） | 4 FAILED | 4 PASSED |
| P1-2 正常映射 | `test_normal_ledger_json_mappings_pass_strict_parsing_and_record_cleanly` | PASSED | PASSED |

## 3. 改动文件（最小范围）

```text
modules/recommendation/backend/providers/evidence.py # P1-1: _section_execution_problem / _execution_evidence_checks
                                                     #   逐截面校验非 CASH 目标在 actual 中完整存在
                                                     #   (execution_actual_missing_targets)，允许原生合法额外持仓；
                                                     # P1-2: 统一 _strict_json_loads (object_pairs_hook 拒绝重复键)
                                                     #   覆盖 targets/actual/orders/unfilled/ranks/values 及 ReferenceSet.read_json，
                                                     #   移除宽容 _json_map 与 _ledger_target_checks 独立 json.loads
tests/unit/test_recommendation_m2b5.py               # 新增 25 项 M2-B.5 回归测试（预跑 21 failed / 4 passed）
docs/strategy-recommendation-m2b5-report.md          # 本报告
```

- **既有 372 项测试零改动**：`397 = 372 + 25`，未改动、未删除、未弱化任何既有测试文件与断言。

## 4. 验收命令与 `git status`

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **397 passed**（exit 0） |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | **All checks passed!**（exit 0） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0**（零漂移） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused`（exit 0） |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `{"runId": "run-33d4c144c9af46a9b674ed26229548e5", "decisions": 96, "targets": 1920, "first": "2019-01-11T15:00:00+08:00", "last": "2026-12-01T15:00:00+08:00"}`（exit 0） |
| `git diff HEAD` | **空**（0 行改动，已跟踪文件零修改） |

## 5. 停止点

M2-B.5 最小范围收口完成，在此停止等待独立复验：未执行 33 件真实物料导出、未进入 M3、未动 Quant / Market / Host / SDK / 原策略 / 原运行、未做 UI / 调度 / 实盘、未提交 / 推送 / reset / clean。
