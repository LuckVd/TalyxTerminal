# 多策略荐股系统｜M3-A.1 定向修复报告

2026-12-13 · 针对 M3-A 独立验收中构造反例发现的 **2 项 P0** 与 **1 项 P1** 缺陷完成定向修复 · 状态：**M3-A.1 修复完成，停止等待独立复验**。

本轮严格在 M3-A.1 边界内实施：**零修改** Quant、Market、Host、SDK 及任何已跟踪文件（`git diff HEAD --stat` 为空）；**零修改** #8 原策略源码与公开契约；未实施 P3、未进入实际当日运行、未启动自动补采/调度/UI/实盘、未重启 `talyx.service`、未提交或推送。

---

## 1. 修复前反例重放实测（Before）

使用 `tests/unit/test_recommendation_m3a.py` 中的 `_synthetic_bundle(days, session_index=265, n_stocks=500, seed=5)`，在修复前逐一重放：

| 编号 | 缺陷等级 | 反例构造 | 修复前实测结果 | 危害 |
|---|---|---|---|---|
| 基线 | — | 完整 500 只合成输入 | `status="published"`, `universeCount=500`, `rankedCount=500`, `top1=600452.SH`, `top5=['600452.SH', '600400.SH', '600179.SH', '600300.SH', '600100.SH']` | 正常对照 |
| P0-1A | **P0** | 删除最后一条 `members`（仅 499 条），`members_meta` 声明 `total=500` | `status="published"`, `universeCount=499`, `rankedCount=499`, `ranking_changed=True`, `top5=['600452.SH', '600400.SH', '600300.SH', '600100.SH', '600251.SH']` | 残缺 499 只被当作完整池发布，横截面标准化排名被污染 |
| P0-1B | **P0** | 将最后一条活动成员 `knownAt` 设为 `"2099-01-01T00:00:00Z"` | `status="published"`, `universeCount=499`, `rankedCount=499` | 覆盖观测日但 `knownAt` 晚于截止时间的成员被静默丢弃后仍发布 |
| P0-2 | **P0** | 将 `vi2_syn_0000` 的 `bars.close[-4]` 改为 `-1.0` | `status="published"`, `rankedCount=500`, `top1=600400.SH`（原为 `600452.SH`） | 历史窗口非法负价直接参与复权与波动率计算，导致全榜第一名翻转 |
| P1-3 | **P1** | 将 `vi2_syn_0000` 的 `factors` 设为 `{"rows":[],"problem":"not_fetched","revision":0}` | `status="published"`, `rankedCount=500` | 复权因子未采集/报错被静默当作“无复权事件”发布 |

---

## 2. 定向修复范围与实现要点

### 2.1 P0-1：成分股票池完整性验证

- **公开接口元数据保全**（`modules/recommendation/backend/providers/market_watch.py`）：
  - `MarketWatchSource._read_research_all` 不再丢弃 `Research-Output.total` 与分页完整性信息；现完整记录 `total`、`received`、`pages`、`truncated`、`paginationError`（含跨页 `total` 漂移与重复游标检测）、`unmapped`、`note`、`metaPresent`，并在 `collect` 中写入 `members_meta`。
- **六层数量口径显式区分**（`modules/recommendation/backend/watch_engine.py`）：
  - 在 `dataQuality` 中明确区分并输出：
    1. 指数预期成分 `expectedConstituentCount`（按配方可选字段或 Market 证据 `expectedCount`/`total` 确定，**不全局硬编码 500**）
    2. 接口实际返回 `receivedMemberCount`
    3. 时点有效成分 `activeConstituentCount`（兼容保留 `universeCount`）
    4. 已映射成分 `mappedConstituentCount`（及 `unmappedConstituentCount`）
    5. 当日行情覆盖 `barCoveredCount`
    6. 可解释排除 `explainableExcludedCount` 与有效输入 `validInputCount`（以及载荷上的有效排名 `rankedCount`）
- **完整性阻断条件**：
  - `members_meta.problem` 非空、`truncated=True`、`paginationError` 非空、`metaPresent=False`、`revision <= 0`、历史起点晚于观测日 `D`；
  - `members_meta.total` 与 `len(bundle.members)` 或 `len(active_members)` 不一致；
  - `members_meta.expectedCount` 或配方可选 `expected_constituent_count`（`modules/recommendation/backend/recipes.py`，默认 `None`，不改变 `lowvol-daily-v1` 的 `recipeDigest`）与 `len(active_members)` 不一致；
  - 任何有效期覆盖观测日 `D`（`start <= D <= end`）但 `knownAt > cutoff_D` 的成分记录（记录 `futureKnownAtMemberCount` 并阻断，不再静默过滤）；
  - 非法有效期（`start > end`）、非法 `knownAt`、未映射成分、重复 `instrumentId`。
- **保护合法场景**：
  - 合法指数成分调整（如 `2026-06-15` 50 调入 / 50 调出）、测试小股票池（`n_stocks=10/25/30`）、以及纯粹发生在 `D` 之后的未来调入记录（`start > D` 且 `knownAt > cutoff_D`，保持 G07 未来不变性）均正常通过。

