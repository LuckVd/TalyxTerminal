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
    "quant_signal",
    "high_proximity",     # Close(t) / Max(Close, lookback) - 1  (52-week-high proximity, 2026-12-20 style study)
    "return_skew",        # Skew(daily return, lookback)         (low-skew / anti-lottery, 2026-12-20 style study)
    "min_variance_weights",  # Daily rolling Ledoit-Wolf minimum-variance target weights (QAC-1352-R5 v1.2.0)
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
    # Quant signal reuse: only emitted in the canonical specification for source_kind == "quant_signal".
    source_kind: str = "builtin"
    quant_object_id: str | None = None
    quant_object_name: str | None = None
    quant_mode: str | None = None
    quant_version: int | None = None
    quant_project_digest: str | None = None
    quant_settings_digest: str | None = None
    quant_lookback_days: int = 420
    quant_symbols: tuple[str, ...] = ()
    frozen_spec: dict[str, Any] | None = None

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
        if self.source_kind not in {"builtin", "template", "quant_signal"}:
            raise DomainError(code="invalid_recipe", message="unsupported recipe source kind",
                              details={"sourceKind": self.source_kind})
        if self.source_kind == "quant_signal":
            if self.factor_kind != "quant_signal":
                raise DomainError(code="invalid_recipe", message="quant_signal recipes use factorKind=quant_signal")
            if not self.quant_object_id or self.quant_mode not in {"formula", "code", "multi_factor", "tabular_ml"}:
                raise DomainError(code="invalid_recipe", message="quant_signal recipe requires objectId and mode")
            if not isinstance(self.frozen_spec, dict) or not self.frozen_spec:
                raise DomainError(code="invalid_recipe", message="quant_signal recipe requires a frozenSpec snapshot")
            if self.quant_version is None or self.quant_version < 1:
                raise DomainError(code="invalid_recipe", message="quant_signal recipe requires a positive version")
            if not self.quant_project_digest:
                raise DomainError(code="invalid_recipe", message="quant_signal recipe requires a projectDigest")
            if self.rank_direction not in {"asc", "desc"}:
                raise DomainError(code="invalid_recipe", message="unsupported rank direction",
                                  details={"rankDirection": self.rank_direction})
            if isinstance(self.quant_lookback_days, bool) or self.quant_lookback_days < 2:
                raise DomainError(code="invalid_recipe", message="quant_lookback_days must be at least 2")

    def specification(self) -> dict[str, Any]:
        """Full canonical JSON specification hashed to produce ``recipeDigest``."""
        universe_spec: dict[str, Any] = {"kind": self.universe_kind, "indexSymbol": self.index_symbol}
        if self.source_kind == "quant_signal" and self.quant_symbols:
            universe_spec["symbols"] = list(self.quant_symbols)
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
        spec: dict[str, Any] = {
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
        if self.source_kind == "quant_signal":
            spec["sourceKind"] = "quant_signal"
            spec["quant"] = self.quant_public()
        return spec

    def quant_public(self) -> dict[str, Any]:
        return {
            "objectId": self.quant_object_id,
            "objectName": self.quant_object_name,
            "mode": self.quant_mode,
            "version": self.quant_version,
            "projectDigest": self.quant_project_digest,
            "settingsDigest": self.quant_settings_digest,
            "lookbackDays": self.quant_lookback_days,
            "symbols": list(self.quant_symbols),
            "frozenSpec": self.frozen_spec,
        }

    def api_source_kind(self, *, custom: bool = False) -> str:
        if self.source_kind == "quant_signal":
            return "quant_signal"
        return "template" if custom else "builtin"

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


def get_recipe(recipe_id: str) -> DailyWatchRecipe:
    recipe = RECIPES.get(recipe_id)
    if recipe is None:
        raise DomainError(code="unknown_recipe", message="unknown daily watch recipe",
                          details={"recipeId": recipe_id, "available": sorted(RECIPES)})
    return recipe


def list_recipes() -> list[dict[str, Any]]:
    return [recipe.specification() for recipe in RECIPES.values()]


# ── Workspace custom strategies (visual builder) ─────────────────────────────────────────────────────────────────────
# Custom strategies are persisted per workspace by DeskStore as canonical specifications built from one of the five
# implemented templates. Only parameter combinations the pure engine already supports are allowed; this phase does not
# accept arbitrary code or new factor operators.

# ── Registered recipe #6: CSI 500 52-week-high proximity (csi500-high-250-v1) ─────────────────────────────────

CSI500_HIGH_250_V1 = DailyWatchRecipe(
    recipe_id="csi500-high-250-v1",
    recipe_version="1.0.0",
    strategy_name="中证500 52周新高 Top20（趋势突破）",
    display_name="中证500 52周新高·独立日频观察榜 (csi500-high-250-v1)",
    derived_from={
        "strategyObjectId": "recipe:csi500-high-250-v1",
        "baselineRunId": "study-20261220-ten-styles:csi500-high-250-v1",
        "studyScript": "scripts/style_study.py",
        "studyReport": "output/ten-styles-study-20261220/report.md",
        "studyPeriod": "2019-01-02~2026-12-18",
        "studyResult": "net CAGR +13.66% / Sharpe 0.66 / MaxDD -33.51% / excess vs EW-pool +4.48% / IC t=2.57",
        "originalFormula": "$close/Max($close, 250)-1",
        "originalCadence": "daily",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000905.SH",
    factor_kind="high_proximity",
    formula="$close/Max($close, 250)-1",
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
        {"item": "factorOperator", "detail": "收盘价相对近 250 个交易日最高收盘价的距离：Close(t)/Max(Close, 250)-1，越接近 0 表示越接近 52 周新高（George & Hwang 2004 的 52 周新高效应）"},  # i18n: ignore
        {"item": "preprocessing", "detail": "复用交易所日历对齐总回报复权价、停牌/次新 60 日过滤、MAD3 → Z-Score → CSRC 行业+市值中性化管线"},  # i18n: ignore
        {"item": "pointInTimeAdjustment", "detail": "复权锚定观测日 D（split_dividend），严格满足 G07 无前视与 G08 数据门禁"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "trendBreakoutStyle", "detail": "趋势突破风格：高距离分值降序取 Top 20，与低波/低换手等防御风格互补（与 #8 日收益相关 0.77，月度选股重合 13%）"},  # i18n: ignore
        {"item": "styleRiskDisclosure", "detail": "风险提示：趋势风格历史最大回撤 -33.5%（2019-2026，中证500 池），换到沪深300 池不成立（回撤 -58.9%），仅在预登记的中证500 池通过门槛；仅作观察榜，不生成目标权重"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "独立日频观察榜，仅输出排名、入选名单与日间变化，不生成目标权重或交易指令"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "positionSizingAndExecution", "detail": "独立研究配方无关联 Quant 历史持仓或模拟成交账本，不归属模拟回测收益"},  # i18n: ignore
    ),
    expected_constituent_count=500,
)


# ── Registered recipe #7: CSI 500 low return skewness (csi500-low-skew-v1) ──────────────────────────────────────

CSI500_LOW_SKEW_V1 = DailyWatchRecipe(
    recipe_id="csi500-low-skew-v1",
    recipe_version="1.0.0",
    strategy_name="中证500 低偏度 Top20（反彩票）",
    display_name="中证500 低偏度·独立日频观察榜 (csi500-low-skew-v1)",
    derived_from={
        "strategyObjectId": "recipe:csi500-low-skew-v1",
        "baselineRunId": "study-20261220-ten-styles:csi500-low-skew-v1",
        "studyScript": "scripts/style_study.py",
        "studyReport": "output/ten-styles-study-20261220/report.md",
        "studyPeriod": "2019-01-02~2026-12-18",
        "studyResult": "net CAGR +11.30% / Sharpe 0.63 / MaxDD -29.95% / excess vs EW-pool +2.12% / IC t=3.31",
        "originalFormula": "Skew($close/Ref($close,1)-1, 120)",
        "originalCadence": "daily",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000905.SH",
    factor_kind="return_skew",
    formula="Skew($close/Ref($close,1)-1, 120)",
    lookback_window=120,
    warmup_bars=120,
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
        {"item": "factorOperator", "detail": "近 120 个交易日日收益率偏度 Skew(ret, 120)，升序选取：偏度越低越少「彩票型」暴涨暴跌，对应 A 股彩票偏好被高估、低偏度股票后续收益更高的现象"},  # i18n: ignore
        {"item": "preprocessing", "detail": "复用交易所日历对齐总回报复权价、停牌/次新 60 日过滤、MAD3 → Z-Score → CSRC 行业+市值中性化管线"},  # i18n: ignore
        {"item": "pointInTimeAdjustment", "detail": "复权锚定观测日 D（split_dividend），严格满足 G07 无前视与 G08 数据门禁"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "antiLotteryStyle", "detail": "反彩票风格：低偏度升序取 Top 20；在沪深300 池同样通过门槛（净年化 +8.32% / Sharpe 0.53 / 回撤 -30.33%），是十风格里唯一换池后仍过门槛的风格"},  # i18n: ignore
        {"item": "styleRiskDisclosure", "detail": "风险提示：与 #8 低波榜日收益相关 0.87，防御属性相近；历史最大回撤 -29.95%，不因年化较高就当作低风险产品"},  # i18n: ignore
        {"item": "watchOnlyNoPositions", "detail": "独立日频观察榜，仅输出排名、入选名单与日间变化，不生成目标权重或交易指令"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "positionSizingAndExecution", "detail": "独立研究配方无关联 Quant 历史持仓或模拟成交账本，不归属模拟回测收益"},  # i18n: ignore
    ),
    expected_constituent_count=500,
)


# ── Registered recipe #8: CSI 800 Daily Rolling Minimum Variance (csi800-minv-daily-v1) ──────────────────────────
# Built-in recipe #4 in the active observable registry (after #8 lowvol, S3 low-turnover, S7 high-250).

CSI800_MINV_DAILY_V1 = DailyWatchRecipe(
    recipe_id="csi800-minv-daily-v1",
    recipe_version="1.0.0",
    strategy_name="中证800最小方差（日频滚动）",
    display_name="中证800最小方差（日频滚动 · Top 20 / 95%组合）",
    derived_from={
        "strategyObjectId": "str_ecd121c451a440",
        "signalObjectId": "sig_dfb78fb20c0b41",
        "signalVersionId": "sv_c7e5a56493d64026",
        "baselineRunId": "run-a3754176a2c348b4",
        "researchPreregistration": "docs/quant-strategy-round5-preregistration.md",
        "researchReport": "docs/quant-strategy-round5-report.md",
        "rolloutDoc": "docs/quant-strategy-round5-rollout.md",
        "researchOutput": "output/quant-strategy-round5-rev2",
        "originalStrategyName": "中证800最小方差（月度） QAC-1352-R5 v1.2.0",
        "originalFormula": "MinVariance(LedoitWolf, Ret(adj_close, 1), 252; sum(w)=0.95, 0<=w<=0.05)",
        "originalCadence": "monthly",
        "derivedCadence": "daily",
    },
    market="CN",
    timezone="Asia/Shanghai",
    calendar_id="XSHG",
    universe_kind="index",
    index_symbol="000906.SH",
    factor_kind="min_variance_weights",
    formula="MinVariance(LedoitWolf, Ret($close, 1), 252; budget=0.95, cap=0.05)",
    lookback_window=252,
    warmup_bars=127,
    adjustment="split_dividend",
    adjustment_anchor="session_date",
    leave_out_halted=True,
    leave_out_new_listings=True,
    leave_out_illiquid=False,
    new_listing_days=60,
    extremes="none",
    mad_scale=1.4826,
    mad_k=3.0,
    scale="none",
    zscore_ddof=1,
    neutralize="none",
    size_basis="raw_close_x_outstanding_shares",
    rank_direction="desc",
    top_n=20,
    tie_break=("symbol", "instrumentId"),
    signal_edge="close",
    reused_from_original=(
        {"item": "universe", "detail": "复用中证800（000906.SH）时点成分股：由本地 Market 000300.SH ∪ 000905.SH 时点成分按 instrumentId 去重合并（独立预期规模 800 只，任一子指数缺失/截断/分页异常均阻断）"},  # i18n: ignore
        {"item": "eligibility", "detail": "复用 QAC-1352-R5 v1.2.0 成分资格规则：上市满 60 个交易日、当日非停牌（Baostock confirmed_suspended）、剔除观测日已知 ST（isST=True 且 knownAt <= cutoff），近 252 交易日窗口内至少 127 根有效收盘价（>=126 个有限日收益率）"},  # i18n: ignore
        {"item": "pointInTimeAdjustment", "detail": "严格复用观测日 D 锚定的 split_dividend 总回报复权（仅 exDate <= D 且 knownAt <= cutoff），满足 G07 防前视与截断因果"},  # i18n: ignore
        {"item": "optimizer", "detail": "复用最小方差优化数学与数值口径：LedoitWolf 收缩协方差 + cvxpy/OSQP(eps_abs=1e-9, eps_rel=1e-9, max_iter=200000)，目标 sum(w)=0.95、0<=w<=0.05，裁剪并归一化至 95% 总仓"},  # i18n: ignore
        {"item": "missingDataHandling", "detail": "复用逐步剔除有限样本最少列直至共同有效交易日 >=126；合格股数 <20 或共同行数 <126 或求解/校验失败一律阻断，不回退等权、不发布空成功"},  # i18n: ignore
    ),
    derived_changes=(
        {"item": "dailyRollingCadence", "detail": "由原月度策略改为每日盘后滚动：每个交易日 D 以截至 D 收盘的时点数据重新估计并发布完整非零权重防守组合（合计权重 95.00%，其余 5% 现金），权重最高 Top 20 作为每日精选观察榜；观察榜仅研究展示，不生成交易指令"},  # i18n: ignore
        {"item": "weightRanking", "detail": "不再对权重排序取等权分位；仅将非零权重股（w > 1e-12）写入 ranking，按权重降序（(-w, symbol ASC, instrumentId ASC)）确定性排序，score/weight/rawValue 均为优化目标权重；优化权重为 0 的合格成分股进入 exclusions（zero_minv_weight）"},  # i18n: ignore
        {"item": "returnAttributionDisclosure", "detail": "口径披露：原月度回测（2021-01-04~2026-12-21，净 CAGR +7.44%、最大回撤 -12.66%、Sharpe 0.733）为月末调仓、完整 95% 权重组合的收益结果；本日频滚动 Top 20 观察榜不等于该月度组合，不直接归属、复制或暗示该回测收益"},  # i18n: ignore
    ),
    original_only_omitted=(
        {"item": "monthEndCadenceAndMonthlyReturns", "detail": "原策略仅在月末收盘决策、次交易日开盘调仓，原回测 +7.44% / -12.66% / Sharpe 0.733 属于月末调仓完整 95% 权重组合，不适用于本日频滚动 Top 20 观察榜"},  # i18n: ignore
        {"item": "executionAndBrokerFill", "detail": "原 Quant 策略的 nextOpen 成交、整手/涨跌停拒单、佣金滑点与现金账本仅属于模拟执行通道，本观察榜不生成委托、持仓或收益曲线"},  # i18n: ignore
        {"item": "quantObjectBinding", "detail": "本配方不执行 Quant 对象代码或历史快照；原注册对象 sig_dfb78fb20c0b41 / str_ecd121c451a440 保留供原月度策略与冻结研究使用"},  # i18n: ignore
    ),
    expected_constituent_count=800,
)


RECIPES: dict[str, DailyWatchRecipe] = {
    LOWVOL_DAILY_V1.recipe_id: LOWVOL_DAILY_V1,
    # 2026-12-20 十风格回测（scripts/style_study.py，docs/ten-styles-report.md）通过事先固定晋级门槛的 4 条里，
    # 同日按负责人要求做了去重：只保留风格互不重复的 3 条底座——#8 中证500 低波防御、S3 沪深300 低换手蓝筹、
    # S7 中证500 52 周新高趋势。S1 csi300-lowvol-v1（与 #8 同公式、同池被 S3 全面压制）和 S9 csi500-low-skew-v1
    # （与 #8 日收益相关 0.87 的重复防御）移出注册表，常量与算子保留但不进入模板目录，也不再能作为自建模板。
    # 路线 A（scripts/style_study_offensive.py，docs/route-a-report.md）六个非防御候选均未过门槛，未接入。
    CSI300_LOW_TURNOVER_V1.recipe_id: CSI300_LOW_TURNOVER_V1,
    CSI500_HIGH_250_V1.recipe_id: CSI500_HIGH_250_V1,
    # 2026-12-26 QAC-1470：原生接入 QAC-1352-R5 v1.2.0 验收通过的中证800最小方差（日频滚动）作为第 4 条内置策略。
    CSI800_MINV_DAILY_V1.recipe_id: CSI800_MINV_DAILY_V1,
}


ALLOWED_POOLS: dict[str, dict[str, Any]] = {
    "000905.SH": {"name": "中证500", "expectedConstituentCount": 500},
    "000300.SH": {"name": "沪深300", "expectedConstituentCount": 300},
    "000906.SH": {"name": "中证800", "expectedConstituentCount": 800},
}
# Composite index universes are read as the deduplicated union of their component member documents.
COMPOSITE_INDEX_COMPONENTS: dict[str, tuple[str, ...]] = {
    "000906.SH": ("000300.SH", "000905.SH"),
}


def pool_index_symbols(index_symbol: str | None) -> tuple[str, ...]:
    """Member-document index symbols to read for a recipe pool (component indices for a composite pool)."""
    if not index_symbol:
        return ()
    return COMPOSITE_INDEX_COMPONENTS.get(index_symbol, (index_symbol,))
MIN_LOOKBACK_WINDOW = 5
MAX_LOOKBACK_WINDOW = 500
MAX_TOP_N = 100
MIN_TURNOVER_WINDOW = 2


def _bump_custom_version(version: str) -> str:
    parts = str(version or "1.0.0").split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        _patch = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return "1.1.0"
    return f"{major}.{minor + 1}.0"


def template_catalog() -> list[dict[str, Any]]:
    """Available templates for creating/copying a strategy: the five built-in recipes plus editable knobs."""
    catalog: list[dict[str, Any]] = []
    for recipe in RECIPES.values():
        min_lookback = max(MIN_LOOKBACK_WINDOW, recipe.warmup_bars) \
            if recipe.factor_kind == "min_variance_weights" else MIN_LOOKBACK_WINDOW
        catalog.append({
            "templateId": recipe.recipe_id,
            "name": recipe.strategy_name,
            **recipe.specification(),
            "editable": {
                "pools": list(ALLOWED_POOLS),
                "lookbackWindow": {"min": min_lookback, "max": MAX_LOOKBACK_WINDOW},
                "topN": {"min": 1, "max": MAX_TOP_N},
                "turnoverWindow": ({"min": MIN_TURNOVER_WINDOW, "max": MAX_LOOKBACK_WINDOW}
                                   if recipe.factor_kind in {"mean_turnover", "lowvol_lowturn_composite"} else None),
            },
        })
    return catalog


def _validate_custom_overrides(template: DailyWatchRecipe, overrides: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(overrides, dict):
        raise DomainError(code="invalid_input", message="overrides must be an object")
    allowed_keys = {"indexSymbol", "lookbackWindow", "topN", "turnoverWindow", "skipBars"}
    unknown = set(overrides) - allowed_keys
    if unknown:
        raise DomainError(code="invalid_input", message="unsupported strategy parameter",
                          details={"fields": sorted(unknown), "allowed": sorted(allowed_keys)})

    index_symbol = overrides.get("indexSymbol", template.index_symbol)
    if index_symbol not in ALLOWED_POOLS:
        raise DomainError(code="invalid_input", message="unsupported stock pool",
                          details={"indexSymbol": index_symbol, "allowed": list(ALLOWED_POOLS)})
    expected_count = int(ALLOWED_POOLS[index_symbol]["expectedConstituentCount"])

    raw_lookback = overrides.get("lookbackWindow", template.lookback_window)
    min_lookback = max(MIN_LOOKBACK_WINDOW, template.warmup_bars) \
        if template.factor_kind == "min_variance_weights" else MIN_LOOKBACK_WINDOW
    if isinstance(raw_lookback, bool) or not isinstance(raw_lookback, int) \
            or not (min_lookback <= raw_lookback <= MAX_LOOKBACK_WINDOW):
        raise DomainError(code="invalid_input",
                          message=f"lookbackWindow must be an integer between {min_lookback} and {MAX_LOOKBACK_WINDOW}",  # i18n: ignore
                          details={"lookbackWindow": raw_lookback, "min": min_lookback, "max": MAX_LOOKBACK_WINDOW})
    lookback = raw_lookback

    raw_top_n = overrides.get("topN", template.top_n)
    if isinstance(raw_top_n, bool) or not isinstance(raw_top_n, int) or not (1 <= raw_top_n <= MAX_TOP_N):
        raise DomainError(code="invalid_input", message="topN must be an integer between 1 and 100",
                          details={"topN": raw_top_n})
    if raw_top_n > expected_count:
        raise DomainError(code="invalid_input", message="topN cannot exceed the stock pool size",
                          details={"topN": raw_top_n, "poolSize": expected_count})
    top_n = raw_top_n

    factor_kind = template.factor_kind
    skip_bars = template.factor_skip_bars
    if factor_kind == "momentum_skip":
        skip_bars = overrides.get("skipBars", template.factor_skip_bars)
        if isinstance(skip_bars, bool) or not isinstance(skip_bars, int) or not (1 <= skip_bars < lookback):
            raise DomainError(code="invalid_input", message="skipBars must be between 1 and lookbackWindow - 1",
                              details={"skipBars": skip_bars, "lookbackWindow": lookback})
    elif "skipBars" in overrides:
        raise DomainError(code="invalid_input", message="this template does not use skipBars")

    turnover_window = template.turnover_window
    if factor_kind in {"mean_turnover", "lowvol_lowturn_composite"}:
        turnover_window = overrides.get("turnoverWindow", template.turnover_window or 20)
        if isinstance(turnover_window, bool) or not isinstance(turnover_window, int) \
                or not (MIN_TURNOVER_WINDOW <= turnover_window <= MAX_LOOKBACK_WINDOW):
            raise DomainError(code="invalid_input", message="turnoverWindow must be an integer between 2 and 500",
                              details={"turnoverWindow": turnover_window})
    elif "turnoverWindow" in overrides:
        raise DomainError(code="invalid_input", message="this template does not use turnoverWindow")

    return {
        "indexSymbol": index_symbol,
        "expectedConstituentCount": expected_count,
        "lookbackWindow": lookback,
        "topN": top_n,
        "skipBars": skip_bars,
        "turnoverWindow": turnover_window,
    }


def _custom_formula(template: DailyWatchRecipe, *, lookback: int, skip_bars: int,
                    turnover_window: int | None) -> str:
    if template.factor_kind == "rolling_return_std":
        return f"Std($close/Ref($close,1)-1, {lookback})"
    if template.factor_kind == "high_proximity":
        return f"$close/Max($close, {lookback})-1"
    if template.factor_kind == "return_skew":
        return f"Skew($close/Ref($close,1)-1, {lookback})"
    if template.factor_kind == "momentum_skip":
        return f"Ref($close,{skip_bars})/Ref($close,{lookback})-1"
    if template.factor_kind == "mean_turnover":
        shares = "shares_float" if template.shares_kind == "float" else "shares_out"
        return f"Log(Mean($volume/${shares}, {turnover_window or 20}))"
    if template.factor_kind == "lowvol_lowturn_composite":
        return (f"0.5*(-Z(Std($close/Ref($close,1)-1, {lookback}))) + "
                f"0.5*(-Z(Log(Mean($volume/$shares_out, {turnover_window or 20}))))")
    if template.factor_kind == "min_variance_weights":
        return f"MinVariance(LedoitWolf, Ret($close, 1), {lookback}; budget=0.95, cap=0.05)"
    return template.formula


def build_custom_recipe(template_id: str, *, recipe_id: str, recipe_version: str, name: str,
                        overrides: dict[str, Any] | None = None,
                        source: DailyWatchRecipe | None = None) -> DailyWatchRecipe:
    """Build one validated custom recipe from an implemented template.

    The template must be a built-in recipe (or an existing custom recipe when copying); only the stock pool,
    lookback window, skip window (momentum), turnover window (turnover/composite) and top-N are adjustable.
    """
    template = source if source is not None else RECIPES.get(template_id)
    if template is None:
        raise DomainError(code="unknown_recipe", message="unknown strategy template",
                          details={"templateId": template_id, "available": sorted(RECIPES)})
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 80:
        raise DomainError(code="invalid_input", message="strategy name must be 1-80 characters")
    values = _validate_custom_overrides(template, overrides or {})
    lookback = values["lookbackWindow"]
    turnover_window = values["turnoverWindow"]
    skip_bars = values["skipBars"]
    pool = ALLOWED_POOLS[values["indexSymbol"]]
    derived_from = {
        **template.derived_from,
        "strategyObjectId": f"recipe:{recipe_id}",
        "baselineRunId": f"custom-{recipe_id}",
        "templateRecipeId": template.recipe_id,
        "originalCadence": "daily",
        "derivedCadence": "daily",
    }
    derived_changes = tuple(template.derived_changes) + (
        {"item": "customTemplate", "detail": f"由模板 {template.strategy_name} 复制并自定义参数：股票池 {pool['name']}、窗口 {lookback} 日、入选 {values['topN']} 只"},
    )
    min_periods = template.turnover_min_periods
    if turnover_window is not None and min_periods is not None:
        min_periods = min(min_periods, turnover_window)
    recipe = DailyWatchRecipe(
        recipe_id=recipe_id,
        recipe_version=recipe_version,
        strategy_name=clean_name,
        display_name=f"{clean_name} · 自建日频观察榜 ({recipe_id})",
        derived_from=derived_from,
        market=template.market,
        timezone=template.timezone,
        calendar_id=template.calendar_id,
        universe_kind="index",
        index_symbol=values["indexSymbol"],
        factor_kind=template.factor_kind,
        formula=_custom_formula(template, lookback=lookback, skip_bars=skip_bars,
                                turnover_window=turnover_window),
        lookback_window=lookback,
        warmup_bars=(template.warmup_bars if template.factor_kind == "min_variance_weights" else lookback),
        adjustment=template.adjustment,
        adjustment_anchor=template.adjustment_anchor,
        leave_out_halted=template.leave_out_halted,
        leave_out_new_listings=template.leave_out_new_listings,
        leave_out_illiquid=template.leave_out_illiquid,
        new_listing_days=template.new_listing_days,
        extremes=template.extremes,
        mad_scale=template.mad_scale,
        mad_k=template.mad_k,
        scale=template.scale,
        zscore_ddof=template.zscore_ddof,
        neutralize=template.neutralize,
        size_basis=template.size_basis,
        rank_direction=template.rank_direction,
        top_n=values["topN"],
        tie_break=template.tie_break,
        signal_edge=template.signal_edge,
        reused_from_original=template.reused_from_original,
        derived_changes=derived_changes,
        original_only_omitted=template.original_only_omitted,
        expected_constituent_count=values["expectedConstituentCount"],
        factor_skip_bars=skip_bars,
        turnover_window=turnover_window,
        turnover_min_periods=min_periods,
        turnover_log=template.turnover_log,
        shares_kind=template.shares_kind,
        split_adjust_shares=template.split_adjust_shares,
    )
    return recipe


def new_quant_recipe_id() -> str:
    import uuid
    return f"quant-{uuid.uuid4().hex[:12]}"


def new_custom_recipe_id() -> str:
    import uuid
    return f"custom-{uuid.uuid4().hex[:12]}"


def next_custom_version(version: str) -> str:
    return _bump_custom_version(version)


def recipe_from_specification(spec: dict[str, Any]) -> DailyWatchRecipe:
    """Reconstruct a persisted custom recipe from its canonical specification JSON."""
    if not isinstance(spec, dict):
        raise DomainError(code="invalid_recipe", message="recipe specification must be an object")
    universe = spec.get("universe") or {}
    factor = spec.get("factor") or {}
    pre = spec.get("preprocessing") or {}
    leave_out = pre.get("leaveOut") or {}
    ranking = spec.get("ranking") or {}
    availability = spec.get("availability") or {}
    quant = spec.get("quant") or {}
    source_kind = "quant_signal" if spec.get("sourceKind") == "quant_signal" else "builtin"
    return DailyWatchRecipe(
        recipe_id=str(spec["recipeId"]),
        recipe_version=str(spec["recipeVersion"]),
        strategy_name=str(spec.get("strategyName") or spec.get("displayName") or spec["recipeId"]),
        display_name=str(spec.get("displayName") or spec.get("strategyName") or spec["recipeId"]),
        derived_from=dict(spec.get("derivedFrom") or {}),
        market=str(spec.get("market") or "CN"),
        timezone=str(spec.get("timezone") or "Asia/Shanghai"),
        calendar_id=str(spec.get("calendarId") or "XSHG"),
        universe_kind=str(universe.get("kind") or "index"),
        index_symbol=universe.get("indexSymbol"),
        factor_kind=str(factor["kind"]),
        formula=str(factor.get("formula") or ""),
        lookback_window=int(factor["lookbackWindow"]),
        warmup_bars=int(factor["warmupBars"]),
        adjustment=str(factor.get("adjustment") or "split_dividend"),
        adjustment_anchor=str(factor.get("adjustmentAnchor") or "session_date"),
        leave_out_halted=bool(leave_out.get("halted", True)),
        leave_out_new_listings=bool(leave_out.get("newListings", True)),
        leave_out_illiquid=bool(leave_out.get("illiquid", False)),
        new_listing_days=int(pre.get("newListingDays", 60)),
        extremes=str(pre.get("extremes") or "mad3"),
        mad_scale=float(pre.get("madScale", 1.4826)),
        mad_k=float(pre.get("madK", 3.0)),
        scale=str(pre.get("scale") or "zscore"),
        zscore_ddof=int(pre.get("zscoreDdof", 1)),
        neutralize=str(pre.get("neutralize") or "industry+size"),
        size_basis=str(pre.get("sizeBasis") or "raw_close_x_outstanding_shares"),
        rank_direction=str(ranking.get("direction") or "asc"),
        top_n=int(ranking.get("topN", 20)),
        tie_break=tuple(ranking.get("tieBreak") or ("symbol", "instrumentId")),
        signal_edge=str(availability.get("signalEdge") or "close"),
        reused_from_original=tuple(spec.get("reusedFromOriginal") or ()),
        derived_changes=tuple(spec.get("derivedChanges") or ()),
        original_only_omitted=tuple(spec.get("originalOnlyOmitted") or ()),
        expected_constituent_count=universe.get("expectedConstituentCount"),
        factor_skip_bars=int(factor.get("skipBars", 0)),
        turnover_window=factor.get("turnoverWindow"),
        turnover_min_periods=factor.get("turnoverMinPeriods"),
        turnover_log=bool(factor.get("turnoverLog", False)),
        shares_kind=str(factor.get("sharesKind") or "outstanding"),
        split_adjust_shares=bool(factor.get("splitAdjustShares", False)),
        source_kind=source_kind,
        quant_object_id=quant.get("objectId") if source_kind == "quant_signal" else None,
        quant_object_name=quant.get("objectName") if source_kind == "quant_signal" else None,
        quant_mode=quant.get("mode") if source_kind == "quant_signal" else None,
        quant_version=quant.get("version") if source_kind == "quant_signal" else None,
        quant_project_digest=quant.get("projectDigest") if source_kind == "quant_signal" else None,
        quant_settings_digest=quant.get("settingsDigest") if source_kind == "quant_signal" else None,
        quant_lookback_days=int(quant.get("lookbackDays", 420)) if source_kind == "quant_signal" else 420,
        quant_symbols=tuple(quant.get("symbols") or ()) if source_kind == "quant_signal" else (),
        frozen_spec=quant.get("frozenSpec") if source_kind == "quant_signal" else None,
    )
