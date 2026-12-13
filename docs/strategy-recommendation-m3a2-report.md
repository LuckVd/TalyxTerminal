# 多策略荐股系统｜M3-A.2 最小定向修复报告

2026-12-13 · 针对 M3-A.1 独立验收新发现的 **1 项真实平台 P0** 与 **2 项 P1** 缺陷完成最小定向修复 · 状态：**M3-A.2 修复完成，停止等待独立复验**。

本轮严格在 M3-A.2 边界内实施：**零修改** Market、Quant、Host、SDK、#8 原策略源码及任何已跟踪文件（`git diff HEAD --stat` 为空）；未实施 P3、未扩展复权覆盖接口、未进入实际当日运行、未启用自动调度/UI/实盘、未重启 `talyx.service`、未提交或推送。

---

## 1. 修复前复现实测证据（Before）

在实施任何代码修改前，先完整复现 1 项真实多进程平台 P0 与 2 项 P1 反例并留存实测结果：

| 编号 | 缺陷等级 | 反例构造 | 修复前实测结果 | 危害 |
|---|---|---|---|---|
| P0 | **P0** | 通过 `output/recommendation-m3a/run_m3a_replay.py` 的 `_snapshot_bounded_csi500_market` 复制真实中证 500 行情至隔离临时目录，将覆盖 `2026-12-10` 的 `002032.SZ` 成分记录 `knownAt` 改至 `2026-12-11`（`1796918400000000000`），走正式 `MarketClient` 链路运行 `2026-12-10` | `status="published"`, `published=True`, `evidenceStatus="verified"`, `dataQuality.status="passed"`, `expectedConstituentCount=499`, `receivedMemberCount=499`, `activeConstituentCount=499`, `rankedCount=498`, Top1 由 `002032.SZ`（苏泊尔）变为 `600060.SH`（海信视像） | Market `research.py` 先按 `knownAt` 过滤再置 `total=len(rows)`，推荐侧又将 `declared_total` 当作 `expectedConstituentCount`，导致残缺 499/499 股票池绕过门禁并直接篡改榜首 |
| P1-1A | **P1** | 合成 500 只、`seed=5`、`session_index=265`，向 `vi2_syn_0000` 注入 `{"exDate":"2025-11-35","knownAt":"2025-11-01T00:00:00Z","splitFactor":5}` | `readiness.ready=True`，仍 `published`，Top1 由 `600452.SH` 变为 `600400.SH`（Top3 由 `['600452.SH','600400.SH','600179.SH']` 变为 `['600400.SH','600300.SH','600100.SH']`） | `adjust_close_pit` 仅做 `[:10]` 字符串截断比较未校验真实日历日期，非法日期直接参与复权并污染全榜 |
| P1-1B | **P1** | 同上样本，将复权事件 `knownAt` 设为 `"BAD"` | 抛出未捕获 `ValueError: Invalid isoformat string: 'BAD'` | 非法时间戳导致运行时异常退出而非明确 `blocked` 结果 |
| P1-2 | **P1** | 在 `D+1` 追加一条未来行情，`close=None` 或 `close="bad"`，通过就绪检查后执行 `compute_daily_watch` | `close=None` 抛 `TypeError: float() argument must be a string or a real number, not 'NoneType'`；`close="bad"` 抛 `ValueError: could not convert string to float: 'bad'` | `compute_daily_watch` 先对全部 `close` 做 `float()` 转换再按日期过滤，导致未来损坏价格反向打挂历史日计算 |

---

## 2. 定向修复实现要点

### 2.1 P0：剥离 Market `total` 的预期规模语义，确立独立预期成分规模校验

- **正式中证 500 配方显式声明独立预期规模 500，并升级版本与摘要**（`modules/recommendation/backend/recipes.py`）：
  - `LOWVOL_DAILY_V1` 设置 `expected_constituent_count=500`，`recipe_version` 由 `"1.0.0"` 升级为 `"1.1.0"`。
  - `DailyWatchRecipe.expected_constituent_count` 仍保持每配方独立可选字段（默认 `None`，**绝不在引擎层全局硬编码 500**）。
  - 配方规范 `universe` 新增 `"expectedConstituentCount": 500`，`recipeDigest` 随之预期更新（详见 §3.2）。
