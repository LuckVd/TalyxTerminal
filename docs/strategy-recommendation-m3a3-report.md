# 多策略荐股系统｜M3-A.3 定向收尾报告（含 Market P0 待授权修复方案）

2026-12-14 · 针对 M3-A.2 独立验收新发现的 **1 项 Market 公共能力 P0** 与 **2 项推荐侧 P1** 完成独立复现、推荐侧定向修复、回归验证与 Market 待授权方案编写 · 状态：**推荐侧 P1 修复与 P0 证据/方案已完成，未改动 Market/Quant/Host/SDK，停止等待验收与 Market 修复授权**。

本轮严格遵守边界：
- **零修改** Market、Quant、Host、SDK、#8 原策略源码及任何已跟踪文件（`git diff HEAD --stat` 为空）；
- 未读取任何 Market 私有目录绕过公开接口，未伪造任何证据；
- 未实施 P3，未进入实际当日运行，未开发 UI 或调度，未提交、未推送。

---

## 1. 修复前独立复现实测证据（Before）

在实施任何代码修改前，先独立复现全部 3 项问题并留存实测证据：

| 编号 | 缺陷等级 | 反例构造 | 修复前实测结果 | 危害 |
|---|---|---|---|---|
| 一（P0） | **P0（Market 公共能力阻断）** | 隔离多进程平台 + 真实 `MarketClient` + 正式 `lowvol-daily-v1`；观测日 `2026-12-10`，向 `002032.SZ`（`vi2_d52ad83aaddf4d979aea988721e212a5`）注入 `exDate=2026-12-09`、`knownAt=2026-12-11`、`kind=factor`、`ratio=2.0`、`dividendFactor=1.0` | `market.read_research(data="factors", asOf="2026-12-10T15:00:00+08:00")` 仍返回该条记录，且将 `knownAt` 篡改为 `2026-12-08T16:00:00Z`（即 `exDate` 午夜，`basis="source"`）。结果仍 `status="published"` / `evidenceStatus="verified"`，苏泊尔（`002032.SZ`）由第 **1** 名跌至第 **499** 名，榜首变为 `688235.SH`，Top20 发生替换（移出 `002032.SZ`，补入 `000921.SZ`） | Market 公开接口丢失原始 `knownAt` 且按 `exDate` 过滤 `asOf`，导致未来才已知的复权因子泄露至历史观测日并污染全榜与 Top20 |
| 二（P1） | **P1** | 正常发布 D 日（`2025-11-07` / `2026-06-01`）榜单后，仅新增 D+1 生效且 D+1 才已知的成分并推进 `members revision`（`10 -> 11`），再重跑 D 日 | 抛出 `DomainError(code="nondeterministic", message="the same request key sealed different input manifests")` | `requestKey` 已排除 `revisionsAudit`，但 `verdict.data_quality` 仍携带可变文档版本号 `membersRevision` 进入 `manifest` 与 `payload`，导致未来成分更新打挂历史日重跑 |
| 三（P1） | **P1** | 正式 500 股配方 `lowvol-daily-v1`，`seed=5`，`session_index=265`（`D=2025-11-07`，`dataCutoffAt=2025-11-07T15:00:00+08:00`），向 `vi2_syn_0000` 注入 `exDate=2025-11-06`、`splitFactor=5.0` 的历史复权事件：<br>A）`knownAt="2025-11-07T15:00:00.000001+08:00"`<br>B）`knownAt=None` | 干净基线 Top1 为 `600452.SH`（Top3 `['600452.SH','600400.SH','600179.SH']`）。<br>A）仍 `published`，Top1 变为 `600400.SH`（Top3 `['600400.SH','600300.SH','600100.SH']`）；<br>B）仍 `published`，Top1 变为 `600400.SH`（Top3 `['600400.SH','600300.SH','600100.SH']`） | 毫秒截断（`to_utc_ms`）将 `15:00:00.000001+08:00` 截断为 `15:00:00.000` 放行未来信息；`knownAt=None` 绕过截止时间比较直接参与复权计算 |

---

## 2. 问题一（P0）：Market 复权因子 `knownAt` 丢失 — 明确阻断报告与待授权最小兼容修复方案

> **重要声明**：未经用户批准，本轮**未修改** `modules/market`、`modules/quant`、`host`、`sdk` 的任何一行代码。

### 2.1 根因定位与公开能力阻断结论

