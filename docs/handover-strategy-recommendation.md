# 策略调仓单交接

## 试点范围

#8 原策略、原输入钉版和已有回测不动。调仓单是本地研究产物，不接券商、账户或定时任务。完整的目标只从策略撮合前原报表读取，模拟订单、成交和事后持仓另列。

## 使用方式与交付

工作目录为仓库根。使用已经安装 PyArrow 的项目环境；脚本不连接 Host、不读取 SQLite，也不拉取行情。调仓单落在 Git 忽略的 `output/` 下。每份是同一决策 JSON 和 Markdown 的独立目录，先写临时目录再原子发布；相同内容重试复用原件，不同内容不会悄悄覆盖。

```sh
RUN=run-33d4c144c9af46a9b674ed26229548e5
.venv/bin/python scripts/strategy_recommendation.py --run-id "$RUN" --audit
.venv/bin/python scripts/strategy_recommendation.py --run-id "$RUN" --period 2019-05 --out output/strategy-recommendations/v1
.venv/bin/python scripts/strategy_recommendation.py --run-id "$RUN" --observe-at 2026-12-12T03:04:38+08:00 --out output/strategy-recommendations/v1
```

- [首次接受调仓](<../output/strategy-recommendations/v1/run-33d4c144c9af46a9b674ed26229548e5-1547190000000000000/decision.md>)：2019-01-11，原运行在此前没有发出调仓记录，不假定每月首个交易日一定发生。
- [存在拒单的调仓单](<../output/strategy-recommendations/v1/run-33d4c144c9af46a9b674ed26229548e5-1557126000000000000/decision.md>) · [完整 JSON](<../output/strategy-recommendations/v1/run-33d4c144c9af46a9b674ed26229548e5-1557126000000000000/decision.json>)：2019-05-06，20 只各 4.75%、现金目标 5%；22 笔模拟订单，21 笔完成，600277.SH 在目标中但因无可交易行情拒单，模拟事后持仓 0%。
- [月界样张](<../output/strategy-recommendations/v1/run-33d4c144c9af46a9b674ed26229548e5-1704178800000000000/decision.md>)：2024-01-02；[12 月历史锚点](<../output/strategy-recommendations/v1/run-33d4c144c9af46a9b674ed26229548e5-1796108400000000000/decision.md>)：2026-12-01 收盘的模拟决策，不是新出单。
- [12 月当期状态](<../output/strategy-recommendations/v1/2026-12-waiting_data-acabcb42821fc33d/decision.md>)：`waiting_data`，不返回目标，不对真实持仓提买卖差额。`--observe-at` 目前是首期阻断检查，不会自行批准或安装候选滚动版。

## 工程与数据证据