- **严格区分分页返回总量与独立预期成分规模**（`modules/recommendation/backend/watch_engine.py`）：
  - `members_meta["total"]` 仅用于分页与返回条数核对（`len(bundle.members) == declared_total`），并独立输出为 `dataQuality["declaredMemberTotal"]`，**绝不再回退充当 `expectedConstituentCount`**。
  - `expected_constituent_count` 仅来源于 `recipe.expected_constituent_count` 或可信独立规模证明 `members_meta["expectedCount"]`（二者同时存在时必须一致且均等于 `len(active_members)`）。
  - 对于 `universe_kind == "index"` 的配方，若既未配置 `recipe.expected_constituent_count` 又无独立 `members_meta["expectedCount"]`，一律以 `coverage_unexplained` 阻断，拒绝仅凭过滤后的 `total` 发布。
- **小股票池测试使用显式测试配方，零绕过正式配方**（`modules/recommendation/backend/watch.py`、`tests/unit/test_recommendation_m3a.py`、`tests/platform/test_recommendation_m3a_platform.py`）：
  - `run_watch_day` / `run_watch_day_async` 支持传入显式 `recipe: DailyWatchRecipe`（若同时传入 `recipe_id`，必须严格匹配 `recipe.recipe_id`，禁止用测试配方冒充 `lowvol-daily-v1`）。
  - 单元测试与合成 25 股平台测试使用独立 `recipe_id`（如 `test-lowvol-daily-25` / `test-lowvol-daily-30`），正式 `lowvol-daily-v1` 没有任何测试豁免或绕过路径，对任何非 500 股票池均严格阻断。

### 2.2 P1-1：严格校验复权事件日期与时间戳，零未捕获异常

- **严格日历日期与带时区 ISO-8601 时间戳校验**（`modules/recommendation/backend/watch_engine.py`）：
  - 收紧 `_parse_iso_date_strict`：严格要求完整 10 位 `YYYY-MM-DD` 真实日历日期（拒绝 `"2025-11-35"`、非闰年 `"2025-02-29"`、带尾缀垃圾字符 `"2025-11-01garbage"`、空串与非字符串）。
  - 同步收紧 `_ns_to_local_date`（不再跳过 `YYYY-MM-DD` 校验）与新增 `_parse_iso_ms_strict`（拒绝 `"BAD"`、空串、无时区时间戳与非法日期，统一转为 `DomainError`）。
  - 抽离共享解析函数 `_extract_pit_factor_events` 供 `_validate_factor_evidence_and_adjustment`、`adjust_close_pit` 与 `sealed_watch_input_fingerprint` 共同复用：
    - 强制逐条校验 `exDate`（失败报 `invalid_factor_date`）与非空 `knownAt`（失败报 `invalid_factor_known_at`）；
    - 对合法未来事件（`exDate > D` 或 `knownAt > cutoff_D`）继续静默忽略，保持 G07 历史计算完全不受合法未来事件影响；
    - 参与复权的因子继续校验非布尔、有限且严格大于 0；
    - 同步捕获 `members` / `instruments` / `factors` 覆盖区间 / `classifications` / `shares` 中的非法日期或时间戳，统一转换为明确 `blocked`（`CoverageClass.INVALID`），彻底消除未捕获 `ValueError`。

### 2.3 P1-2：先按日期过滤再转换，计算与就绪检查复用同一窗口解析结果

- **统一就绪检查、因子计算与输入指纹的窗口解析逻辑**（`modules/recommendation/backend/watch_engine.py`、`modules/recommendation/backend/providers/market_watch.py`）：
  - `ReadinessVerdict` 保留每个 `VALID` 标的经 `_parse_and_validate_window_bars` 严格校验后的 `[window_start_iso, day_iso]` 窗口行情 `validated_window_bars` 及已验证复权价 `validated_adjusted_closes`。
  - `compute_daily_watch` 移除全量 `[float(v) for v in bar_data["close"]]`，改为直接复用 `verdict.validated_window_bars` 与 `verdict.validated_adjusted_closes`；即便外部传入未带缓存的 `ReadinessVerdict`，也回退调用同一 `_parse_and_validate_window_bars`（严格先解析并按 `[window_start_iso, day_iso]` 过滤日期，再转换数值）。
  - `sealed_watch_input_fingerprint` 同步复用已验证窗口与 `_extract_pit_factor_events`，确保未来 `D+1` 的 `None` / `"bad"` / `NaN` / 负值不触发任何异常且保持 `requestKey` 与历史快照完全一致。
  - `MarketWatchSource._read_raw_bars` 同步改为先按 `int(t) <= end_ns` 过滤再转换数值，并将异常值透传给就绪门禁阻断。

---

## 3. 修复后实测与 12 个真实历史交易日逐项比对

### 3.1 修复后反例实测（After）