### 2.2 P0-2：历史价格窗口完整校验

- **完整参与窗口校验**（`modules/recommendation/backend/watch_engine.py`）：
  - 新增 `_parse_and_validate_window_bars`，对实际参与因子计算与热身判定的完整历史窗口 `[window_start_iso, day_iso]` 内**每一条已存在日线记录**进行校验：
    - 列长度不一致（`invalid_bar_columns`）、非法日期（`invalid_bar_date`）；
    - 冲突重复交易日（`duplicate_conflicting_bar_date`）；
    - 非正/非有限/非数值收盘价：`<= 0`、`NaN`、`Inf`、`None`、`bool`（`invalid_historical_close`）；
    - 负值/非有限/非数值成交量（`invalid_historical_volume`）。
  - 在 `evaluate_watch_readiness` 中同步校验所有生效复权因子（`exDate <= D` 且 `knownAt <= cutoff_D`）及 `adjust_close_pit` 复权结果（拒绝非正/非有限/布尔复权因子及非正/非有限复权收盘价），将异常平稳转为 `CoverageClass.INVALID` 阻断，不再在计算阶段静默污染或抛出未捕获异常。
- **语义边界严格保持**：
  - **严格区分合法缺交易日与已存在非法记录**：窗口内某历史交易日缺行（且无 `not_fetched`/`unavailable` 缺口）仍按交易所日历网格保留 `NaN`，维持原生因子 `Ref(1)` / `Std(250, min_periods=1)` 与最小样本量（`insufficient_return_pairs`）语义；已存在但非法的值一律标 `INVALID` 阻断，绝不静默丢弃后发布 `verified`。
  - **严格防未来反向阻断**：`d > day_iso` 的未来行情行与 `exDate > day_iso` / `knownAt > cutoff_D` 的未来复权因子在校验与计算中均严格忽略，未来日期损坏不会反向阻断历史日期 `D`。

### 2.3 P1-3：复权因子证据完整性验证

- **`MarketWatchSource` 完整保留证据元数据**（`modules/recommendation/backend/providers/market_watch.py`）：
  - 对 `factors`（以及 `classification`、`shares`）不再丢弃 `problem`、`start`、`end`、`total`、`truncated`、`paginationError`、`note`、`metaPresent`；当配方 `adjustment="raw"` 或标的 `adjustmentEligible=False` 时显式标记 `notRequired=True`。
- **区分可信无复权事件与证据缺失**（`modules/recommendation/backend/watch_engine.py`）：
  - 新增 `_validate_factor_evidence_and_adjustment`，仅在 `recipe.adjustment != "raw"` 且 `inst.get("adjustmentEligible", True)` 时执行：
    - 显式 `problem`（如 `"not_fetched"`）→ 阻断（`factors_error`）；
    - 缺少文档 / 缺失 `meta` / 分页截断 / `total` 不一致 → 阻断；
    - 带覆盖字段（`start`/`end`）时，要求覆盖区间有效、数据源 `source` 非空（当 `metaPresent=True`），且 `[cov_start, cov_end]` 完整覆盖 `[first_bar_date, day_iso]`（从而即使真实 Market 在 `fill="none"` 未采集时返回 `problem=None` 且 `revision > 0`，也能凭借 `start=None, end=None, source=None` 准确识别并阻断 `factors_coverage_unknown`）；
    - 精简合成字典（无 `start`/`end` 字段）中 `rows=[]` 且 `revision <= 0` 且 `source is None` → 阻断（`factors_unverified`）。
  - **零误伤保护**：
    - 真实已采集但无公司行动的标的（如本地 CSI 500 中 16 只 `rows=[]`、但 `spans` 覆盖窗口且 `source="baostock"` 的股票，即使 `actions` 文档 `revision=0`）正常通过；
    - 原始价格配方（`adjustment="raw"`）与非复权标的（`adjustmentEligible=False`）不受影响。

---

## 3. 修复后实测与 12 个真实历史交易日比对

### 3.1 修复后反例实测（After）

| 反例 | 修复后状态 | `published` | `snapshotId` | `falseExitsReported` | 阻断码 / 关键证据 | 上一有效榜影响 |
|---|---|---:|---:|---:|---|---|
| P0-1A（499 members, `total=500`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained` (`expected=500, received=499, active=499`) | 零污染、无快照 |
| P0-1B（1 条活动成员未来 `knownAt`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained` (`futureKnownAtMemberCount=1`) | 零污染、无快照 |
| P0-2（`bars.close[-4] = -1.0`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained` (`invalidCount=1`, `invalid_historical_close`) | 零污染、无快照 |
| P1-3（`factors problem="not_fetched", revision=0`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained` (`unknownMissingCount=1`, `factors_error`) | 零污染、无快照 |

### 3.2 12 个真实历史交易日重跑与修复前后逐项比对

