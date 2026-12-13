# 多策略荐股系统｜M2-A.3 交付报告

2026-12-13 · 依据用户 M2-A.3 任务书（审阅者 10 个异常场景逐项修复 + 最终收尾）执行 · 状态：完成，**停止等待独立验收**。本轮不进入 M2-B、不开发日榜、不开发 UI、不安装调度器、不做生产接入。未修改 Quant/Market/Host/SDK、未修改原策略/参数/因子/版本绑定/原始报表/历史运行、未运行真实回测、未触发补采、未重启生产服务、未读取生产私有 SQLite、未复制生产 run、未拼接生产私有目录、未跨模块 import 私有实现、未提交/推送/reset/clean。`store.py` 本轮零改动（已验收，不重构）；`quant_probe.py`、`entry.py` 本轮零改动；试点脚本 `scripts/strategy_recommendation.py` 零字节改动。

## 0. 结论摘要

审阅者构造的 10 个异常场景（覆盖 12 个反例变体）全部按「先写失败测试、再最小修复」完成：修复前 **11/12 变体错误返回 `passed`**、1 个变体（布尔 rank）仅以错误的检查码（`ranking_duplicate_rank`，集合哈希坍缩的偶然拒绝）拒绝；修复后 **12/12 全部结构化 rejected**，每个场景有专属检查码与常驻回归测试锁定。全部改动位于 `evidence.py`（+237 行）、合成 fixture、测试与文档；消费路径、引用解析、归属证明、错误净化逻辑不变。规定验收命令全部通过：**283 passed**（M2-A.2 的 267 项语义全部保持，其中 2 条旧断言按新形状收紧——见 §6.2——新增 16 项）、契约零变化、i18n strict 通过、ruff 通过、试点 audit 与基线一致（96 / 1,920 / 2019-01-11 / 2026-12-01）、全量平台集成套件 84 passed / 14 failed 且 **14 个失败逐一与 M2-A.2 基线记录的既有类属同名对应**（无新增类属，无任何 recommendation 命中，§6.4）。

**诚实声明**：真实 #8 经公开引用通道的黄金核对在本轮**仍未执行、不声称通过**（无获准真实证据样本）。本轮对真实原件的使用仅限两类既有获准事实：(a) 试点 `--audit` 只读对照（工具级，非模块通道）；(b) 上一轮已归档的公开引用清单（`output/recommendation-m2a/probe-answer.json`，用于闭合导出清单，本轮未读取任何生产目录）。合成验证与真实黄金验证在 §8 中分列，不混用。

## 1. 十个独立反例：修复前 → 修复后（实测，非文字声明）

修复前列来自当前（M2-A.2）消费者实测，修复后列来自同一组异常施加到 M2-A.3 消费者的实测；两者由**同一个复现脚本**（`output/recommendation-m2a3/prefix-repro/reproduce.py`）在修复前后各跑一次产生，存档 `prefix-results.json` / `postfix-results.json`。复现调用携带归属证明（`ownership.verified=true`），复现审阅者所见的最宽路径。每行有常驻回归测试（`tests/unit/test_recommendation_evidence.py` M2-A.3 组，16 项）。

