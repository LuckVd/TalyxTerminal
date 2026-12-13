# 多策略荐股｜M3-A.4 独立验收与下一步

2026-12-13 23:39（UTC+8）｜`main`，HEAD `b17ccf3`，验收对象是当时的**工作树**，仅检出 HEAD 无法复现。Market 有两处已跟踪文件改动；推荐模块、脚本、测试及报告尚未跟踪。本次审阅只新增本文，没有改业务代码、生产数据、服务或定时器。

**结论：上轮三个指定反例通过。建议保留本轮修复，先补下文 A、B 两个时点证据缺口，再验收 M3-B 真实盘后运行。** 当前交付可用于隔离历史研究，不能据此认定现场数据当时可得。本文不是修改公共接口、启动生产任务或发布的授权。

## 1. 下一位实施者先看这里

### A. P0：已发生的复权事件缺 `knownAt`，日榜仍会以 `verified` 发布不同排名

**实测：真实 CSI 500 的隔离副本，正式 `MarketClient`，`lowvol-daily-v1` v1.1.0，观察日 2026-12-10。** 只改变副本的时间证据，不改价格、分红金额、复权数值或股票池。

1. 参考[苏泊尔平台用例](../tests/platform/test_recommendation_m3a_platform.py#L777-L932)，用 `_snapshot_bounded_csi500_market` 建临时库。先发布 12-10 基线，记住同一工作区、绑定和快照。苏泊尔 `002032.SZ` 第 1，分值 `-1.8108981159188666`。
2. 停止隔离进程。在副本中用 `DocumentStore` 读取苏泊尔的 `actions` 文档，仅把 `exDate="1779897600000000000"`（上海 2026-05-28）的 `cash_dividend` 和 `factor` 两行 `knownAt` 设为 `None`，文档 revision 加一。重开隔离进程，复用原工作区、绑定及数据库。不要操作生产文档。
3. 调 `market.read_research(data="factors", start="2025-10-24", end="2026-12-10", asOf="2026-12-10T15:00:00+08:00", fill="none")`，`symbols` 仅传该股票的 instrumentId。基线有 `dividendFactor=0.9476418935`；改后 `rows=[]`、`meta.problem=null`，覆盖起止与来源仍有效。
4. 重跑同一天，实测 `published / verified / passed`，生成第 2 版。苏泊尔掉至第 4，分值 `-1.7148640835152582`，榜首变为 `600060.SH`。本例 Top20 成员集合没变，顺序和分值变了。

**原因**：[事件过滤](../modules/market/backend/actions.py#L90-L108)把“时间未知”和“确定在截止后才知道”一起丢弃。[Market 元数据](../modules/market/backend/research.py#L412-L445)仍报正常，推荐侧[复权门禁](../modules/recommendation/backend/watch_engine.py#L653-L747)看不到原行，只能按已采集、无事件处理。直接给推荐引擎传 `knownAt=None` 的单元测试覆盖不到这个分支。

**最小改法与验收**：对参与窗口内、截至 D 已生效但缺失或无法解析已知时间的必要事件，通过现有 `meta.problem` 等公开错误通道明确报告证据不足；不要伪造 `knownAt=exDate`，也不要只删除未知行。推荐侧应 `blocked`、无新快照、无误报退出，原件不变。增加同日部分缺失、全部缺失、合法迟知、已采集且确无事件四组对照。合法迟知应忽略，真实空数据仍可用，避免一律阻断空列表。若现有契约不能表达，请先提兼容方案。

**影响边界**：核对 11 份发布日榜中 551 只实际参与排名股票的本地公司行动，按各日窗口累计 7,934 次 `factor`、7,888 次现金分红、356 次送股，记录均为 Baostock `knownAt == exDate`。未发现本批样本存在上述缺值；这些是跨日重复计数，且源端日期不能证明实际入库时刻。异常只在隔离副本注入。

### B. P0（Market 公共查询）：已公告、尚未除息时，计算会读取未来收盘价

**实测：合成行情，真实多进程 `market.read_research`，`fill="none"`。** 这条路径影响跨日宽窗口查询。当前[日榜提供器](../modules/recommendation/backend/providers/market_watch.py#L317-L336)传 `end=D`，对照验证没有读到未来除息行，不要把这项误报成现有 11 份日榜已受污染。

1. 用[平台合成行情辅助](../tests/platform/test_recommendation_m3a_platform.py#L117-L231)构造一只 XSHG 股票。注入现金分红 1 元，`knownAt=2026-06-01 00:00+08:00`、`exDate=2026-06-03`。本地时间转 ns 可用同文件 `_day_ns`。
2. 查询 `data="factors", start="2026-05-29", end="2026-06-05", asOf="2026-06-01T15:00:00+08:00"`。仅把副本 06-02 的价格从 10 改到 20，分别重开隔离进程。06-01 的 `computed` 因子从 `0.9` 变为 `0.95`，均返回 `knownAt="2026-05-31T16:00:00Z"`。改 `end="2026-06-01"` 后返回空列表。
3. [查询分支](../modules/market/backend/research.py#L436-L458)现只按 `knownAt` 判断，原先的 `exDate <= asOf` 限制消失。[计算路径](../modules/market/backend/actions.py#L120-L185)使用除息前一交易日价格，且将现金事件的最晚披露时间写为因子已知时间。知道分红金额时未必已知道计算分母。

**最小改法与验收**：仅针对带 `asOf` 的复权因子读路径，先按 `exDate <= asOf` 且 `knownAt <= asOf` 筛选，再做来源覆盖、参考日选择和合并；让 `factor_rows` 与 `factors(as_of=...)` 语义一致。不要只在返回时删行，否则未来缺价仍可能让历史查询失败。保留不带 `asOf` 的行情热路径和原始公告查询语义。验证未来参考价为 10、20、缺失时 D 结果一致；到 06-03 后再分别得到正确数值。补 `D → D+2 → D` 和无 `end` 用例。若业务要求提前展示公告，应与已可用的复权数值分开。

### C. 后续故障恢复项：发布失败后旧尝试停在 `validating`

[发布事务](../modules/recommendation/backend/store.py#L1335-L1422)已经保证审计和结果一起提交或回滚。独立测试在临时库用 `BEFORE INSERT ON audit_log WHEN NEW.action='watch_revisions_audit'` 触发 `RAISE(ABORT, ...)`，首发和复用分别失败后关闭重连。前者无快照、指针或版本收据，后者保留原快照与原收据，均释放租约；恢复后重试成功。但两条失败尝试仍为 `validating / publish`，即使后续成功也没结束。[调用处](../modules/recommendation/backend/watch.py#L240-L266)只在 `finally` 释放租约。

建议在启动调度前，对明确回滚的异常记录失败终态、错误与阶段；若写库也不可用，恢复时核对事务结果和租约后再处理。不要把提交结果不明一律判成失败。此项不推翻原子性验收。

## 2. 复验记录与通过标准

- 相关测试 **464 passed，5 warnings**，263.52 秒，非全库。3 条 `BaostockSource._save_st` 未等待警告，2 条香港交易日历依赖弃用警告；未对照旧版归因。Ruff、公开契约、推荐模块严格 i18n、#8 原回测审计通过（96 期、1,920 个正目标，2019-01-11 至 2026-12-01）。两个 Market 文件在索引和工作树均为 CRLF；默认 `git diff --check` 报行尾，`git -c core.whitespace=cr-at-eol diff --check` 通过，不必整文件换行。
- 原 P0 已转成[正向平台断言](../tests/platform/test_recommendation_m3a_platform.py#L863-L926)：12-09 除权、12-11 才知道的因子不会改变 12-10 全榜，苏泊尔仍为第 1。另用合成数据复测同日两笔分红和拆股，D、D+1、D 依次得到 `0.989914474746`、`0.939486848475 + 2 倍拆股`、原 D 值。非法时区 `+07:60`、`+08:99` 和跨 UTC 年界溢出均返回 `blocked / invalid_factor_known_at`。
- 独立重跑 12 日，140.83 秒。比对的是本次运行前的[工作区交付物](../output/recommendation-m3a/m3a-acceptance-summary.json)，并非一份另存的 M3-A.3 数据库。11 日 5,483 行排名、分值、Top20、排除、预处理、数据质量、配方摘要、日间差异均一致（差异中排除随机快照 ID）。12-11 缺 `301611.SZ`，保留 12-10 榜、无误报退出。原决策快照未改、通知 0、配额及因子工作文件摘要未变。交付库 `quick_check=ok`，无外键错误，11 条首发和 2 条复用版本收据齐全。

### 本轮复跑命令（仓库根目录）

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider \
  tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py \
  tests/governance tests/platform/test_recommendation_*.py \
  tests/unit/test_market_{factors_as_of,research,quant_inputs,public_contract,cn}.py \
  -o addopts='' -q --tb=short
.venv/bin/python -B scripts/contracts/generate.py --check
.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict
.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144c9af46a9b674ed26229548e5 --audit
```

[本机回放辅助](../output/recommendation-m3a/run_m3a_replay.py)位于 Git 忽略目录。直接执行会覆盖交付物；使用下方临时目录复跑。其他机器缺少辅助或本地行情时，平台测试可能跳过，须核对 `skipped`。建议交付前将不含数据的回放辅助纳入可版本化测试目录，不提交本机行情和数据库。

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B - <<'PY'
import importlib.util, json, tempfile
from pathlib import Path
src = Path('output/recommendation-m3a').resolve()
spec = importlib.util.spec_from_file_location('replay', src / 'run_m3a_replay.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
old = {p.name: json.loads(p.read_text()) for p in src.glob('watch-*.json')}
assert len(old) == 12
with tempfile.TemporaryDirectory(dir=src.parent, prefix='review-') as td:
    m.OUT_DIR = Path(td)
    assert m.main() == 0
    count = 0
    for name, ref in old.items():
        got = json.loads((m.OUT_DIR / name).read_text())
        assert ref['status'] == got['status'], name
        if not got['published']:
            assert got['snapshotId'] is None and not got['falseExitsReported']
            assert got['lastValidSnapshot']['sessionDate'] == '2026-12-10'
            continue
        a, b = ref['payload'], got['payload']
        assert b['mode'] == 'replay' and b['validity'] == 'historical'
        count += len(b['ranking'])
        for field in ('ranking','targets','exclusions','preprocessingStats','recipeDigest','dataQuality'):
            assert a[field] == b[field], (name, field)
        def diff(x):
            return {k:v for k,v in x['diff'].items() if not k.endswith('SnapshotId')}
        assert diff(a) == diff(b), name
    assert count == 5483
PY
```

## 3. 停止点

下一轮先把 A、B 写成失败用例，再做最小修复，重跑以上对照。保留所有历史原件；不得通过私读其他模块、补采或降低门禁来消除失败。若需扩展公共契约、改变现有交易或复权默认行为，先提交方案供用户决定。暂不动 Quant、Host、SDK、原策略和生产服务，不安装任务。A、B 通过后，再按[验收规格 §5](strategy-recommendation-implementation-v1.md#L160-L187)准备 M3-B 的实际时钟、任务终态和数据覆盖证据，单独确认现场运行范围。