1. **`modules/market/backend/actions.py:63-82`（`Actions.factors`）**：
   - `Actions.factors(instrument_id, daily, calendar="24_7", after=None, before=None)` 仅按 `exDate` 切片（`self.events(doc["rows"], after, before)`），**不接受 `as_of` 参数、不按 `knownAt` 过滤、不返回原始 `knownAt` 与 `basis`**。
   - 缓存 `self._factors` 仅以 `(instrument_id, daily)` 为键，版本元组 `(doc["revision"], pointer_rev, rows[0]["exDate"], rows[-1]["exDate"])` 不含 `as_of` 维度。
   - `_work_out` 仅输出 `(times, ratios, dividends)` 三元组，原始 `knownAt` 在此完全丢失。
2. **`modules/market/backend/research.py:436-448`（`Research._rows`）**：
   - `kind == "factors"` 分支调用 `self.market.actions.factors(...)` 时未传入 `as_of`；
   - `given = {int(row["exDate"]) for row in doc["rows"] if row["kind"] == "factor"}` 未按 `as_of` 过滤，未来 `factor` 行仍会覆盖同日历史已知的 `cash_dividend`/`split` 行；
   - 输出过滤使用 `if as_of is not None and ex > as_of: continue`（按 `exDate` 而非 `knownAt` 过滤）；
   - 输出字段硬编码 `"knownAt": str(ex)`，直接将 `exDate` 伪装为 `knownAt`。
3. **为何推荐侧无法在公开接口下证明时点正确性（明确报告阻断）**：
   - `market.read_research(data="actions")` 在 `research.py:430` 明确跳过了 `row["kind"] == "factor"`；
   - `market.read_research(data="factors")` 将 `knownAt` 覆写为 `exDate` 且不按 `knownAt` 过滤 `asOf`；
   - 因此**现有 Market 公开接口不存在任何可验证 `kind="factor"` 真实 `knownAt` 的途径**。严禁通过读取 Market 私有目录 `actions/*.json` 绕过公开接口，故在 Market 公共能力获批修复前，**含延迟披露复权因子（`exDate <= D` 且 `knownAt > cutoff_D`）的时点正确性由 Market 公共能力阻断**。
4. **可重复回归证据**：已固化于 `tests/platform/test_recommendation_m3a_platform.py::test_m3a3_p0_market_factor_known_at_loss_reproduction_evidence`，可在隔离多进程平台上稳定复现（未触碰任何生产数据或配额文件）。

### 2.2 待授权 Market 最小兼容修复方案（不擅自实施，待批准后执行）

仅涉及 `modules/market/backend/actions.py` 与 `modules/market/backend/research.py`（零公共契约列变更）：

1. **`asOf` 过滤（先过滤再计算）**：
   - 在 `Actions` 新增供研究查询使用的 `factor_rows(instrument_id, daily, calendar="24_7", after=None, before=None, as_of=None)`（或给 `_work_out` 增加元数据输出路径），在进入 `reference_days` 与 `_work_out` **之前**先按 `as_of` 过滤 `doc["rows"]`：
     - 若 `row.get("knownAt")` 非空，解析精确 `known = int(row["knownAt"])`，当 `as_of is not None and known > as_of` 时剔除该行；
     - 若 `row.get("knownAt")` 缺失（`None`），推荐方案：**保留 `knownAt=None` 且在 `as_of is not None` 时不静默放行/不伪造 `exDate`**（或透传 `knownAt=None` 让下游严格 PIT 门禁显式阻断；若需兼容历史无 `knownAt` 行，须由用户明确拍板是否允许回退 `exDate`——建议**绝不静默伪造 `exDate`**）。
2. **保留原始 `knownAt`**：
   - `research.py:446-448` 停止硬编码 `"knownAt": str(ex)`，改为输出每条因子实际来源行的原始 `knownAt`（纳秒时间戳字符串；缺失则为 `None`）。
   - `basis="source"`（来自 `kind="factor"` 行）：`knownAt` 等于该 `factor` 行的原始 `knownAt`。
   - `basis="computed"`（来自 `split` / `stock_dividend` / `cash_dividend` 行）：
     - 单条 `split` / `stock_dividend`：`knownAt` 等于该行原始 `knownAt`；
     - 同日合并的多条 `cash_dividend`：`knownAt` 取参与合并的所有 `cash_dividend` 行原始 `knownAt` 的最大值（`max(known_i)`；若任一行 `knownAt` 缺失则结果为 `None`）。