| # | 反例 | 修复前（实测） | 修复后（实测） | 检查码 | 回归测试 |
|---|---|---|---|---|---|
| 1 | 同截面两个不同 rank 使用相同 instrument 及其对应分值（信号联接仍成立） | **passed**（两行都通过联接，无任何失败检查） | rejected | `ranking_duplicate_instrument` | `test_M2A3_1_…` |
| 2 | 正权重与零权重标的互换，数量 18、投资总额 0.855 不变，账本同步改写保持一致，不再是 Top-N | **passed** | rejected | `targets_not_top_n`（gold `positiveTargets` 仍=36，即形状而非数量被拒） | `test_M2A3_2_…` |
| 3 | 零权重改为 −0.5（正权重集与总额不变） | **passed** | rejected | `ranking_weight_negative`（辅证 `ledger_zero_target_unknown`） | `test_M2A3_3_…` |
| 4 | 非样例期 ledger.targets 清空 `{}`（样例期检查不受影响） | **passed** | rejected | `ledger_targets_mismatch`（`example_decision` 保持 passed） | `test_M2A3_4_…` |
| 5 | 传入 `{"name":"pilot8-csi500-lowvol-monthly"}` 冒充真实黄金基线 | **passed**（内联字典仅含注册名 → 解析为"名为 pilot8 的空期望集"，19 项内容检查全部空转，归属证明后完整通过） | rejected | 解析结果唯一绑定注册集 → `run_identity_mismatch` 等 18 项失败；`expectationSet.source="registered"` | `test_M2A3_5_…`、`test_M2A3_5b_…`、平台实测 #8 |
| 5-附 | 内联字典携带注册名 + 自选键（`{"name":"pilot8-…","decisions":2,…}`） | （同类洞）内联键顶替注册集 | 拒绝，不产生 verification 应答 | 错误码 `expectations_refused`（stage=probe） | 平台实测 #7 |
| 6 | 两个不同 native 映射到同一稳定 instrumentId（同截面重复稳定标的） | **passed** | rejected | `identity_mapping_conflict`（detail `duplicateInstrumentIds`） | `test_M2A3_6_…` |
| 7 | 删除 `invocation.index.exclusions`（期望要求剔除证据 `exclusionsRows=2`） | **passed**（检查行整体消失） | rejected | `exclusions_cross_check: failed (exclusions_inline_missing)` + `exclusions_shape: not_run` | `test_M2A3_7_…` |
| 8 | 删除 `info.instruments`（期望要求身份映射 `instruments=24`） | **passed**（检查行整体消失） | rejected | `instruments_shape: failed (instruments_reference_missing)` + `display_matches_info: not_run` | `test_M2A3_8_…` |
| 9 | `Signal ranking` → `Signal ranking obsolete`（唯一前缀命中） | **passed**（前缀回退命中） | rejected | `report_missing`（只允许精确标题与 `标题 · 限定符` 形式） | `test_M2A3_9_…`、旧 B 组测试同步收紧 |
| 10a | 信号整数版本 1 → 布尔 `True` | **passed**（`True == 1`） | rejected | `signal_version_not_integer` | `test_M2A3_10_…[signals]` |
| 10b | 决策整数版本 1 → 布尔 `True` | **passed**（`{True} == {1}`） | rejected | `decision_version_not_integer`（detail `versions=["True"]`） | `test_M2A3_10_…[decisions]` |
| 10c | 排名 rank → 布尔 `True` | rejected（但语义错位：以 `ranking_duplicate_rank`+`example_rank_mismatch` 偶然拒绝） | rejected | `ranking_rank_not_integer`（严格类型检查优先） | `test_M2A3_10_…[rank]` |

## 2. #8 及等权 Top-N 合成期望：逐截面语义（新增检查）

任务书要求对照试点脚本 140–173 行的既有校验，但不跨模块依赖、不硬编码某一期标的。消费者在 `evidence.py` 内**重新推导**（`_weights_match` 与试点 `weights_match` 同语义：键集合相等 + 逐值容差 1e-8；未 import 试点脚本），全部为结构规则，N 与符号均从冻结证据与期望动态得出：

1. **排名标的唯一**（问题 1）：每截面 instrument 去重数 = 行数，否则 `ranking_duplicate_instrument`。
2. **稳定 ID 唯一**（问题 6）：`info.sources` 双向一一映射（native→id 不冲突，id→native 不多对一），否则 `identity_mapping_conflict`。
3. **权重有限且非负**（问题 3）：`ranking_integrity` 同时要求 value/weight 有限、weight ≥ 0，否则 `ranking_value_not_finite` / `ranking_weight_negative`。
4. **正权重恰为前 N 名**（问题 2）：每接受截面正权重行的严格整数 rank 集合必须恰为 `1..N`（N=该截面正权重行数，与期望 `perSectionTargets` 交叉核对），否则 `targets_not_top_n`。新旧检查码并存：`targets_structure`（数量/单重/总额）不变。
5. **逐标的目标与账本正权重目标一致**（问题 4）：新增 `targets_ledger_agree`——逐接受截面读取账本 `targets` JSON，按冻结 display 映射（native→展示代码）与排名正权重行**键集合相等、权重逐值相等**比对；三个失败码分层：`ledger_targets_section_missing` / `ledger_targets_unreadable` / `ledger_targets_mismatch`。
6. **现金与显式零权重单独处理**：`CASH` 键不是标的——存在时单独核对 `CASH == 1 − Σ正权重`（容差 1e-6，否则 `ledger_cash_mismatch`）；账本显式零键必须 ⊆ 该截面排名零权重标的（否则 `ledger_zero_target_unknown`），不要求排名零标的全部出现在账本（不超出原始语义可证范围）。
7. **不从执行侧倒推**：函数只读账本 `targets` 与排名两处；orders/fills/positions 不参与目标推导（账本行读取列投影仅 `at/targets`）。
8. 检查依赖缺失时一律 `not_run`（`ledger_or_ranking_unresolved` / `ranking_unreadable`），不缺席、不冒充通过。

