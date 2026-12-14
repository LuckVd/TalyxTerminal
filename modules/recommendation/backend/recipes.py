"""Independent, versioned, traceable daily watch recipes.

A daily watch recipe defines how an observation cross-section (``channel="watch"``) is computed for one trading day
``D`` strictly up to ``D``'s close, without modifying the original strategy, copying monthly signals forward,
fabricating positions, or attributing original backtest returns to the daily list.

Recipes are declarative configurations so future strategies (e.g. #4 reversal) can onboard by registering a new
versioned recipe rather than duplicating the readiness, computation, ranking, diff or storage pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .domain import DomainError, content_digest

SUPPORTED_FACTOR_KINDS = frozenset({
    "rolling_return_std",
    "return_reversal",
    "mean_turnover",
    "momentum_skip",
    "lowvol_lowturn_composite",
})
SUPPORTED_SHARES_KINDS = frozenset({"outstanding", "float"})
SUPPORTED_RANK_DIRECTIONS = frozenset({"asc", "desc"})
SUPPORTED_EXTREMES = frozenset({"none", "mad3", "pct1"})
SUPPORTED_SCALES = frozenset({"none", "zscore"})
SUPPORTED_NEUTRALIZE = frozenset({"none", "industry", "industry+size"})
SUPPORTED_ADJUSTMENTS = frozenset({"raw", "split", "split_dividend"})


@dataclass(frozen=True)
class DailyWatchRecipe:
    """Immutable, versioned specification of one independent daily watch list."""

    recipe_id: str
    recipe_version: str
    strategy_name: str
    display_name: str
    derived_from: dict[str, Any]
    market: str
    timezone: str
    calendar_id: str
    universe_kind: str              # "index" or "symbols"
    index_symbol: str | None
    factor_kind: str                # "rolling_return_std" | "return_reversal"
    formula: str                    # canonical daily formula (without monthly TResample)
    lookback_window: int            # rolling return window (250 for #8)
    warmup_bars: int                # bars required before a stock has a valid value (250 -> needs 251 bars)
    adjustment: str                 # "split_dividend" (point-in-time anchored at D)
    adjustment_anchor: str          # "session_date" (point-in-time at D, zero future leakage)
    leave_out_halted: bool
    leave_out_new_listings: bool
    leave_out_illiquid: bool
    new_listing_days: int           # 60 trading days (matches Quant factor_work.NEW_LISTING_DAYS)
    extremes: str                   # "mad3" | "pct1" | "none"
    mad_scale: float                # 1.4826 (matches Quant factor_work.MAD_SCALE)
    mad_k: float                    # 3.0
    scale: str                      # "zscore" | "none"
    zscore_ddof: int                # 1 (matches Quant factor_work._row_zscore)
    neutralize: str                 # "industry+size" | "industry" | "none"
    size_basis: str                 # "raw_close_x_outstanding_shares"
    rank_direction: str             # "asc" (lower published score = better) | "desc"
    top_n: int                      # 20 for #8
    tie_break: tuple[str, ...]      # ("symbol", "instrumentId") ascending
    signal_edge: str                # "close" (15:00+08 for XSHG)
    reused_from_original: tuple[dict[str, str], ...]
    derived_changes: tuple[dict[str, str], ...]
    original_only_omitted: tuple[dict[str, str], ...]
    expected_constituent_count: int | None = None
    factor_skip_bars: int = 0
    turnover_window: int | None = None
    turnover_min_periods: int | None = None
    turnover_log: bool = False
    shares_kind: str = "outstanding"
    split_adjust_shares: bool = False

    def __post_init__(self) -> None:
        if not self.recipe_id or not self.recipe_version:
            raise DomainError(code="invalid_recipe", message="recipeId and recipeVersion are required")
        if self.factor_kind not in SUPPORTED_FACTOR_KINDS:
            raise DomainError(code="invalid_recipe", message="unsupported factor kind",
                              details={"factorKind": self.factor_kind})
        if self.shares_kind not in SUPPORTED_SHARES_KINDS:
            raise DomainError(code="invalid_recipe", message="unsupported shares kind",
                              details={"sharesKind": self.shares_kind})
        if self.rank_direction not in SUPPORTED_RANK_DIRECTIONS:
            raise DomainError(code="invalid_recipe", message="unsupported rank direction",
                              details={"rankDirection": self.rank_direction})
        if self.extremes not in SUPPORTED_EXTREMES:
            raise DomainError(code="invalid_recipe", message="unsupported extremes clipping",
                              details={"extremes": self.extremes})
        if self.scale not in SUPPORTED_SCALES:
            raise DomainError(code="invalid_recipe", message="unsupported scaling",
                              details={"scale": self.scale})
        if self.neutralize not in SUPPORTED_NEUTRALIZE:
            raise DomainError(code="invalid_recipe", message="unsupported neutralization",
                              details={"neutralize": self.neutralize})
        if self.adjustment not in SUPPORTED_ADJUSTMENTS:
            raise DomainError(code="invalid_recipe", message="unsupported adjustment",
                              details={"adjustment": self.adjustment})
        if self.lookback_window < 2 or self.warmup_bars < 1 or self.top_n < 1:
            raise DomainError(code="invalid_recipe", message="window, warmup and top_n must be positive")
        if self.expected_constituent_count is not None and (
            isinstance(self.expected_constituent_count, bool) or self.expected_constituent_count < 1
        ):
            raise DomainError(code="invalid_recipe", message="expected_constituent_count must be positive")
        if isinstance(self.factor_skip_bars, bool) or self.factor_skip_bars < 0:
            raise DomainError(code="invalid_recipe", message="factor_skip_bars must be non-negative")
        if self.factor_kind == "momentum_skip" and not (0 < self.factor_skip_bars < self.lookback_window):
            raise DomainError(code="invalid_recipe", message="momentum_skip requires 0 < factor_skip_bars < lookback_window")
        if self.turnover_window is not None and (isinstance(self.turnover_window, bool) or self.turnover_window < 2):
            raise DomainError(code="invalid_recipe", message="turnover_window must be >= 2")
        if self.factor_kind == "lowvol_lowturn_composite" and self.turnover_window is None:
            raise DomainError(code="invalid_recipe", message="lowvol_lowturn_composite requires turnover_window")
        eff_turn_win = self.turnover_window if self.turnover_window is not None else self.lookback_window
        if self.turnover_min_periods is not None and (
            isinstance(self.turnover_min_periods, bool)
            or self.turnover_min_periods < 1
            or self.turnover_min_periods > eff_turn_win
        ):
            raise DomainError(code="invalid_recipe", message="turnover_min_periods must be between 1 and turnover window")
        if not isinstance(self.turnover_log, bool) or not isinstance(self.split_adjust_shares, bool):
            raise DomainError(code="invalid_recipe", message="turnover_log and split_adjust_shares must be boolean")

    def specification(self) -> dict[str, Any]:
        """Full canonical JSON specification hashed to produce ``recipeDigest``."""
        universe_spec: dict[str, Any] = {"kind": self.universe_kind, "indexSymbol": self.index_symbol}
        if self.expected_constituent_count is not None:
            universe_spec["expectedConstituentCount"] = self.expected_constituent_count
        factor_spec: dict[str, Any] = {
            "kind": self.factor_kind,
            "formula": self.formula,
            "lookbackWindow": self.lookback_window,
            "warmupBars": self.warmup_bars,
            "adjustment": self.adjustment,
            "adjustmentAnchor": self.adjustment_anchor,
        }
        # Only emit new optional fields when non-default so LOWVOL_DAILY_V1.digest() stays bit-exact identical.
        if self.factor_skip_bars > 0:
            factor_spec["skipBars"] = self.factor_skip_bars
        if self.turnover_window is not None:
            factor_spec["turnoverWindow"] = self.turnover_window
        if self.turnover_min_periods is not None:
            factor_spec["turnoverMinPeriods"] = self.turnover_min_periods
        if self.turnover_log:
            factor_spec["turnoverLog"] = True
        if self.shares_kind != "outstanding":
            factor_spec["sharesKind"] = self.shares_kind
        if self.split_adjust_shares:
            factor_spec["splitAdjustShares"] = True
        return {
            "recipeId": self.recipe_id,
            "recipeVersion": self.recipe_version,
            "strategyName": self.strategy_name,
            "displayName": self.display_name,
            "derivedFrom": self.derived_from,
            "market": self.market,
            "timezone": self.timezone,
            "calendarId": self.calendar_id,
            "universe": universe_spec,
            "factor": factor_spec,
            "preprocessing": {
                "leaveOut": {
                    "halted": self.leave_out_halted,
                    "newListings": self.leave_out_new_listings,
                    "illiquid": self.leave_out_illiquid,
                },
                "newListingDays": self.new_listing_days,
                "extremes": self.extremes,
                "madScale": self.mad_scale,
                "madK": self.mad_k,
                "scale": self.scale,
                "zscoreDdof": self.zscore_ddof,
                "neutralize": self.neutralize,
                "sizeBasis": self.size_basis,
            },
            "ranking": {
                "direction": self.rank_direction,
                "topN": self.top_n,
                "tieBreak": list(self.tie_break),
                "positionsFabricated": False,
                "weightsFabricated": False,
            },
            "availability": {
                "signalEdge": self.signal_edge,
                "carryForward": False,
            },
            "reusedFromOriginal": list(self.reused_from_original),
            "derivedChanges": list(self.derived_changes),
            "originalOnlyOmitted": list(self.original_only_omitted),
        }

    def digest(self) -> str:
        return content_digest(self.specification())

    def identity(self) -> dict[str, str]:
        return {
            "recipeId": self.recipe_id,
            "recipeVersion": self.recipe_version,
            "recipeDigest": self.digest(),
        }


# ── Registered recipe #1: #8 CSI 500 Low Volatility Daily Watch List (lowvol-daily-v1) ─────────────────────────────

LOWVOL_DAILY_V1 = DailyWatchRecipe(
    recipe_id="lowvol-daily-v1",
    recipe_version="1.1.0",
    strategy_name="策略8 中证500低波动 Top20（月）",
    display_name="#8 中证500低波动·独立日频观察榜 (lowvol-daily-v1)",
    derived_from={
        "strategyObjectId": "eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
        "baselineRunId": "run-33d4c144c9af46a9b674ed26229548e5",
        "factorObjectId": "ab6c9480-ef31-4ce9-b919-feb9fb007960",
        "factorRunId": "run-b8b4b31b3d2f4fb0990566f3dfa90cd4",
        "factorVersionId": "ver-5165bcf4042e",
        "originalFormula": 'TResample(Std($close/Ref($close,1)-1, 250), "1m")',
        "originalCadence": "monthly",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000905.SH",
    factor_kind="rolling_return_std",
    formula="Std($close/Ref($close,1)-1, 250)",
    lookback_window=250,
    warmup_bars=250,
    adjustment="split_dividend",
    adjustment_anchor="session_date",
    leave_out_halted=True,
    leave_out_new_listings=True,
    leave_out_illiquid=False,
    new_listing_days=60,
    extremes="mad3",
    mad_scale=1.4826,
    mad_k=3.0,
    scale="zscore",
    zscore_ddof=1,
    neutralize="industry+size",
    size_basis="raw_close_x_outstanding_shares",
    rank_direction="asc",
    top_n=20,
    tie_break=("symbol", "instrumentId"),
    signal_edge="close",
    reused_from_original=(
        {"item": "innerFormula", "detail": "直接复用原核心波动率表达式 Std($close/Ref($close,1)-1, 250)（pandas rolling ddof=1，交易所日历网格对齐，Ref(1) 不跨停牌压缩日期）"},  # i18n: ignore
        {"item": "lookbackAndWarmup", "detail": "直接复用 250 个交易日收益率窗口与 250 根热身掩码（共需 251 个交易日复权收盘价）"},  # i18n: ignore
        {"item": "universe", "detail": "直接复用中证500（000905.SH）在观测日 D 的时点成分股（knownAt <= cutoff_D，start <= D <= end，独立预期规模 500 只）"},  # i18n: ignore
        {"item": "adjustmentBasis", "detail": "直接复用 split_dividend 总回报复权口径用于收益率计算，rawClose × outstanding shares 用于市值规模"},  # i18n: ignore
        {"item": "leaveOut", "detail": "直接复用 halted=true、newListings=true（上市满 60 个交易日）、illiquid=false"},  # i18n: ignore
        {"item": "preprocessing", "detail": "直接复用 mad3（1.4826×MAD×3 截尾）→ zscore（ddof=1）→ industry+size（CSRC 行业哑变量 + ln(rawClose×shares) Frisch-Waugh 残差）"},  # i18n: ignore
        {"item": "rankingDirection", "detail": "直接复用原策略低波优先方向：按预处理后发布分值升序排名（分数越低排名越靠前），取前 20"},  # i18n: ignore
        {"item": "tieBreak", "detail": "与原策略按原生 ID 升序同分排序等价（A 股 6 位代码+市场后缀升序，末级以稳定 instrumentId 兜底；特别覆盖单一成分行业残差为 0.0 的自然同分）"},  # i18n: ignore
        {"item": "signalEdge", "detail": "直接复用 Quant 因子收盘可用边沿：交易日 D 收盘（15:00:00+08:00）"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "removeMonthlyResample", "detail": "日频派生核心改动：移除外层 TResample(..., \"1m\") 月度采样与跨月前值填充，改为截至交易日 D 收盘的实时日频滚动波动率截面"},  # i18n: ignore
        {"item": "pointInTimeAdjustmentAnchor", "detail": "为满足 G07 严格防前视（扰动未来公司行动不影响历史日榜），复权锚定在观测日 D（仅使用 exDate <= D 且 knownAt <= cutoff_D 的公开 factors），不读取 D 之后的公司行动"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "观察榜仅输出完整排名、前 20 观察名单、因子分值及日间变化，不生成 4.75% 目标权重、5% 现金或任何模拟仓位/订单，不归属原月频回测收益"},  # i18n: ignore
        {"item": "strictReadinessGate", "detail": "前置 G08 数据质量门禁：要求独立预期成分规模校验（中证500 预期 500 只，不以 Market 过滤后返回 total 充当预期规模），未知数据缺口（如 499/500 缺行且无受信任停牌证据）一律阻断，不沿用因子引擎将任意缺价静默标为 halted? 的宽松行为"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "monthlyRebalanceGate", "detail": "原策略每月至多一次调仓门禁（rebalanced_month）仅属于 decision 通道，不用于 watch"},  # i18n: ignore
        {"item": "positionSizingAndExecution", "detail": "原策略等权 4.75% / 现金 5% / nextOpen / 整手 / 涨跌停 / 挂单状态仅属于 decision 与 simulation 通道"},  # i18n: ignore
        {"item": "factorBacktestEvalSettings", "detail": "原因子评价参数 holding=20、delay=1、grouping=equal×5、demeaned=true、costBps=5、borrowPct=0.3 仅用于 IC/分组回测统计，不影响发布的预处理因子分值"},  # i18n: ignore
    ),
    expected_constituent_count=500,
)


# ── Registered recipe #2: CSI 500 Low Volatility + Low Turnover Composite (csi500-lowvol-lowturn-v1) ───────────────

CSI500_LOWVOL_LOWTURN_V1 = DailyWatchRecipe(
    recipe_id="csi500-lowvol-lowturn-v1",
    recipe_version="1.0.0",
    strategy_name="中证500 低波低换手复合 Top20",
    display_name="中证500低波低换手复合·独立日频观察榜 (csi500-lowvol-lowturn-v1)",
    derived_from={
        "strategyObjectId": "recipe:csi500-lowvol-lowturn-v1",
        "baselineRunId": "study-20261214-csi500-lowvol-lowturn-v1",
        "studyPeriod": "2019-01-02~2026-12-10",
        "originalFormula": "0.5*(-Z(MAD3(Std($close/Ref($close,1)-1, 250)))) + 0.5*(-Z(MAD3(Log(Mean($volume/$shares_out, 20)))))",
        "originalCadence": "daily",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000905.SH",
    factor_kind="lowvol_lowturn_composite",
    formula="0.5*(-Z(Std($close/Ref($close,1)-1, 250))) + 0.5*(-Z(Log(Mean($volume/$shares_out, 20))))",
    lookback_window=250,
    warmup_bars=250,
    adjustment="split_dividend",
    adjustment_anchor="session_date",
    leave_out_halted=True,
    leave_out_new_listings=True,
    leave_out_illiquid=False,
    new_listing_days=60,
    extremes="mad3",
    mad_scale=1.4826,
    mad_k=3.0,
    scale="zscore",
    zscore_ddof=1,
    neutralize="industry+size",
    size_basis="raw_close_x_outstanding_shares",
    rank_direction="desc",
    top_n=20,
    tie_break=("symbol", "instrumentId"),
    signal_edge="close",
    reused_from_original=(
        {"item": "universeAndGate", "detail": "复用中证500（000905.SH）500只独立预期成分规模与 G08 数据质量门禁"},  # i18n: ignore
        {"item": "preprocessing", "detail": "双因子各自先经 MAD3（1.4826×MAD×3）截尾与 Z-Score（ddof=1）标准化，等权合成后再做 MAD3 → Z-Score → CSRC 行业+市值中性化"},  # i18n: ignore
        {"item": "pointInTimeAdjustment", "detail": "总回报复权锚定观测日 D，换手率总股本按 report_date < exDate <= D 做无前视拆股对齐"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "dualFactorComposite", "detail": "等权融合 250 日低波与 20 日对数低换手（最少 10 个有效交易日），降序取 Top 20，规避单一低换手的极冷门滞涨尾部"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "独立日频观察榜，仅输出排名、入选名单与日间变化，不生成目标权重或交易指令"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "positionSizingAndExecution", "detail": "独立研究配方无关联 Quant 历史持仓或模拟成交账本，不归属模拟回测收益"},  # i18n: ignore
    ),
    expected_constituent_count=500,
    turnover_window=20,
    turnover_min_periods=10,
    turnover_log=True,
    shares_kind="outstanding",
    split_adjust_shares=True,
)


# ── Registered recipe #3: CSI 300 Low Volatility Blue-Chip (csi300-lowvol-v1) ──────────────────────────────────────

CSI300_LOWVOL_V1 = DailyWatchRecipe(
    recipe_id="csi300-lowvol-v1",
    recipe_version="1.0.0",
    strategy_name="沪深300 低波动蓝筹 Top15",
    display_name="沪深300低波动蓝筹·独立日频观察榜 (csi300-lowvol-v1)",
    derived_from={
        "strategyObjectId": "recipe:csi300-lowvol-v1",
        "baselineRunId": "study-20261214-csi300-lowvol-v1",
        "studyPeriod": "2019-01-02~2026-12-10",
        "originalFormula": "Std($close/Ref($close,1)-1, 250)",
        "originalCadence": "daily",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000300.SH",
    factor_kind="rolling_return_std",
    formula="Std($close/Ref($close,1)-1, 250)",
    lookback_window=250,
    warmup_bars=250,
    adjustment="split_dividend",
    adjustment_anchor="session_date",
    leave_out_halted=True,
    leave_out_new_listings=True,
    leave_out_illiquid=False,
    new_listing_days=60,
    extremes="mad3",
    mad_scale=1.4826,
    mad_k=3.0,
    scale="zscore",
    zscore_ddof=1,
    neutralize="industry+size",
    size_basis="raw_close_x_outstanding_shares",
    rank_direction="asc",
    top_n=15,
    tie_break=("symbol", "instrumentId"),
    signal_edge="close",
    reused_from_original=(
        {"item": "factorOperator", "detail": "直接复用 250 日收益率波动率算子 Std($close/Ref($close,1)-1, 250) 与 MAD3 → Z-Score → 行业+市值中性化管线"},  # i18n: ignore
        {"item": "pointInTimeAdjustment", "detail": "复权锚定观测日 D（split_dividend），严格满足 G07 无前视与 G08 数据门禁"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "csi300BlueChipUniverse", "detail": "股票池切换为沪深300（000300.SH，独立预期规模 300 只），低波升序取 Top 15，与中证500 形成大盘蓝筹防御互补"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "独立日频观察榜，仅输出排名、入选名单与日间变化，不生成目标权重或交易指令"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "positionSizingAndExecution", "detail": "独立研究配方无关联 Quant 历史持仓或模拟成交账本，不归属模拟回测收益"},  # i18n: ignore
    ),
    expected_constituent_count=300,
)


# ── Registered recipe #4: CSI 300 Low Float Turnover Blue-Chip (csi300-low-turnover-v1) ───────────────────────────

CSI300_LOW_TURNOVER_V1 = DailyWatchRecipe(
    recipe_id="csi300-low-turnover-v1",
    recipe_version="1.0.0",
    strategy_name="沪深300 低换手蓝筹 Top15",
    display_name="沪深300低换手蓝筹·独立日频观察榜 (csi300-low-turnover-v1)",
    derived_from={
        "strategyObjectId": "recipe:csi300-low-turnover-v1",
        "baselineRunId": "study-20261214-csi300-low-turnover-v1",
        "studyPeriod": "2019-01-02~2026-12-10",
        "originalFormula": "Log(Mean($volume/$shares_float, 20))",
        "originalCadence": "daily",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000300.SH",
    factor_kind="mean_turnover",
    formula="Log(Mean($volume/$shares_float, 20))",
    lookback_window=20,
    warmup_bars=20,
    adjustment="split_dividend",
    adjustment_anchor="session_date",
    leave_out_halted=True,
    leave_out_new_listings=True,
    leave_out_illiquid=False,
    new_listing_days=60,
    extremes="mad3",
    mad_scale=1.4826,
    mad_k=3.0,
    scale="zscore",
    zscore_ddof=1,
    neutralize="industry+size",
    size_basis="raw_close_x_outstanding_shares",
    rank_direction="asc",
    top_n=15,
    tie_break=("symbol", "instrumentId"),
    signal_edge="close",
    reused_from_original=(
        {"item": "preprocessing", "detail": "复用停牌/次新60日过滤、MAD3 截尾、Z-Score 与 CSRC 行业+市值（总股本口径）中性化管线"},  # i18n: ignore
        {"item": "strictReadinessGate", "detail": "沪深300 预期成分 300 只，G08 门禁同时校验流通股本（float）与总股本（outstanding）时点完整"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "floatLogTurnover", "detail": "采用 A 股流通股本换手率 20 日均值取对数 Log(Mean(volume/float_shares, 20))（最少 10 个有效交易日，拆股无前视对齐），避免大盘限售股扭曲与右偏尾部畸变，低换手升序取 Top 15"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "独立日频观察榜，仅输出排名、入选名单与日间变化，不生成目标权重或交易指令"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "positionSizingAndExecution", "detail": "独立研究配方无关联 Quant 历史持仓或模拟成交账本，不归属模拟回测收益"},  # i18n: ignore
    ),
    expected_constituent_count=300,
    turnover_window=20,
    turnover_min_periods=10,
    turnover_log=True,
    shares_kind="float",
    split_adjust_shares=True,
)


# ── Registered recipe #5: CSI 300 12–1 Momentum Blue-Chip (csi300-momentum-12-1-v1) ───────────────────────────────

CSI300_MOMENTUM_12_1_V1 = DailyWatchRecipe(
    recipe_id="csi300-momentum-12-1-v1",
    recipe_version="1.0.0",
    strategy_name="沪深300 12–1 蓝筹动量 Top15",
    display_name="沪深300 12–1蓝筹动量·独立日频观察榜 (csi300-momentum-12-1-v1)",
    derived_from={
        "strategyObjectId": "recipe:csi300-momentum-12-1-v1",
        "baselineRunId": "study-20261214-csi300-momentum-12-1-v1",
        "studyPeriod": "2019-01-02~2026-12-10",
        "originalFormula": "Ref($close,20)/Ref($close,250)-1",
        "originalCadence": "daily",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000300.SH",
    factor_kind="momentum_skip",
    formula="Ref($close,20)/Ref($close,250)-1",
    lookback_window=250,
    warmup_bars=250,
    adjustment="split_dividend",
    adjustment_anchor="session_date",
    leave_out_halted=True,
    leave_out_new_listings=True,
    leave_out_illiquid=False,
    new_listing_days=60,
    extremes="mad3",
    mad_scale=1.4826,
    mad_k=3.0,
    scale="zscore",
    zscore_ddof=1,
    neutralize="industry+size",
    size_basis="raw_close_x_outstanding_shares",
    rank_direction="desc",
    top_n=15,
    tie_break=("symbol", "instrumentId"),
    signal_edge="close",
    reused_from_original=(
        {"item": "preprocessing", "detail": "复用交易所日历对齐总回报复权价、停牌/次新60日过滤、MAD3 → Z-Score → CSRC 行业+市值中性化"},  # i18n: ignore
        {"item": "strictReadinessGate", "detail": "沪深300 预期成分 300 只，满足 251 交易日热身窗口与 G07/G08 防前视与完整性门禁"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "momentum12Minus1", "detail": "250 日收益跳过近 20 日短期反转（Ref($close,20)/Ref($close,250)-1），高动量降序取 Top 15，与低波/低换手策略形成趋势互补"},  # i18n: ignore
        {"item": "styleRiskDisclosure", "detail": "风险提示：高弹性趋势风格、历史回撤较大，建议与低波/低换手分散观察"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "独立日频观察榜，仅输出排名、入选名单与日间变化，不生成目标权重或交易指令"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "positionSizingAndExecution", "detail": "独立研究配方无关联 Quant 历史持仓或模拟成交账本，不归属模拟回测收益"},  # i18n: ignore
    ),
    expected_constituent_count=300,
    factor_skip_bars=20,
)


RECIPES: dict[str, DailyWatchRecipe] = {
    LOWVOL_DAILY_V1.recipe_id: LOWVOL_DAILY_V1,
    CSI500_LOWVOL_LOWTURN_V1.recipe_id: CSI500_LOWVOL_LOWTURN_V1,
    CSI300_LOWVOL_V1.recipe_id: CSI300_LOWVOL_V1,
    CSI300_LOW_TURNOVER_V1.recipe_id: CSI300_LOW_TURNOVER_V1,
    CSI300_MOMENTUM_12_1_V1.recipe_id: CSI300_MOMENTUM_12_1_V1,
}


def get_recipe(recipe_id: str) -> DailyWatchRecipe:
    recipe = RECIPES.get(recipe_id)
    if recipe is None:
        raise DomainError(code="unknown_recipe", message="unknown daily watch recipe",
                          details={"recipeId": recipe_id, "available": sorted(RECIPES)})
    return recipe


def list_recipes() -> list[dict[str, Any]]:
    return [recipe.specification() for recipe in RECIPES.values()]