3. **同日多个公司行动的精确处理**：
   - **同日 `factor` + 非 `factor`（如 `cash_dividend`）且 `factor.knownAt > as_of`、`cash_dividend.knownAt <= as_of`**：因先做 `as_of` 过滤再构造 `given`，未来才已知的 `factor` 行已被剔除，不会错误屏蔽当日已已知的 `cash_dividend` 行，正确按 `basis="computed"` 产出。
   - **同日多条 `cash_dividend`（如常规分红 + 特别分红）披露时间不同**：先按 `as_of` 过滤后合并 `cash_by_ex[ex]`，在 `as_of` 介于两者之间时仅合并已披露分红，`knownAt` 取已参与分红的最大 `knownAt`；待特别分红披露后再合并两者并更新 `knownAt`。
   - **同日 `split` + `cash_dividend`**：沿用 `_work_out` 分别产出两条因子记录，各自携带自身原始 `knownAt` 与 `basis="computed"`。
   - **同日多条 `factor`**：`Actions.write` 已按 `(exDate, "factor")` 去重，同日最多 1 条 `factor`。
4. **缓存键设计（`Actions._factors`）**：
   - `as_of is None`（`modules/market/backend/data.py:740` 实时/K线复权热路径）：保持现有 `(instrument_id, daily)` 单槽缓存与 `(doc["revision"], pointer_rev, first_ex, last_ex)` 版本校验完全不变，零性能退化、零内存膨胀。
   - `as_of is not None`（`research.py` 时点研究查询）：**绝不复用或污染 `as_of=None` 的缓存槽**；直接按过滤后的行集计算（或使用带 `as_of` / 过滤行指纹的有界 LRU），避免不同历史 `asOf` 互相串缓存或驱逐实时行情缓存。
5. **`computed` / `source` 因子语义**：
   - `basis="source"` 当且仅当该 `exDate` 存在通过 `as_of` 过滤的 `kind="factor"` 行；
   - `basis="computed"` 当且仅当由通过 `as_of` 过滤的 `split` / `stock_dividend` / `cash_dividend` 计算得出（`reference_close` 读取 `exDate` 前一交易日收盘价，当 `exDate <= as_of` 时严格为历史收盘价）。
6. **向后兼容影响评估**：
   - `Actions.factors(instrument_id, daily, calendar="24_7", after=None, before=None)` 签名与三元组返回值 `(times, ratios, dividends)` **100% 保持不变**，`data.py:740` 零改动；
   - `market.read_research(data="factors")` 公开契约列集合 `("instrumentId", "exDate", "splitFactor", "dividendFactor", "knownAt", "basis")` **100% 保持不变**（`scripts/contracts/generate.py --check` 零契约破坏）；
   - 仅修正 `asOf` 过滤语义与 `knownAt` 字段真实值；批准实施后，需将 `test_m3a3_p0_market_factor_known_at_loss_reproduction_evidence` 翻转为正向阻断/防泄露断言（验证 `002032.SZ` 保持第 1 名、`knownAt=2026-12-11` 的因子不再泄露到 `2026-12-10`），并同步补充 Market 单元测试覆盖上述同日多行动与缓存隔离场景。

---

## 3. 问题二与问题三（P1）推荐侧定向修复要点

### 3.1 P1（问题二）：修复 `requestKey`、`manifest`、语义摘要与审计版本一致性

- **剥离可变文档版本号与 PIT 语义输入**（`modules/recommendation/backend/watch_engine.py`）：
  - 从 `verdict.data_quality` 移除上游可变文档版本号 `membersRevision`（与 `bars`/`factors`/`classification`/`shares` 版本号保持完全一致：全部归入 `revisionsAudit`，不进入 `manifest` 与 `payload` 语义摘要）。
  - `sealed_watch_input_fingerprint` 中：`pit_bar_items` 改为仅遍历当日有效活跃集合 `active_ids`（防止无关未来标的的行情污染历史日 `pitBarsDigest`）；`pit_members` 纳入 `(instrument_id, symbol, coverage_class, exclusion_code)`，确保任何真正改变 D 日成分或排除状态的修订必然改变 `requestKey` 并生成新修订。
- **零放宽 Store 校验、零丢失审计证据**（`modules/recommendation/backend/watch.py`，`store.py` 与 `domain.py` 零改动）：
  - `Store.save_manifest`、`Store.publish_snapshot` 与 `NON_SEMANTIC_KEYS` 保持 **100% 严格不变**，绝不全局放宽一致性校验。
  - 每次发布与复用均通过既有 `store.audit_event(..., "watch_revisions_audit", ...)` 将完整 `revisionsAudit`（含 `members`、`barsDigest`、`factorsDigest`、`classificationDigest`、`sharesDigest`、`reused`、`snapshotId`、`manifestId`、`requestKey`）持久化写入 `audit_log`；阻断尝试在 `error_payload` 中同步留存 `membersRevision`。
  - 效果：未来成分更新推进 `members revision` 且不改变 D 日有效输入时，原快照与原 manifest 逐字节无损复用（`reused=True`, `revisionNo=1`），并在 `audit_log` 留下完整复用审计；真正影响 D 日成分/分值的修订产生新 `requestKey` 与 `revisionNo=2`，原 `revisionNo=1` 证据完好保留。

