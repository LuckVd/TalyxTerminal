# 多策略荐股系统｜M2-B.4 定向收口报告

2026-12-13 · 针对 M2-B.3 独立验收反例复现出的 2 项 P0 与 1 项 P1 做精简定向收口 · 状态：完成，**停止等待独立验收**。本轮不扩范围、不动 Quant / Market / Host / SDK / 原策略 / 原运行、不做 UI / 调度 / 实盘、不执行 33 件导出、不进入 M3、未提交 / 推送 / reset / clean；**已跟踪文件零改动**（`git diff HEAD` 为空）。

全部验收命令真实运行通过：**372 passed**（既有 355 项语义保持 + 本轮 17 项新增回归：16 项单测 + 1 项三进程平台测试；17 项在未修复代码上预跑为 **15 failed / 2 passed**，2 个绿项为不变式对照——冻结宇宙非当期排名标的正权重拒绝、原生生产者宇宙初始化契约锚点）、`ruff` 通过、`scripts/contracts/generate.py --check` exit 0、`scripts/checks/check_i18n.py --owner recommendation --strict` 通过、试点 `--audit` 与基线一致（`96 / 1,920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00`）。

## 1. 三项定向修复（修复前实测 → 修复后实测）

### 1.1 [P0] `targets_ledger_agree` 显式零目标契约对齐原生 SignalRanking 生产者

- **根因**：原生 `modules/quant/native/strategy_presets.py:158` 在每次调仓时对冻结全宇宙 `self.instrument_ids` 内所有可交易标的初始化 `weight = 0.0` 写入 `rebalances.parquet["targets"]`，而 `Signal ranking` 仅包含当期参与排名的成分（真实 #8 交接单中 `ranked_zeros` 为 439–479 只，`ledger_zeros` 为 953–1,106 只）。原实现要求 `ledger_zeros <= section_zeros`（当期排名零权重行），对任何冻结宇宙内的非当期排名标的 100% 误报 `ledger_zero_target_unknown`。
- **修复前实测**：
  - 在 `tests/unit/recommendation_evidence_fixture.py` 中把已在 `invocation.display` 的前成分 `600223.SH`（`FORMER_SLOT = 23`，未出现在任何截面 `Signal ranking`）以显式 `0.0` 写入 `ledger.targets` 与 `ledger.actual`，未修复 `evidence.py` 直接误拒：
    `verdict: rejected`，`targets_ledger_agree` → `status: "failed"`, `code: "ledger_zero_target_unknown"`, `agreed: 0`, `unknownZeroSections: ["1547190000000000000", "1557126000000000000"]`。
  - 对应新增单测预跑：`test_ledger_explicit_zero_for_frozen_universe_non_ranked_symbol_passes` **FAILED**，`test_ledger_explicit_zero_outside_frozen_universe_is_rejected` 基线前置校验 **FAILED**。
- **修复内容**（`modules/recommendation/backend/providers/evidence.py` `_ledger_target_checks`）：
  - 以运行冻结宇宙展示标的集合 `universe_symbols = {symbol for symbol in display_map.values() if isinstance(symbol, str) and symbol}`（去掉 `None` / 非法空值）减去当期正目标键 `expected.keys()` 作为 `allowed_zeros`；
  - 正目标集合与权重仍严格等于 `Signal ranking` 正权重行（`_weights_match(expected, ledger_positive)`），与 `allowed_zeros` 互斥；
  - 冻结宇宙外的未知标的（如 `"999999.SH": 0.0`）仍以 `ledger_zero_target_unknown` 拒绝；冻结宇宙内非排名标的若出现正权重（如 `"600223.SH": 0.01`）仍以 `ledger_targets_mismatch` 拒绝；
  - 同步更新 `tests/unit/recommendation_evidence_fixture.py`（新增 `FORMER_SLOT = 23` / `FORMER_CODE = "600223.SH"` 写入 `ledger.targets` 与 `ledger.actual`）。
- **修复后实测**：4 项单测全部 **PASSED**（`600223.SH: 0.0` 通过并保留进 `explicitZeroTargetSymbols`；`"999999.SH": 0.0` 拒绝 `ledger_zero_target_unknown` 且零写入；`"600223.SH": 0.01` 拒绝 `ledger_targets_mismatch`；原生 `strategy_presets.py` 源码锚点锁定）。

