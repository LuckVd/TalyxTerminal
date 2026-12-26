import { t } from "./i18n";
import type { Channel, Mode, Recipe } from "./model";

export function shortStrategyName(recipe?: Recipe | null): string {
  if (!recipe) return t("Strategy");
  switch (recipe.recipeId) {
    case "lowvol-daily-v1": return t("CSI 500 · Low vol");
    case "csi500-lowvol-lowturn-v1": return t("CSI 500 · Low vol low turnover");
    case "csi300-lowvol-v1": return t("CSI 300 · Low vol");
    case "csi300-low-turnover-v1": return t("CSI 300 · Low turnover");
    case "csi300-momentum-12-1-v1": return t("CSI 300 · Momentum 12-1");
    case "csi800-minv-daily-v1": return t("CSI 800 · Min variance");
    default: return recipe.strategyName || recipe.displayName || recipe.recipeId;
  }
}

export function channelLabel(channel: Channel | string): string {
  switch (channel) {
    case "watch": return t("Watch list");
    case "decision": return t("Strategy decision");
    case "simulation": return t("Simulated execution");
    default: return channel;
  }
}

export function modeLabel(mode: Mode | string, validity?: string): string {
  if (mode === "forward" && validity === "current") return t("Live today");
  if (mode === "forward" && validity === "expired") return t("Forward (expired)");
  if (mode === "forward") return t("Forward");
  if (mode === "replay") return t("Historical replay");
  if (mode === "backfill") return t("Backfill");
  if (mode === "import") return t("History import");
  return mode;
}

export function watchStatusLabel(status?: string): string {
  switch (status) {
    case "first_observation": return t("First observation");
    case "entered": return t("Entered");
    case "retained": return t("Retained");
    case "exited": return t("Exited");
    case "selected": return t("Selected");
    default: return t("Not in top list");
  }
}

export function outcomeLabel(outcome?: string): string {
  switch (outcome) {
    case "selected": return t("Selected");
    case "empty": return t("Empty list");
    case "decided": return t("Decided");
    case "no_event": return t("No rebalance");
    case "skipped": return t("Skipped");
    case "updated": return t("Orders recorded");
    case "unsupported": return t("Unsupported");
    default: return outcome ?? "—";
  }
}

export function activationLabel(activation?: string): string {
  switch (activation) {
    case "enabled": return t("Auto enabled");
    case "paused": return t("Paused");
    case "disabled": return t("Disabled");
    default: return t("Unregistered");
  }
}

export function jobStateLabel(state: string): string {
  switch (state) {
    case "queued": return t("Queued");
    case "running": return t("Running");
    case "succeeded": return t("Succeeded");
    case "blocked": return t("Blocked");
    case "failed": return t("Failed");
    case "cancelled": return t("Cancelled");
    default: return state;
  }
}

export function jobStageLabel(stage: string): string {
  switch (stage) {
    case "queued": return t("Waiting in queue");
    case "reading": return t("Reading market data");
    case "readiness": return t("Checking data readiness");
    case "compute": return t("Computing rankings");
    case "publishing": return t("Publishing snapshot");
    case "published": return t("Published");
    case "importing": return t("Importing verified run");
    case "imported": return t("Imported");
    case "reconciled": return t("Reconciled");
    case "interrupted": return t("Interrupted");
    case "cancelled": return t("Cancelled");
    case "error": return t("Error");
    case "done": return t("Completed");
    default: return stage;
  }
}

export function directionLabel(direction?: string | null): string {
  switch (direction) {
    case "long": return t("Long");
    case "short": return t("Short");
    default: return direction ?? "—";
  }
}

export function exitReasonLabel(reason?: string): string {
  switch (reason) {
    case "dropped_below_top_n": return t("Dropped below top N");
    case "left_universe": return t("Left index universe");
    case "halted":
    case "confirmed_suspended": return t("Suspended");
    case "insufficient_history": return t("Insufficient history");
    case "new_listing": return t("New listing excluded");
    case "excluded": return t("Excluded by gate");
    default: return reason ?? "—";
  }
}

export function coverageClassLabel(cls?: string): string {
  switch (cls) {
    case "valid": return t("Valid");
    case "confirmed_suspended": return t("Confirmed suspended");
    case "insufficient_history": return t("Insufficient history");
    case "not_applicable": return t("Not applicable");
    case "unknown_missing": return t("Unexplained missing");
    case "invalid": return t("Invalid data");
    default: return cls ?? "—";
  }
}