### 3.2 P1（问题三）：精确纳秒时间边界与缺失 `knownAt` 明确阻断

- **零截断精确纳秒解析**（`modules/recommendation/backend/watch_engine.py`、`modules/recommendation/backend/providers/market_watch.py`）：
  - 新增 `_parse_iso_ns_strict`：严格校验 ISO-8601 格式、真实日历日期、必带时区（拒绝无时区 naive 时间戳与非法日期）、支持 1~9 位小数秒并采用纯整数 UTC 纳秒算术计算（零浮点误差、零毫秒截断）。
  - 精确覆盖全部边界：等于截止时间（含 `Z` / `+08:00` / `-05:00` 等时区等价转换）允许参与；早于截止时间允许参与；晚于截止时间哪怕 **1 微秒**（`.000001`）或 **1 纳秒**（`.000000001`）严格排除。
  - 保留 `cutoff_ms` 可选参数向后兼容既有直接调用方，内部全部升级为精确 `cutoff_ns`。
- **缺失 `knownAt` 无可信替代证据时明确阻断**：
  - `_extract_pit_factor_events`：当 `knownAt` 为 `None` 或键缺失时，直接抛出 `DomainError(code="missing_factor_known_at")` 并转为 `blocked`（`CoverageClass.INVALID`，`invalidCount=1`），绝不静默参与复权计算。
  - 同步在 `members`、`classifications`（`resolve_industry_pit`）、`shares`（`resolve_shares_pit`）统一采用精确 `cutoff_ns` 并在缺失 `knownAt` 时明确阻断（`missing_known_at`）。

---

## 4. 修复后实测与 12 个真实历史交易日逐项比对

### 4.1 修复后反例实测（After）

| 反例 | 修复后状态 | 关键证据 |
|---|---|---|
| 一（P0，Market 暂未授权修改） | **已固化可重复证据并明确报告阻断** | `test_m3a3_p0_market_factor_known_at_loss_reproduction_evidence` 通过，证实 `market.read_research(data="factors")` 覆写 `knownAt` 并导致 `002032.SZ` 跌至 #499；待用户批准 §2.2 方案后在 Market 侧实施修复 |
| 二（P1，未来成分更新推进 `members revision`） | **`published`（`reused=True`, `revisionNo=1`）** | 单元测试与真实多进程 `MarketClient` 平台测试均通过：原 `snapshotId`、`manifestId`、`requestKey`、`resultDigest` 逐位不变，原快照与原 manifest 零改动，`audit_log` 完整留存发布与复用双份 `revisionsAudit`；Store 语义篡改仍抛 `nondeterministic`；真实 D 日修订正确生成 `revisionNo=2` |
| 三-A（P1，`knownAt = D 15:00:00.000001+08:00` / `.000000001` / 跨时区） | **`published`（复用干净基线，零污染）** | Top1 保持 `600452.SH`，Top3 保持 `['600452.SH','600400.SH','600179.SH']`，全榜与 `requestKey` 与干净基线逐位一致；等于/早于截止时间（含 `+08:00`/`Z`/`-05:00`）正确参与复权 |
| 三-B（P1，`knownAt=None` 或键缺失 / 非法时间） | **`blocked`（`published=False`, `snapshotId=None`）** | `exclusionCode="missing_factor_known_at"`（缺失）或 `"invalid_factor_known_at"`（非法/无时区/非法日期/超 9 位小数），`invalidCount=1`，零未捕获异常；`members`/`classifications`/`shares` 缺失 `knownAt` 同步阻断 |

### 4.2 12 个真实历史交易日隔离重跑与 M3-A.2 基线全量比对

在隔离多进程平台上重跑 `output/recommendation-m3a/run_m3a_replay.py`（耗时 **141.97s**，exit 0），与 M3-A.2 基线 12 份 JSON 逐日逐股全量比对：