### 1.2 [P0] 消除 `QuantEvidenceSource` 跨事件循环崩溃与死锁

- **根因**：`talyx_sdk.process.ModuleProcess` 的流读写器与 `serve()` 绑定在主事件循环，`_dispatch_frame` 在主循环线程直接调用 `future.set_result(...)`。旧实现 `QuantEvidenceSource.collect` 调用 `asyncio.run(self._collect(...))`：在主事件循环内直接抛 `RuntimeError`，在 `asyncio.to_thread` 工作线程内新建独立事件循环后跨循环 `future.set_result` 不唤醒工作线程 selector，导致永久挂起/死锁。
- **修复前实测**：
  - 真实 `ModuleProcess` + loopback wire 实测旧实现：
    - 主事件循环内调用：`MAIN_LOOP: RuntimeError asyncio.run() cannot be called from a running event loop`
    - `asyncio.to_thread` 内调用：`TO_THREAD: TimeoutError TimeoutError() wire_calls_seen: ['quant.list_runs']`（Host 已收到并回复 `quant.list_runs`，但工作线程永久阻塞，连带退出时触发 `RuntimeWarning: The executor did not finishing joining its threads within 300 seconds.`）。
  - 对应新增 4 项单测 + 1 项三进程平台测试在未修复代码上全部 **FAILED**（`QuantEvidenceSource.collect` 非协程、`record_run_history_async` 缺失、同步入口直接触发 `asyncio.run`）。
- **修复内容**：
  - `modules/recommendation/backend/providers/run_source.py`：彻底移除 `import asyncio` 与 `asyncio.run(...)`，`QuantEvidenceSource.collect` 改为原生 `async def collect(self, object_id: str, run_id: str) -> dict`，在拥有 `ModuleProcess` 管道的主事件循环上直接 `await prove_ownership` 与（仅证明通过后）`await read_run_materials`；
  - `modules/recommendation/backend/history.py`：抽取共享内部步骤 `_prepare_recording` 与 `_consume_and_persist`，新增正式异步入口 `async def record_run_history_async(...)`（`AsyncRunEvidenceSource` 协议）——先经 `asyncio.to_thread(_prepare_recording, ...)` 在工作线程读取 SQLite 绑定修订，再在主事件循环 `await source.collect(...)` 执行公开 RPC，最后经 `asyncio.to_thread(_consume_and_persist, ...)` 在工作线程完成 Parquet 消费验证与 SQLite 原子批次入库；保留同步 `record_run_history(...)` 给同步来源/单测使用，并在误传异步来源时立即关闭协程并抛出 `DomainError(code="async_source_requires_async_recorder")`。
  - 零扩展生产模块路由与公开契约（`entry.py`、`parity.json`、`contract.json` 均保持不动）。
- **修复后实测**：
  - 真实 `ModuleProcess` 事件循环单测全部 **PASSED**：
    - `test_quant_evidence_source_is_async_and_contains_no_asyncio_run`（AST 锁定 `run_source.py` 无 `asyncio` 导入与 `asyncio.run` 调用）；
    - `test_quant_evidence_source_records_history_on_real_module_process_loop`（线程 ID 实测：`quant.list_runs` 与 `quant.read_run_materials` 在主事件循环线程执行，`consume_materials` 与 `publish_history_batch` 在工作线程执行，4 条历史快照成功入库，无 `RuntimeError`、无死锁）；
    - `test_quant_evidence_source_refuses_foreign_workspace_before_materials_on_real_module_process_loop`（跨工作区在 wire 层仅发出 `quant.list_runs`，零 `quant.read_run_materials` 帧，SQLite 零写入、`day_slots == 0`）；
    - `test_sync_recorder_refuses_async_source_cleanly_while_sync_sources_keep_working`（同步入口对异步来源快速拒绝，对 `SyntheticRunSource` 保持原行为）。
  - 隔离三进程平台实测见第 2 节。

### 1.3 [P1] 消除 `example_decision` 报告中的非有限浮点泄漏