在隔离多进程平台上重跑 `output/recommendation-m3a/run_m3a_replay.py`（耗时 118.29s，exit 0），并将全部 12 份 JSON 产物与修复前备份逐日逐股比对：

| 交易日 | 状态 | `ranking` 全榜 | `targets` Top20 | `exclusions` | `diff`（不含随机快照ID） | `recipeDigest` | `dataQuality`（预期 / 有效 / 映射 / 当日行情覆盖） |
|---|---|---|---|---|---|---|---|
| `2026-06-12` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-06-15` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-11-30` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-01` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-02` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-03` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-04` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-07` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-08` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-09` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-10` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 一致 | 500 / 500 / 500 / 500 |
| `2026-12-11` | **`blocked`** | 无快照 | 无快照 | 100% 精确一致 | `falseExitsReported=False` | — | 500 / 500 / 500 / 499（`signal_stale`, `coverage_unexplained`） |

---

## 4. 完整验证与回归命令实测

| 检查项 | 实际执行命令 | 结果 |
|---|---|---|
| 全量推荐 / 治理 / 平台回归（原 409 项语义不变 + 新增 4 项 M3-A.1 正反例） | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_*.py -o addopts='' -q` | **413 passed** (30.86s, exit 0) |
| 12 日真实 CSI 500 隔离回放与修复前后全量比对 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B output/recommendation-m3a/run_m3a_replay.py` + 逐日 JSON 对比 | **12/12 精确一致**（11 发布全等 + 12-11 阻断保留） |
| Ruff 代码检查 | `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ scripts/daily_watch.py tests/unit/test_recommendation_m3a.py tests/platform/test_recommendation_m3a_platform.py` | **All checks passed!** (exit 0) |
| 公开契约未变更检查 | `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0** |
| i18n 严格检查 | `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused` (exit 0) |
| #8 回测基线保护检查 | `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00` (exit 0) |
| 生产保护检查 | `git diff HEAD --stat` & `systemctl is-active talyx.service` | 已跟踪文件零改动、`talyx.service` 保持 `active` |

---

## 5. 改动文件清单

- `modules/recommendation/backend/recipes.py`：增加可选 `expected_constituent_count` 字段（默认 `None`，不影响现有 `lowvol-daily-v1` 摘要）。
- `modules/recommendation/backend/providers/market_watch.py`：保留 `read_research` 的 `total`、分页状态与 `factors`/`classification`/`shares`/`members` 完整覆盖证据元数据（不再丢弃 `problem`/`start`/`end`/`metaPresent`）。
- `modules/recommendation/backend/watch_engine.py`：实现 P0-1 成分股票池完整性校验与六层数量输出、P0-2 参与历史价格窗口及复权结果校验、P1-3 复权因子证据完整性校验。
- `tests/unit/test_recommendation_m3a.py`：新增 3 项 M3-A.1 单元测试，覆盖全部 3 类正反例（含 499/500、未来 `knownAt`、`close[-4]=-1`、NaN/Inf/重复冲突/未来损坏不反向阻断、`factors not_fetched`/未采集/短覆盖/合法空复权/原始价配方免误伤）。
- `tests/platform/test_recommendation_m3a_platform.py`：新增 1 项真实多进程平台集成测试，端到端验证 `MarketClient(fill="none")` 链路下未采集复权因子阻断、历史负价阻断与已采集零复权事件放行。
- `docs/strategy-recommendation-m3a1-report.md`：本报告。

---

## 6. 剩余限制与最小兼容提案（未修改 Market 契约）

1. **`market.read_research(data="factors")` 覆盖区间内部空洞限制**：
   - 现状：当前 Market 公开 `read_research(data="factors")` 仅在 `meta` 中返回 `doc["spans"]` 的最外层包络 `start = spans[0][0]`、`end = spans[-1][1]`，且在 `fill="none"` 未采集时 `problem` 仍为 `None`（依赖 `start=None, end=None, source=None` 识别）。
   - 当前能力：本轮修复已能可靠识别未采集、显式 `problem`、外层覆盖不足 `[first_bar_date, day_iso]`、数据源缺失、分页截断与总量不符；但若某标的本地 `actions` 文档出现外层包络覆盖而**中间存在未采集空洞**（多段不连续 `spans`），当前公开契约无法从单对 `(start, end)` 中证明中间无洞。
   - **最小兼容方案（供后续决策，本轮未改 Market）**：在 `Research-Output.meta` 的向后兼容扩展对象中为 `factors`/`actions` 可选返回 `gaps`（与 `read_series.gaps` 同构）或在 `fill="none"` 覆盖不全时填充 `problem="not_fetched"`，不改动任何现有必填字段。
2. **M0 缺口 A2（停牌一等公开证据 / P3）**：
   - 按本轮要求暂不实施 P3，保持 `SUSPENSION_EVIDENCE_SOURCES = frozenset()`，遇无受信任停牌证据的缺日线标的继续诚实阻断。
3. **停止点**：未进入实际当日运行、未提交、未推送，等待独立复验。