| 反例 | 修复后状态 | `published` | `snapshotId` | `falseExitsReported` | 阻断码 / 关键证据 | 历史有效榜影响 |
|---|---|---:|---:|---:|---|---|
| P0（真实 `MarketClient`：`002032.SZ` `knownAt -> 2026-12-11`，返回 `499/499`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained`（`expectedConstituentCount=500`, `declaredMemberTotal=499`, `receivedMemberCount=499`, `activeConstituentCount=499`, `evidenceStatus="blocked"`, `dataQuality.status="blocked"`） | `2026-12-09` 快照完好、零新快照 |
| P0（真实 `MarketClient`：多出 1 只活跃成分，返回 `501/501`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained`（`expectedConstituentCount=500`, `declaredMemberTotal=501`, `receivedMemberCount=501`, `activeConstituentCount=501`） | `2026-12-09` 快照完好、零新快照 |
| P1-1A（`vi2_syn_0000` `exDate="2025-11-35"`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained`（`invalidCount=1`, `exclusionCode="invalid_factor_date"`） | 零污染、无快照 |
| P1-1B（`vi2_syn_0000` `knownAt="BAD"`） | `blocked` | `False` | `None` | `False` | `coverage_unexplained`（`invalidCount=1`, `exclusionCode="invalid_factor_known_at"`，零未捕获异常） | 零污染、无快照 |
| P1-2（`D+1` `close` 分别为 `None` / `"bad"` / `NaN` / `-1.0`） | `published`（历史 D 日不受影响） | `True` | 复用基线快照 | `False` | 全部与干净 D 日 `ranking` / `targets` / `requestKey` 逐位一致；窗口内相同非法值继续阻断（`invalid_historical_close`） | 完全一致 |

### 3.2 预期配方版本与摘要变更记录（显式记录，不伪造一致）

因正式中证 500 配方 `lowvol-daily-v1` 新增独立预期成分规模语义（`universe.expectedConstituentCount = 500`）与门禁规范更新，配方版本与摘要按规范同步变更：

| 字段 | M3-A.1（变更前） | M3-A.2（变更后） | 变更原因 |
|---|---|---|---|
| `recipeId` | `lowvol-daily-v1` | `lowvol-daily-v1` | 保持同一正式日频配方标识 |
| `recipeVersion` | `1.0.0` | `1.1.0` | 新增独立预期成分规模 500 与严格门禁语义 |
| `universe.expectedConstituentCount` | 未设置（隐式回退 `total`） | `500` | 中证 500 独立预期成分数量，不再以 `total` 冒充 |
| `recipeDigest` | `66003cd80d8ebbe902567a756334723cdab31de0e1df55796053a3feb8194b5f` | `e239d8b341e3b66cd0c725f581015e75b3dc81919babfdcec6d1aa677f0f91b3` | `recipeVersion`、`universe.expectedConstituentCount` 与门禁说明变更导致的确定性摘要更新 |

### 3.3 12 个真实历史交易日重跑与 M3-A.1 基线逐项比对

在隔离多进程平台上重跑 `output/recommendation-m3a/run_m3a_replay.py`（耗时 **117.85s**，exit 0），并与修复前备份的 12 份 JSON 产物逐日逐股全量比对：

| 交易日 | 状态 | `ranking` 全榜与分值 | `targets` Top20 | `exclusions` | `diff`（不含随机快照ID） | `recipeVersion` / `recipeDigest` | `dataQuality`（预期 / 返回total / 有效 / 当日行情覆盖） |
|---|---|---|---|---|---|---|---|
| `2026-06-12` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-06-15` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-11-30` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-01` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-02` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-03` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-04` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-07` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-08` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-09` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-10` | `published` | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 500 |
| `2026-12-11` | **`blocked`** | 无快照 | 无快照 | 100% 精确一致 | `falseExitsReported=False` | `1.0.0` → `1.1.0`（预期更新） | 500 / 500 / 500 / 499（`signal_stale`, `coverage_unexplained`） |

附加说明：
- 11 份发布日榜的 `ranking`、`targets`、`exclusions`、`diff`、`preprocessingStats` 与 M3-A.1 基线 **100% 逐位一致**，无任何无解释变化；`dataQuality` 原有字段值零变动，仅新增显式审计字段 `declaredMemberTotal` 用于区分 Market 分页返回 `total` 与独立 `expectedConstituentCount`。
- 实盘隔离附加验收全部通过：G07 真实未来扰动 `maxScoreAbsDiff=0.0`、G10 真实中途断档阻断与跨缺口恢复通过、既有 `decision` 快照 100% 未改动、`baostock-quota.json` 与 `#8` 回测/因子产物哈希完全不变。