合成 fixture 同步补齐真实原始语义（fixture 变更的唯一一点）：账本 targets 每截面含 18 正权重 + 2 个显式零权重（排名在场但未入选的 slot）+ `CASH=0.145`，与 #8 原始 `targets` 列语义同构（正例全绿由 `test_M2A3_positive_fixture_…` 锁定）。

## 3. 黄金基线真实性（问题 5）

- **注册名唯一绑定**：`expectations_of({"name":"pilot8-csi500-lowvol-monthly"})` 返回注册集 `PILOT8` 本体；`is PILOT8` 成立。字符串路径行为不变。
- **禁止内联冒用**：`GoldenExpectations.from_dict` 对「注册名 + 任意其他键」抛 `ExpectationsRefused`（`ValueError` 子类，`code="expectations_refused"`），probe 应答 `{"error":{"code":"expectations_refused","stage":"probe"}}` 且无 `verification`（平台实测）。未知键的既有拒绝改为同一异常类型（原 `pytest.raises(ValueError)` 语义保持）。
- **不完整/空期望集不得完整 passed**：新增 `COMPLETE_FIELDS`（run_id、decisions、ranking_rows、per_section_targets、weight_each、signal_name、signal_field、signal_version、signal_version_id、params_digest 十项）。`_finish` 对缺项期望集把 `passed` 压到 `degraded` 并追加 limitation `expectations_incomplete`（注明缺失字段）。空期望集（无 expectations 的诊断路径）维持原状：内容检查 `not_run` → 至多 degraded。
- **报告区分 registered / inline**：新增 `report["expectationSet"] = {name, source: "registered"|"inline"|null, complete, pinned[], missing[]}`；`report["expectations"]` 仍为名字符串（旧断言形状不变）。registered 仅来自 `REGISTERED`；inline 来自调用方 dict；`pinned` 列出全部已钉字段，`missing` 列出完整集缺失字段。
- **正例保留**：完整合法合成期望集（fixture 全集，complete=true）在归属证明下仍然 `passed`（`test_M2A3_5d_…`、平台实测 #1），未因收紧而失去完整通过能力。

## 4. 身份与证据完整性（问题 6/7/8 + 通用规则）

- **问题 6**：`identity_mapping` 检查扩展为双向一一：新增 id→native 多对一检测（`shared` 表），失败码仍 `identity_mapping_conflict`，detail 新增 `duplicateInstrumentIds`。同截面重复稳定标的在映射层即拒绝（另由问题 1 的截面去重兜底）。
- **问题 7**：`invocation.index.exclusions` 被删而期望要求剔除证据（`exclusions_rows` 非空）或索引仍声明该表时，`exclusions_cross_check` 以 `exclusions_inline_missing` **failed** 记录、`exclusions_shape` 以 `not_run` 记录——检查行永不消失。invocation 整体缺失时同样补 `not_run(exclusions_cross_check/exclusions_shape, "invocation_unresolved")`。原三支路径（inline 存在 × 表存在/缺失）行为不变。
- **问题 8**：`info.instruments` 被删而期望要求 `instruments` 时，`instruments_shape` 以 `instruments_reference_missing` **failed** 记录；info 引用整体缺失时以 `reference_missing` 记录；辅助交叉检查 `display_matches_info` 无证据可跑时记 `not_run(info_instruments_missing)`。原计数核对路径（`instruments_count_mismatch`）不变。
- **通用规则**：本轮新增/扩展的必需检查（`targets_top_n`、`targets_ledger_agree`、`decision_version` 类型、`signal_version` 类型、`instruments_shape`、`exclusions_cross_check`）在依赖缺失时全部落 `not_run` 并带原因；`_finish` 的判决规则不变——任一 failed → rejected；任一 not_run → 至多 degraded；归属证明 + 全部 passed + 完整期望集 → passed。减少检查项目不可能换取 passed。

## 5. 类型与语义（问题 9/10）

- **问题 9**：`match_report` 删除裸前缀回退（原 `partial` 分支）。现仅两形式：精确标题、`标题 · 限定符`（均限 `kind=="table"`）。唯一前缀命中不再存在——`Signal ranking obsolete` → `report_missing`。对旧测试的唯一影响：`test_B_account_siblings_…` 的期望码由 `report_title_ambiguous` 改为 `report_missing`（意图不变：Account 家族歧义仍拒绝、绝不默认选第一张；比旧码更严格——不再有任何前缀回退路径）。
- **问题 10**：新增 `_strict_int`（`isinstance(int)` 且非 `bool`），应用于：信号行 `version`（新码 `signal_version_not_integer`，先于值比对）、决策行 `version`（新码 `decision_version_not_integer`，仅在数值集合本身等于期望时归因类型错误，否则保持 `decisions_structure_mismatch` 的既有归因——旧字符串/错版本用例的断言不受影响）、排名 `rank`（新码 `ranking_rank_not_integer`，优先级最高）。`signal_pin` 的严格整数检查（M2-A.2 已有）保持。布尔 True 在三个位置均被拒绝（§1 表 10a/10b/10c）。