| 交易日 | 状态 | `ranking` 全榜（共 5483 条） | `targets` Top20 | `exclusions` | `diff` | `preprocessingStats` | `recipeVersion` / `recipeDigest` | 差异说明（全部可解释） |
|---|---|---|---|---|---|---|---|---|
| `2026-06-12` | `published` | 498 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 仅 `dataQuality.membersRevision` 移至 `revisionsAudit.members=190` 与 `audit_log`，以及 `pit_members` 纳入覆盖类别/新回放 `workspaceId`/`bindingId` 引起预期摘要更新 |
| `2026-06-15` | `published` | 494 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-11-30` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-01` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-02` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-03` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-04` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-07` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-08` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-09` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-10` | `published` | 499 条 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | 100% 精确一致 | `1.1.0` 不变 | 同上 |
| `2026-12-11` | **`blocked`** | 无快照 | 无快照 | 100% 精确一致 | `falseExitsReported=False` | 无快照 | `1.1.0` 不变 | 仅 `dataQuality.membersRevision` 移至阻断尝试 `error.membersRevision` |

生产保护实测（`m3a-acceptance-summary.json`）：`baostockQuotaUnchanged=True`、`pilot8AuditUnchanged=True`、`factorWorkJsonUnchanged=True`。

---

## 5. 完整验证与回归命令实测

| 检查项 | 实际执行命令 | 结果 |
|---|---|---|
| 全量推荐 / 治理 / 平台回归（保留全部 418 项原回归 + 新增 4 项 M3-A.3 单测/平台测试） | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_*.py -o addopts='' -q` | **422 passed** (111.16s, exit 0) |
| 12 日真实 CSI 500 隔离回放与 M3-A.2 基线全量比对 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B output/recommendation-m3a/run_m3a_replay.py` + 逐日字段比对 | **12/12 通过**（11 份有效榜 5483 条排名/分值/Top20/排除/diff 100% 一致 + 12-11 阻断保留 + 所有元数据差异已完整解释） |
| Ruff 代码检查 | `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ scripts/daily_watch.py tests/unit/test_recommendation_m3a.py tests/platform/test_recommendation_m3a_platform.py` | **All checks passed!** (exit 0) |
| 公开契约未变更检查 | `.venv/bin/python -B scripts/contracts/generate.py --check` | **exit 0** |
| i18n 严格检查 | `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | `recommendation: 2 texts; 0 shown untranslated; 0 dynamic; zh-CN: 0 missing, 0 unused` (exit 0) |
| #8 回测基线保护检查 | `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit` | `96 / 1920 / 2019-01-11T15:00:00+08:00 / 2026-12-01T15:00:00+08:00` (exit 0) |
| 边界保护检查 | `git diff HEAD --stat` | **空**（Market/Quant/Host/SDK/所有已跟踪文件零改动） |

---

## 6. 改动文件清单

- `modules/recommendation/backend/watch_engine.py`：新增精确整数纳秒解析 `_parse_iso_ns_strict`；在复权因子、成分、行业、股本 PIT 过滤中全面启用 `cutoff_ns` 并在缺失 `knownAt` 时明确阻断；从 `dataQuality` 移除可变 `membersRevision`；`sealed_watch_input_fingerprint` 限定 `pit_bar_items` 至 `active_ids` 并在 `pit_members` 纳入覆盖类别与排除码。
- `modules/recommendation/backend/watch.py`：发布/复用路径通过 `store.audit_event(..., "watch_revisions_audit", ...)` 持久化完整 `revisionsAudit`；阻断尝试在 `error_payload` 留存 `membersRevision`；不改动 `Store` 任何一致性校验。
- `modules/recommendation/backend/providers/market_watch.py`：`_iso_to_ns` 改为无浮点截断的纯整数纳秒计算。
- `tests/unit/test_recommendation_m3a.py`：新增 `test_m3a3_p1_future_member_revision_reuses_snapshot_and_genuine_revision_creates_new` 与 `test_m3a3_p1_exact_known_at_boundary_timezone_and_missing_known_at`。
- `tests/platform/test_recommendation_m3a_platform.py`：新增 `test_m3a3_platform_future_member_revision_reuses_and_real_revision_bumps` 与 `test_m3a3_p0_market_factor_known_at_loss_reproduction_evidence`。
- `output/recommendation-m3a/*`：重新生成的 12 日隔离回放交付产物与摘要。
- `docs/strategy-recommendation-m3a3-report.md`：本报告。

---

## 7. 停止点声明

- 未修改 Market、Quant、Host、SDK、#8 原策略源码或任何已跟踪文件；
- 未实施 P3，未进入实际当日运行，未开发 UI 或调度，未提交、未推送；
- **当前停止，等待独立验收及对 §2.2 Market 公共能力 P0 最小兼容修复方案的授权决策。**