- 源为指定已完成 run 的 [原产物索引](<../data/store/modules/quant/qruns/run-33d4c144c9af46a9b674ed26229548e5/output/result-index.json>) 中 `Signal rebalances` 与 `Signal ranking`，取接受时点、排名全量正权重，联接 [冻结信号](<../data/store/modules/quant/qruns/run-33d4c144c9af46a9b674ed26229548e5/library-values.parquet>)、冻结 ID 映射，另和 [调仓账本](<../data/store/modules/quant/qruns/run-33d4c144c9af46a9b674ed26229548e5/output/strategy/rebalances.parquet>) 核对正权重全量，并单列账本的订单与持仓。公共分页 MCP 摘要仅列权重前十；`format=file` 实测因 `ranks` 空 struct 无法写 Parquet；`read_run_materials` 实测超过 MCP 响应上限。没有为此改公共接口。
- 已核完 96 个接受时点、47,319 行原排名、1,920 个正权重目标。排名分值来自已发布的**中性化/标准化信号**，不是裸波动率。`ts_init` 是模拟信号可用时刻，输入事件截断按这一时钟；`ts_event` 是冻结交易日标签，不等于原始数据采集时间。股票名称来自冻结快照，不声称是当年的历史简称。模拟持仓是原调仓账本的事后估值快照，不是账户或决策时点仓位。
- [原输入断网重放](<../output/strategy8-replay-q1G3911B/comparison.json>)：同一源码、同一冻结输入、Python 3.13.13、Nautilus `2.0.0rc8+talyx.21`。决策、排名/分值、1,851 订单、1,844 成交、375 笔交易、日净值和费用一致；调仓账本仅部分嵌套 JSON 键顺序不同，解析后相等。单据只消费原报表，无策略副本或观测埋点的行为变更需要比较。
- [滚动候选](<../output/strategy8-signal-check-NEZLH8pG/answer.json>)：断网复用原生因子引擎和冻结配置，四个截断检查未发现前视差异，算到 2026-12-08，多 499 行。用旧快照重算时 948,056 行逐值完全等于原钉版；候选和钉版重叠的 948,056 行无覆盖差，最大绝对分差 `3.6746322e-5`。[快照对比](<../output/strategy8-signal-check-NEZLH8pG/snapshot-differences.json>) 显示同历史窗原始收盘、成交量、成分、行业/股本事实内容未变，4 只标的复权价有 8,650 行修订。96 个决策截面的排名顺序、Top20 成员均相同，见[重叠检查](<../output/strategy8-signal-check-NEZLH8pG/overlap.json>)。只替换原历史窗的信号数值再做[候选输入断网重放](<../output/strategy8-candidate-replay-hTL2Q3z0/comparison.json>)：96 期权重、订单、成交、净值和费用仍一致。候选仅落在本地忽略目录，不是已发布版本。
- 12 月首个交易日是 12-01，旧版直到 12-09 才实际发布。用 `availableAt` 回查能看到 12-01 的模拟可用标记，不证明当时库已有数据；需要同时验 `recordedAt`、版本发布时间与实际快照。候选延到 12-08，也无法补做 12-01 的现场决策。12-11 最近交易日的本地中证 500 原始日线为 499/500，缺 301611.SZ 当日行，未判为停牌。点查库值在无确切标签时会向前回退，覆盖核对请用具体 `versionId` 和 `start=end`。
- 操作说明：调查期间，带 `objectId` 的 `quant_validate_factor_formula` 虽是标注只读的工具，仍走了沪深 300 隐式数据准备。其成分子任务 `job_5f74ae1a420d40c0988aa76b729892ee` 已结束；日线子任务 `job_38db4674d69d48a0b0b04ef627ba47cf` 在 28/396 取消确认，部分缓存可能更新。以后只用不带 `objectId` 的语法检查做预检。上述重放与候选计算均由文件系统只读、断网的隔离 worker 完成，没有另开 Host 或改变行情配置。

## 前向与运行门禁

1. 目前不正式出单。下一个月度有效决策前，要先准备独立滚动版本；采用与候选相同的冻结公式、防前视检验和输入配置，保留原钉版，逐期保存来源修订、覆盖和**实际确认时点**。不要直接启用 `autoUpdate` 试错：初始发布可重标历史为模拟可用，自动更新也可能补采，必须和 Market 任务终态及覆盖联动。
2. 实际观察时先确认上月完整、成分版本、信号、行情以及 Market 任务；用同样热身与历史模拟账户状态跑到有效决策事件。策略模拟决策时刻和现场出单时刻分别保存，最早交易时段必须晚于实际收到单据的时刻。迟到后保留研究记录，不能补算后用旧日期充作现场出单。策略跳过时说明是模拟挂单或缺价格等原因；影响只限研究，不推断账户动作。
3. 投研闸门：现有 #8 2018–2026 结果已见，`heldOutFrom` 为空。原 CAGR 6.82%、Sharpe 0.239、最大回撤 -27.98%；原成本情景合计约 108,759 元，既有两倍成本敏感性 CAGR 5.88%、Sharpe 0.186。原报告基准是沪深 300 价格指数，不能说这是对中证 500 的净超额。实测共同窗至 2026-12-04：#8 6.73% 年化、-27.98% 最大回撤；中证 500 **价格指数** 0.29% 年化、-41.81% 最大回撤。仅为历史描述，未计基准分红/产品费用；不能用于晋级。应从首个真实合格月度信号开始做 3–6 期流程与可成交性观察；没有预先锁定的回撤/净超额/成本阈值和可比基准就不升级。暂停时保留历史件，不改回测原件；当前没有面板、定时、通知或券商集成。

## 第二条策略预登记（先登记，再看结果）