export function blockingCodeLabel(code: string): string {
  switch (code) {
    case "calendar_unknown": return t("Trading calendar unavailable");
    case "market_incomplete": return t("Market bars incomplete or still downloading");
    case "coverage_unexplained": return t("Unexplained missing constituents");
    case "signal_stale": return t("Signal is stale");
    case "input_revision_changed": return t("Input revision changed during run");
    case "no_verified_rolling_signal_version": return t("No verified independent rolling signal version");
    case "source_changed": return t("Source strategy or policy changed");
    case "artifact_incomplete": return t("Run artifacts incomplete");
    case "capability_missing": return t("Required Quant native capability missing");
    case "deadline_missed": return t("Observation window deadline missed");
    case "interrupted": return t("Job interrupted before completion");
    default: return code;
  }
}

export function blockingNextStep(codes: string[], jobDate: string, suggestedDate: string): string | null {
  const found = new Set(codes);
  if (!found.has("coverage_unexplained") && !found.has("market_incomplete")) return null;
  return t("Next: go to the Market module to fill index daily bars and corporate actions for {date}, or run a historical replay on the latest available trading day ({suggested}).", {
    date: jobDate || suggestedDate,
    suggested: suggestedDate,
  });
}

export function noticeKindLabel(kind: string): string {
  switch (kind) {
    case "published": return t("Published");
    case "blocked": return t("Blocked");
    case "recovered": return t("Recovered");
    default: return kind;
  }
}

export function scoreMeaning(recipe?: Recipe): string {
  if (!recipe) return t("Ranked by preprocessed factor score.");
  const direction = recipe.ranking.direction === "asc"
    ? t("Lower score ranks higher")
    : t("Higher score ranks higher");
  return t("{direction}; formula {formula} ({window}d lookback, {extremes}, {scale}, neutralize {neutralize}).", {
    direction,
    formula: recipe.factor.formula,
    window: recipe.factor.lookbackWindow,
    extremes: recipe.preprocessing.extremes,
    scale: recipe.preprocessing.scale,
    neutralize: recipe.preprocessing.neutralize,
  });
}

export function instrumentDayStatusLabel(status: string): string {
  switch (status) {
    case "selected": return t("Selected");
    case "not_selected": return t("Not selected");
    case "no_sample": return t("No recorded sample");
    default: return status;
  }
}

export function missingFieldLabel(field: string): string {
  switch (field) {
    case "bars": return t("Daily bars");
    case "actions": return t("Adjustment factors");
    case "factors": return t("Adjustment factors");
    case "classification": return t("Industry classification");
    case "shares": return t("Share capital");
    case "identity": return t("Constituent identity");
    default: return field;
  }
}

export function jobPhaseLabel(phase?: string): string {
  switch (phase) {
    case "queued": return t("Waiting in queue");
    case "reading": return t("Reading market data");
    case "validating":
    case "readiness": return t("Checking data readiness");
    case "computing":
    case "compute": return t("Computing rankings");
    case "writing":
    case "publishing": return t("Writing snapshot");
    case "done":
    case "published": return t("Published");
    case "blocked": return t("Needs attention");
    case "importing": return t("Importing verified run");
    case "timeout": return t("Timed out");
    default: return phase ?? "";
  }
}

export function trendLabel(direction?: string): string {
  return direction === "asc" ? t("Lower ranks higher") : t("Higher ranks higher");
}

export function matchScoreNote(): string {
  return t("Match score only reflects the relative position inside this pool on this date; it is not a return, win rate or strategy-quality measure.");
}

export function quantModeLabel(mode?: string): string {
  switch (mode) {
    case "formula": return t("Formula");
    case "code": return t("Python code");
    case "multi_factor": return t("Multi-factor");
    case "tabular_ml": return t("Tabular ML");
    default: return mode ?? "—";
  }
}

export function quantSourceLabel(recipe?: Recipe): string {
  if (!recipe || recipe.sourceKind !== "quant_signal") return "";
  const mode = quantModeLabel(recipe.quant?.mode);
  const version = recipe.quant?.version != null ? ` v${recipe.quant.version}` : "";
  return t("Source: Quant ({mode}){version}", { mode, version });
}

