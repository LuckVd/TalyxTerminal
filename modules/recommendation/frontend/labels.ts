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