中证 500 12–1 动量 Top20（月），与 #8 对照，独立研究。用上一个完整月的最后一个交易日为锚，分别读取往前第 21 和第 252 个交易日的复权收盘价，计算两者比值减一。交易日按冻结交易日序列计数，不用个股自己的交易日计数；任一端点缺失或非正就没有分值，不用更早月份填补。不做中性化、行业或规模调整，不试别的窗口后挑表现好的。只在决策时点的中证 500 成分中，按分数从高到低排序，同分按冻结引擎 ID，取前 20，等权 4.75%／只，目标现金 5%。

以 #8 冻结回测同样的 100 万元资本、日线、`nextOpen`、整手、涨跌停、停牌、退市、现金与费用约束为研究对照。为隔离因子差异，这一轮保留 #8 的接受条件、现有未结订单会阻止调仓、每月最多接受一次；不加入新的撤单或补位规则。有不足 20、缺价格或模拟挂单时记录跳过；对未成交标的保留原目标。月末定分值，次月各有效交易日收盘事件可用，保持组合状态直到下一期。该事件时钟是回测口径，不宣称能在当日实际发布。

比较两条策略的净收益、最大回撤、Sharpe、换手、费用与未成交，同时比较共同有决策月份的选股重叠率。共同历史只能作为探索，不能当成未见样本。基准优先同窗口中证 500 总回报或经核对分红及跟踪成本的可交易 ETF；现有价格指数可做描述性参考，不能替代总回报。正式验证前锁定基准和可接受风险阈值，并做成本压力测试。任何回测结果都不直接触发启用。

本地可用[动量物料准备器](<../scripts/csi500_momentum_study.py>)和现有 Nautilus worker 复跑，按顺序执行，不改 Host。先指定一个新的 `output/` 目录，不能覆盖已有研究：

```sh
ROOT="$PWD"
DIR="$ROOT/output/csi500-momentum-recheck"
.venv/bin/python -m scripts.csi500_momentum_study \
  --frozen-bars data/store/modules/quant/factor-data/8a7db24d54ac45de4761f01b/bars.parquet \
  --out "$DIR"
PY="$ROOT/data/store/python-environments/043872c565554dcdb152/bin/python"
bwrap --ro-bind / / --proc /proc --dev /dev --unshare-net \
  --bind "$DIR" "$DIR" --chdir "$DIR/source" --clearenv \
  --setenv PATH /usr/bin:/bin --setenv HOME "$DIR" --setenv TMPDIR "$DIR/tmp" \
  --setenv MPLCONFIGDIR "$DIR/tmp" --setenv MPLBACKEND Agg \
  --setenv OMP_NUM_THREADS 1 --setenv OPENBLAS_NUM_THREADS 1 --setenv MKL_NUM_THREADS 1 \
  -- "$PY" -B "$ROOT/modules/quant/native/object_worker.py" "$DIR/invocation.json"
```

### 独立历史结果（非样本外）

[比较证据](<../output/csi500-momentum-study-v1/comparison.json>) · [动量原始回测摘要](<../output/csi500-momentum-study-v1/output/outcome.json>)。测试窗口相同，动量经过热身后自 2019-02-01 起接受 95 次月度调仓；934,103 条有效信号、无 NaN。两条策略保留原始账本、研究窗口、仓位和撮合约束。

| 指标 | #8 低波动 | 独立 12–1 动量 |
|---|---:|---:|
| 年化净收益 | 6.82% | 9.18% |
| 最大回撤 | -27.98% | -58.27% |
| Sharpe | 0.239 | 0.309 |
| 平均调仓换手（不含初始建仓） | 38.37% | 69.39% |
| 历史模拟成本合计 | 108,759 元 | 169,242 元 |
| 模拟成交／拒单 | 1,844／7 | 2,122／5 |
| 成本翻倍敏感性：年化 | 5.88% | 8.11% |

95 个共同决策月累计仅 7 个重叠标的月（平均 0.074 个／月），首个动量决策起 1,901 个共同交易日的日收益相关性为 0.521。成本翻倍数值是对原成交结果的额外成本压力估算，不是两倍成本重撮合。动量回撤远大于 #8，不因年化更高就启用。尚无可用于晋级的中证 500 总回报或经核验 ETF 同区间基准，也未预设符合用户风险偏好的阈值；两条均不发布为正式策略调仓单。

70 项相关单测及 Ruff 检查已通过。动量测试覆盖热身、缺失端点不会用上月数据填补、非成分与 NaN 不进入引擎、截断未来数据不改变已出的信号。