export function templateLabel(templateId?: string): string {
  switch (templateId) {
    case "lowvol-daily-v1": return t("Low volatility");
    case "csi500-lowvol-lowturn-v1": return t("Low volatility + low turnover");
    case "csi300-lowvol-v1": return t("Low volatility");
    case "csi300-low-turnover-v1": return t("Low turnover");
    case "csi300-momentum-12-1-v1": return t("12-1 momentum");
    case "csi800-minv-daily-v1": return t("CSI 800 minimum variance");
    default: return templateId ?? t("Custom");
  }
}

export const templateName = templateLabel;

export function poolLabel(indexSymbol?: string): string {
  if (indexSymbol === "000905.SH") return t("CSI 500");
  if (indexSymbol === "000300.SH") return t("CSI 300");
  if (indexSymbol === "000906.SH") return t("CSI 800");
  return indexSymbol ?? "—";
}

export function dataQualityStatusLabel(status?: string): string {
  switch (status) {
    case "passed": return t("Passed");
    case "tentative": return t("Tentative");
    case "blocked": return t("Blocked");
    default: return status ?? "—";
  }
}

export function evidenceStatusLabel(status?: string): string {
  switch (status) {
    case "verified": return t("Verified");
    case "tentative": return t("Tentative");
    case "blocked": return t("Blocked");
    default: return status ?? "—";
  }
}

export function metricColumnLabel(recipe?: Recipe): string {
  switch (recipe?.factor?.kind) {
    case "rolling_return_std":
      return t("{days}d volatility", { days: recipe.factor.lookbackWindow });
    case "mean_turnover":
      return t("{days}d turnover", { days: recipe.factor.turnoverWindow ?? 20 });
    case "momentum_skip":
      return t("Period return");
    case "quant_signal":
      return t("Factor score");
    case "min_variance_weights":
      return t("Target weight");
    default:
      return t("Actual metric");
  }
}

export function strategyRationaleText(recipe?: Recipe): string {
  if (!recipe) return "";
  const pool = recipe.universe.indexSymbol === "000905.SH" ? "中证500"
    : recipe.universe.indexSymbol === "000300.SH" ? "沪深300"
      : recipe.universe.indexSymbol === "000906.SH" ? "中证800"
        : (recipe.universe.indexSymbol ?? recipe.market);
  const top = recipe.ranking.topN;
  const minvPool = recipe.universe.indexSymbol === "000906.SH" ? "中证800（沪深300 ∪ 中证500）" : pool;
  const direction = recipe.ranking.direction === "asc" ? "越低越靠前" : "越高越靠前";
  switch (recipe.factor.kind) {
    case "min_variance_weights":
      return t("{pool} daily rolling minimum-variance observation list · Ledoit-Wolf shrinkage on the trailing {days} trading-day daily returns, minimum-variance optimization with target invested weight 95.0%, single-name cap 5.0% and 5.0% cash; the full non-zero weight portfolio is the defensive basket and the top {top} weights form the selected watch list. The original monthly-rebalance backtest (+7.44% / -12.66% / Sharpe 0.733) is a complete 95% weight portfolio and is not directly attributable to this daily rolling list.", {
        pool: minvPool,
        days: recipe.factor.lookbackWindow,
        top,
      });
    case "rolling_return_std":
      return `${pool} · 按近 ${recipe.factor.lookbackWindow} 日收益波动率计算，并经行业与市值调整后，选取调整后相对最低的 ${top} 只（调整后分值${direction}）`;
    case "mean_turnover":
      return `${pool} · 按近 ${recipe.factor.turnoverWindow ?? 20} 日平均换手率计算，并经行业与市值调整后，选取调整后相对最低的 ${top} 只（调整后分值${direction}）`;
    case "momentum_skip":
      return `${pool} · 按近 ${recipe.factor.lookbackWindow} 日（跳过近 ${recipe.factor.skipBars ?? 20} 日）区间涨幅计算，并经行业与市值调整后，选取调整后相对居前的 ${top} 只（调整后分值${direction}）`;
    case "lowvol_lowturn_composite":
      return `${pool} · 综合低波动与低换手两项因子，并经行业与市值调整后，选取调整后相对居前的 ${top} 只（调整后综合分${direction}）`;
    case "quant_signal":
      return `${pool} · 复用 Quant 回测信号（v${recipe.quant?.version ?? "?"}）每日评分，按原始分${direction}选取前 ${top} 只`;
    default:
      return `${pool} · 经行业与市值调整后，按 ${recipe.factor.formula} 选取前 ${top} 只`;
  }
}