- **根因**：`evidence.py` `_example_checks` 在 `actual[symbol]` 为 `NaN` / `±Inf` 时直接将原始 `actual.get(symbol)` 写入 `record("example_decision", ..., postOrderWeight=...)`，导致 `json.dumps(report, allow_nan=False)` 抛 `ValueError`，而 `entry.py` 的 `orjson.dumps` 将其静默抹为 `null`，与正常 `null` 不可区分。
- **修复前实测**：
  - 8 种缺失/非法形态（`missing key` / `empty map` / `null` / `string` / `bool` / `NaN` / `+Inf` / `-Inf`）在未修复代码上 **8/8 FAILED**：
    - `NaN` → `ValueError: Out of range float values are not JSON compliant: nan`
    - `+Inf` → `ValueError: Out of range float values are not JSON compliant: inf`
    - `-Inf` → `ValueError: Out of range float values are not JSON compliant: -inf`
    - `missing key` / `empty map` / `null` / `string` / `bool` → 缺少区分形态的受控字段（`KeyError: 'postOrderWeightStatus'`）。
- **修复内容**（`modules/recommendation/backend/providers/evidence.py` `_invalid_weight_detail` + `_example_checks`）：
  - 不向报告写入原始非有限浮点或任意非数值对象，改为受控可序列化结构：
    - 缺键 / 空映射 → `postOrderWeightStatus="missing"`（不含 `postOrderWeight`）
    - JSON `null` → `postOrderWeightStatus="null"`（不含 `postOrderWeight`）
    - `NaN` / `+Inf` / `-Inf` → `postOrderWeightStatus="non_finite"`, `postOrderWeight="NaN" | "Infinity" | "-Infinity"`
    - 非数值（含 `bool` / `str` / 容器）→ `postOrderWeightStatus="invalid_type"`, `postOrderWeightType=<type name>`
- **修复后实测**：8 种形态全部 **PASSED**，`json.dumps(report, allow_nan=False)` 全部正常序列化，经 `orjson.loads(orjson.dumps(report))` 往返与严格 JSON 一致，且 `NaN` / `Infinity` / `-Infinity` 与 `null`、`missing`、`invalid_type` 严格可区分。

## 2. 隔离三进程平台真实管道实测证据

`tests/platform/test_recommendation_m2a.py::test_m2b4_formal_quant_source_and_async_recorder_on_three_process_platform` 启动 3 个真实隔离模块进程（`market` + `quant` + 临时测试驱动模块 `rec_m2b4_driver` 运行真实 `talyx_sdk.process.ModuleProcess`，在隔离 `data_dir` 内以合成种子运行 `Store` + 正式 `QuantEvidenceSource` + `record_run_history_async`）：

- **修复前**：**FAILED**（`{'ok': False, 'error': {'code': 'record_run_history_async_missing'}, 'materialsReads': 0}`）。
- **修复后**：**PASSED**（与原有 2 项 `test_recommendation_m2a` 平台测试合并运行 3/3 通过，无 `RuntimeError`、无死锁）：
  - **属主工作区**：经真实 `quant.list_runs(scope="workspace", state="completed")` 证明归属 → 经真实 `quant.read_run_materials` 取回物料（`materialsReads == 1`）→ 工作线程消费 Parquet 并原子写入 SQLite → `verdict == "passed"`，`historyCount == 4`、`slotCount == 4`、`channels == ["decision", "simulation"]`，且两期 `explicitZeroTargetSymbols` 均包含前成分 `600223.SH`；
  - **跨工作区（`other`）**：在真实 `quant.list_runs` 阶段即被拒绝（`error.code == "evidence_not_verified"`, `stage == "ownership"`），`materialsReads == 0`（读取物料前即止步），`historyCount == 0`、`slotCount == 0`（SQLite 零写入），属主工作区 4 条快照保持隔离不受影响。

## 3. 改动文件与既有 355 项语义保持