## 6. 测试与检查命令（真实运行结果）

### 6.1 规定验收命令

| 命令 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/unit/test_recommendation_*.py tests/unit/test_strategy_recommendation.py tests/governance tests/platform/test_recommendation_m2a.py -o addopts='' -q` | **283 passed**（= 267 全部保持 + 16 新增 M2-A.3；本轮两次全跑均 283） |
| `.venv/bin/python -B scripts/contracts/generate.py --check` | exit 0（契约零变化） |
| `.venv/bin/python -B scripts/checks/check_i18n.py --owner recommendation --strict` | 2 texts; 0 shown untranslated; 0 dynamic; zh-CN 0 missing, 0 unused |
| `.venv/bin/python -B -m ruff check --no-cache modules/recommendation/ tests/unit/*recommendation*.py tests/platform/test_recommendation_m2a.py` | All checks passed |
| `.venv/bin/python -B scripts/strategy_recommendation.py --run-id run-33d4c144… --audit` | `96 决策 / 1,920 正目标 / 首 2019-01-11T15:00+08 / 末 2026-12-01T15:00+08`，与基线逐项一致（试点脚本零字节改动，md5 `2b440e01…`） |
| 复现脚本（前后各一次） | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B output/recommendation-m2a3/prefix-repro/reproduce.py <out.json>`：修复前 11×passed；修复后 12×rejected |

### 6.2 原 267 项测试语义保持情况（逐条说明，仅 2 处收紧，无删除/弱化）

1. `test_B_account_siblings_are_never_selected_for_the_state_role`：期望码 `report_title_ambiguous` → `report_missing`（问题 9 要求删除前缀回退；该场景仍被拒绝，且新行为覆盖面更广——任何前缀形式都不再命中）。
2. `test_C_integer_version_and_version_id_string_are_not_conflated`：`signal_linkage` 期望码 `signal_version_mismatch` → `signal_version_not_integer`（versionId 字符串在整数列现在先归因类型错误；仍拒绝，归因更精确）。

其余 265 项断言逐字未动；16 项新测试（12 个场景函数，其中 1 个参数化 ×3）全部**先在修复前跑出失败**（修复前运行记录：16 failed），再修复转绿。

### 6.3 平台归属正反测试（保持并扩展）

`tests/platform/test_recommendation_m2a.py`：属主工作区 verify → `passed`（expectationSet `source="registered"` 断言不适用于正例——正例仍为 inline 完全集 `synthetic-smoke`，`complete=true`）；跨工作区 → ownership 阶段拒绝且不读材料；user/module 调用方一致性；mode 白名单；默认不注册——全部原样保持。**新增两路平台实测**：内联冒用注册名（`expectations_refused`，无 verification）；仅名选择（绑定注册集 → rejected + `run_identity_mismatch` + `expectationSet.source="registered"`、`complete=true`）。

### 6.4 全量平台集成套件（独立复跑，非仅推荐项）

`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m pytest -p no:cacheprovider tests/platform -o addopts='' -q` → **84 passed / 14 failed / 8 skipped**（18 分 10 秒）。14 个失败逐一对照 M2-A.2 基线（§11.1 的全量清单中属 platform 目录的子集）：`test_third_party` ×2（uv 可执行缺失）、`test_workspaces` ×4（300s 时序）、`test_ai`（catalog）、`test_http`（error body）、`test_quant` ×2、`test_quant_market`、`test_quant_workspace_changes`、`test_developer_recorded_changes`（平台集成 7 项）、`test_recorded_changes::test_chart_restores…`（已记录抖动组）——**逐名同名对应，无新增类属；`test_recommendation_m2a` 在通过集内**。多数失败尾部为本机已记录的 `no_proxy=[::1]` → `httpx.InvalidURL: Invalid port ':1]'` 环境伪影。

## 7. 合成验证通过 vs 真实黄金验证通过（分列）

| 类别 | 内容 |
|---|---|
| 合成验证通过（单元 + 平台，隔离种子） | §1 全部 12 变体拒绝路径与正例路径；`tests/unit/test_recommendation_evidence.py` 82 项（含 M2-A.3 组 16 项）+ 探针安全 10 项 + M1/M1.1/M1.2/M2-A.1 回归保持；平台双工作区归属正反 + 冒用拒绝 |
| 真实历史对照通过（试点授权级，非模块通道） | `--audit`：96 / 1,920 / 2019-01-11 / 2026-12-01（只读工具级对照） |
| 真实黄金公开消费链 | **未执行、未声称通过**：无获准真实证据样本；pilot8 期望集仍只验证了「拒绝合成 run」的路径 |
| 存在阻断 | 真实 #8 经公开引用通道的逐项黄金核对（等待 §9 导出方案的裁决）；任何生产接入 |

## 8. 真实证据最小导出方案：闭合文件清单（本轮未执行）

清单来源为**已归档的公开事实**（`output/recommendation-m2a/probe-answer.json` 的引用清单，M2-A 轮已获准并公开引用），本轮未读取任何生产目录。清单闭合：**33 件**，无通配符，无"其余文件"存档于 `output/recommendation-m2a3/export-manifest-plan.json`（逐件列出）：

- 顶层冻结产物 3：`invocation.json`、`info.json`、`library-values.parquet`（不含 `bars/prices/stock-sessions` 三张大表）；
- 结果索引 1：`output/result-index.json`；
- 索引声明工件 21：`output/python/001---8---500----Top20---/`（`report-0..17.parquet` 18 件、`manifest.json`、`native-result.json`）+ `output/data/index-exclusions.parquet`；
- 策略账本目录 8：`output/strategy/{rebalances,orders,order…}`——`rebalances.parquet`（消费者必需）+ `decisions/fills/log/orders/trades.parquet`、`results.json/work.json`（M2-A.2 方案中"其余 json/parquet 工件"的通配，本轮按归档清单闭合为 8 件枚举）。

元数据要求：逐件 sha256 + 字节数 + run 根相对路径（与返回键同口径）；校验只断言清单内 sha256，不拼接生产路径；消费者照常只按返回引用集合消费。生命周期沿用 M2-A.2 §8（用户批准后由用户在仓库外生成只读 tar 放入约定忽略目录，验收后删除；模块与测试不持久化绝对路径）。**批准前真实黄金核对保持 skip/blocked；本轮未执行任何导出。**

## 9. 改动文件与 git status

本轮实际改动（全部为未跟踪文件；已跟踪文件零改动，`git diff HEAD` 为空；`store.py`、`quant_probe.py`、`entry.py` 零改动）：

```text
modules/recommendation/backend/providers/evidence.py      # M2-A.3：逐截面目标语义(唯一/Top-N/非负/账本一致+现金/显式零单独)、
                                                          #   注册名唯一绑定+内联冒用拒绝+完整性门(expectationSet 报告)、
                                                          #   身份双向一一、必需剔除/身份证据检查不缺席(not_run 分层)、
                                                          #   报表仅精确/限定符匹配、严格整数(信号版本/决策版本/rank)
tests/unit/recommendation_evidence_fixture.py             # 账本 targets 补齐真实原始语义：显式零权重条目 + CASH 单列
tests/unit/test_recommendation_evidence.py                # +16 M2-A.3 反例回归(修复前实测 16 failed)；2 条旧断言按新形状收紧(§6.2)
tests/platform/test_recommendation_m2a.py                 # +2 平台实测：内联冒用→expectations_refused；仅名→注册集拒绝
docs/strategy-recommendation-m2a3-report.md               # 本报告
output/recommendation-m2a3/prefix-repro/reproduce.py      # 10 场景 ×12 变体复现脚本（修复前后共用，构造与修复无关）
output/recommendation-m2a3/prefix-repro/prefix-results.json   # 修复前实测（11×passed + 1 错码拒绝）
output/recommendation-m2a3/postfix-results.json               # 修复后实测（12×rejected）
output/recommendation-m2a3/export-manifest-plan.json          # 闭合导出清单（33 件，未执行）
```

## 10. 停止点

M2-A.3 交付完成，在此停止等待独立验收：不进入 M2-B、不开发日榜、不开发 UI、不安装调度器、不做生产接入、不执行导出、不提交/推送/reset/clean。验收关注建议：①以 `reproduce.py` 在工作树重跑对照 `prefix/postfix-results.json`（脚本在修复前后共用，构造不依赖修复）；②§1 表逐场景回归测试；③平台两路新增实测（`tests/platform/test_recommendation_m2a.py` 场景 7/8）与归属正反保持；④§9 闭合清单的裁决（33 件是否放行）。