---

## 4. 完整验证与回归命令实测

| 检查项 | 实际执行命令 | 结果 |
|---|---|---|
| 全量推荐 / 治理 / 平台回归（原 413 项语义保留 + 新增 4 项 M3-A.2 正反例含真实 `MarketClient` 平台测试） | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_*.py -o addopts='' -q` | **417 passed** (67.68s, exit 0) |
| 12 日真实 CSI 500 隔离回放与基线逐日比对 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B output/recommendation-m3a/run_m3a_replay.py` + 逐日 JSON 对比 | **12/12 通过**（11 发布榜单/分值/Top20/排除/diff 100% 精确一致 + 12-11 阻断保留 + 配方版本摘要预期更新） |
| Ruff 代码检查 | `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ scripts/daily_watch.py tests/unit/test_recommendation_m3a.py tests/platform/test_recommendation_m3a_platform.py` | **All checks passed!** (exit 0) |
| 公开契约未变更检查 | `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0** |
| i18n 严格检查 | `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused` (exit 0) |
| #8 回测基线保护检查 | `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00` (exit 0) |
| 生产保护与边界检查 | `git diff HEAD --stat` & `systemctl is-active talyx.service` | 已跟踪文件零改动、`talyx.service` 保持 `active` |

---

## 5. 改动文件清单

- `modules/recommendation/backend/recipes.py`：`LOWVOL_DAILY_V1` 配置独立 `expected_constituent_count=500`、更新 `recipe_version="1.1.0"` 与门禁描述（确定性更新 `recipeDigest`），引擎不全局硬编码 500。
- `modules/recommendation/backend/watch_engine.py`：
  - P0：`members_meta.total` 仅用于分页返回条数校验并独立输出 `declaredMemberTotal`，禁止回退充当 `expectedConstituentCount`；指数配方缺少独立预期规模或独立证明一律阻断。
  - P1-1：新增 `_parse_iso_ms_strict`、收紧 `_parse_iso_date_strict` 与 `_ns_to_local_date`，抽离 `_extract_pit_factor_events` 统一校验复权 `exDate`/`knownAt` 并在所有证据解析处将非法日期/时间戳平稳转为 `blocked`（零未捕获异常），保持合法未来事件零影响。
  - P1-2：`ReadinessVerdict` 保留已验证窗口行情与复权价，`compute_daily_watch` 与 `sealed_watch_input_fingerprint` 复用已验证窗口（回退亦先按日期过滤再转换），杜绝未来损坏价格反向打挂历史日计算。
- `modules/recommendation/backend/watch.py`：`run_watch_day` / `run_watch_day_async` 支持显式 `recipe` 参数（带严格 `recipe_id` 一致性校验，绝不为正式配方提供测试绕过）。
- `modules/recommendation/backend/providers/market_watch.py`：`_read_raw_bars` 改为先按 `int(t) <= end_ns` 过滤再转换数值，异常值透传给就绪门禁阻断。
- `tests/unit/test_recommendation_m3a.py`：小股票池测试改用显式独立测试配方（保留原全部业务语义）；新增 3 项 M3-A.2 单元测试，完整覆盖 `total` 非充分证明、499/500、499/499、501/501、正常 500、合法成分调整、非法复权日期/时间戳与合法未来事件不变性、未来损坏价格（`None`/`"bad"`/`NaN`/负值）不影响历史日且窗口内非法值继续阻断。
- `tests/platform/test_recommendation_m3a_platform.py`：合成 25 股测试使用显式测试配方（禁止覆盖 `lowvol-daily-v1`）；新增真实 `MarketClient` 多进程平台反例 `test_m3a2_platform_real_marketclient_blocks_filtered_total_499_and_501`（复现真实中证 500 `002032.SZ` `knownAt -> 2026-12-11` 的 `499/499` 以及 `501/501` 阻断，并验证 `2026-12-09` 快照零污染）。
- `output/recommendation-m3a/*`：使用 `lowvol-daily-v1` v`1.1.0` 重新生成的 12 日隔离回放交付产物与摘要。
- `docs/strategy-recommendation-m3a2-report.md`：本报告。

---

## 6. 停止点声明

- 未修改 Market、Quant、Host、SDK、#8 原策略源码或任何已跟踪文件；
- 未实施 P3 及复权覆盖接口扩展；
- 未进入实际当日运行，未启用自动调度、UI、实盘，未提交、未推送；
- **当前停止，等待独立验收。**