```text
modules/recommendation/backend/providers/evidence.py   # P0-1: _ledger_target_checks 显式零集合对齐冻结宇宙 display_map
                                                       #   (universe_symbols - expected.keys())；
                                                       # P1: _invalid_weight_detail 消除 example_decision 非有限浮点泄漏
modules/recommendation/backend/providers/run_source.py # P0-2: 移除 asyncio.run，QuantEvidenceSource.collect 改为 async
modules/recommendation/backend/history.py              # P0-2: 新增 AsyncRunEvidenceSource + record_run_history_async
                                                       #   (主循环 await RPC，to_thread 消费 Parquet 与原子写 SQLite)；
                                                       #   保留同步 record_run_history 并对误传异步源快速拒绝
tests/unit/recommendation_evidence_fixture.py          # 校正合成账本：纳入前成分 FORMER_CODE=600223.SH (slot 23)
                                                       #   显式 0.0 (targets 与 actual)
tests/unit/test_recommendation_m2b4.py                 # 新增 16 项 M2-B.4 回归测试（预跑 14 failed / 2 passed）
tests/platform/test_recommendation_m2a.py              # 新增 1 项隔离三进程平台实测（预跑 1 failed）
tests/unit/test_recommendation_evidence.py             # 1 处机制迁移：fixture 显式零集合加入 FORMER_CODE (600223.SH)
tests/unit/test_recommendation_m2b.py                  # 1 处机制迁移：fixture explicitZeroTargetSymbols 加入 600223.SH
tests/unit/test_recommendation_m2b1.py                 # 2 处机制迁移：QuantEvidenceSource.collect 改 asyncio.run 调用；
                                                       #   top20 fixture explicitZeroTargetSymbols 为 ["600223.SH"]
docs/strategy-recommendation-m2b4-report.md            # 本报告
```

- **既有 355 项语义保持**：`372 = 355 + 17`。零删除旧测试、零弱化断言；上述 4 处机制迁移均随 fixture 纳入冻结宇宙非排名零目标（`600223.SH`）及 `QuantEvidenceSource.collect` 异步化做对应调整，原有断言语义不变。

## 4. 验收命令与 `git status`

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **372 passed**（15.54s，exit 0） |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | **All checks passed!**（exit 0） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0**（零漂移） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused`（exit 0） |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `{"runId": "run-33d4c144c9af46a9b674ed26229548e5", "decisions": 96, "targets": 1920, "first": "2019-01-11T15:00:00+08:00", "last": "2026-12-01T15:00:00+08:00"}`（exit 0） |
| `git diff HEAD` | **空**（0 行改动，已跟踪文件零修改） |

`git status --short`（全部为既有及本轮 recommendation 未跟踪文件，无任何已跟踪文件修改）：

```text
?? STRATEGY-RECOMMENDATION-PLAN.md
?? docs/handover-recommendation-reviewer.md
?? docs/handover-strategy-recommendation.md
?? docs/strategy-recommendation-implementation-v1.md
?? docs/strategy-recommendation-m0-audit.md
?? docs/strategy-recommendation-m1-final-report.md
?? docs/strategy-recommendation-m1-report.md
?? docs/strategy-recommendation-m11-report.md
?? docs/strategy-recommendation-m12-report.md
?? docs/strategy-recommendation-m2a-report.md
?? docs/strategy-recommendation-m2a1-report.md
?? docs/strategy-recommendation-m2a2-report.md
?? docs/strategy-recommendation-m2a3-report.md
?? docs/strategy-recommendation-m2b-report.md
?? docs/strategy-recommendation-m2b1-report.md
?? docs/strategy-recommendation-m2b2-report.md
?? docs/strategy-recommendation-m2b3-report.md
?? docs/strategy-recommendation-m2b4-report.md
?? modules/recommendation/
?? scripts/csi500_momentum_study.py
?? scripts/strategy_recommendation.py
?? tests/platform/test_recommendation_m2a.py
?? tests/unit/recommendation_evidence_fixture.py
?? tests/unit/recommendation_fakes.py
?? tests/unit/test_recommendation_domain.py
?? tests/unit/test_recommendation_evidence.py
?? tests/unit/test_recommendation_m11.py
?? tests/unit/test_recommendation_m12.py
?? tests/unit/test_recommendation_m1_final.py
?? tests/unit/test_recommendation_m2a1.py
?? tests/unit/test_recommendation_m2b.py
?? tests/unit/test_recommendation_m2b1.py
?? tests/unit/test_recommendation_m2b2.py
?? tests/unit/test_recommendation_m2b3.py
?? tests/unit/test_recommendation_m2b4.py
?? tests/unit/test_recommendation_probe_safety.py
?? tests/unit/test_recommendation_store.py
?? tests/unit/test_strategy_recommendation.py
```

## 5. 停止点

M2-B.4 定向收口完成，在此停止等待独立验收：未执行 33 件导出、未进入 M3、未动 Quant / Market / Host / SDK / 原策略 / 原运行、未做 UI / 调度 / 实盘、未提交 / 推送 / reset / clean。
