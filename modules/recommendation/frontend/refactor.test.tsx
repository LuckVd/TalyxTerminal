import { describe, expect, it } from "vitest";
import {
  actualMetrics, lists, matchScoreBasis, matchScoreLabel, searchRank, selectionReason,
  type Payload, type Recipe, type Stock,
} from "./model";

const baseRecipe = (overrides: Partial<Recipe> = {}): Recipe => ({
  recipeId: "lowvol-daily-v1",
  recipeVersion: "1.0.0",
  recipeDigest: "digest",
  displayName: "Low vol",
  strategyName: "Low vol",
  bindingId: "b",
  historyBindingId: null,
  market: "CN",
  timezone: "Asia/Shanghai",
  calendarId: "XSHG",
  universe: { indexSymbol: "000905.SH", expectedConstituentCount: 500 },
  factor: { kind: "rolling_return_std", formula: "Std($close/Ref($close,1)-1, 250)", lookbackWindow: 250, adjustment: "split_dividend" },
  preprocessing: { neutralize: "industry+size", scale: "zscore", extremes: "mad3" },
  ranking: { topN: 20, direction: "asc" },
  derivedFrom: {},
  derivedChanges: [],
  originalOnlyOmitted: [],
  ...overrides,
});

function rankingOf(n: number): Stock[] {
  return Array.from({ length: n }, (_, idx) => ({
    instrumentId: `i${idx + 1}`,
    symbol: `${String(idx + 1).padStart(6, "0")}.SH`,
    name: `Stock ${idx + 1}`,
    rank: idx + 1,
    score: -idx - 1,
    selected: idx < 20,
  }));
}

describe("unified match score", () => {
  it("computes 100*(N-r)/(N-1) with one decimal: 500 stocks rank 20 -> 96.2", () => {
    const ranking = rankingOf(500);
    const payload: Payload = { targets: ranking.slice(0, 20), ranking, rankedCount: 500, outcome: "selected" };
    const grouped = lists(payload);
    expect(grouped.selected[19]?.matchScore).toBe(96.2);
    expect(grouped.selected[0]?.matchScore).toBe(100);
    expect(matchScoreLabel(grouped.selected[19]!, payload)).toBe("96.2");
    expect(matchScoreBasis(payload).reason).toBe("full");
  });

  it("uses the average rank of tied exact raw scores and keeps engine order", () => {
    const ranking: Stock[] = [
      { instrumentId: "a", rank: 1, score: 0.5, selected: true },
      { instrumentId: "b", rank: 2, score: 0.5, selected: true },
      { instrumentId: "c", rank: 3, score: -1, selected: true },
    ];
    const payload: Payload = { targets: ranking, ranking, rankedCount: 3, outcome: "selected" };
    const scores = matchScoreBasis(payload).scores;
    expect(scores.get("a")).toBe(scores.get("b"));
    expect(scores.get("a")).toBe(75); // avg rank 1.5 -> 100*(3-1.5)/2
    expect(scores.get("c")).toBe(0);
  });

  it("handles single sample, zero/empty, and never invents scores for TopN-only basis", () => {
    const single: Payload = {
      targets: [{ instrumentId: "a", rank: 1, score: 1 }],
      ranking: [{ instrumentId: "a", rank: 1, score: 1 }],
      rankedCount: 1, outcome: "selected",
    };
    expect(matchScoreLabel(single.targets![0]!, single)).toBe("仅 1 只");
    const empty: Payload = { targets: [], ranking: [], rankedCount: 0, outcome: "empty" };
    expect(matchScoreBasis(empty).reason).toBe("empty");
    const topOnly: Payload = {
      targets: rankingOf(20),
      ranking: [],
      rankedCount: 500,
      outcome: "selected",
    };
    expect(matchScoreBasis(topOnly).reason).toBe("missing_basis");
    expect(matchScoreLabel(topOnly.targets![0]!, topOnly)).toBe("—");
    const incomplete: Payload = {
      targets: rankingOf(20),
      ranking: rankingOf(20),
      rankedCount: 500,
      outcome: "selected",
    };
    expect(matchScoreBasis(incomplete).reason).toBe("missing_basis");
  });

  it("search and sorting reorder rows without changing any match score", () => {
    const ranking = rankingOf(30);
    const payload: Payload = { targets: ranking.slice(0, 20), ranking, rankedCount: 30, outcome: "selected" };
    const before = new Map(lists(payload).selected.map(r => [r.instrumentId, r.matchScore]));
    const searched = searchRank(lists(payload).selected, "Stock 2", "score", false);
    expect(searched.every(row => before.get(row.instrumentId) === row.matchScore)).toBe(true);
    const sorted = searchRank(lists(payload).selected, "", "score", true);
    expect(sorted.every(row => before.get(row.instrumentId) === row.matchScore)).toBe(true);
    // equal scores keep engine rank order even when sorting descending
    const tied = searchRank([
      { instrumentId: "x", rank: 2, score: 10 },
      { instrumentId: "y", rank: 1, score: 10 },
    ], "", "score", true);
    expect(tied.map(r => r.instrumentId)).toEqual(["y", "x"]);
  });
});

describe("actual metric display and selection reason", () => {
  it("shows daily volatility, restored turnover (pre-log), momentum return and both composite metrics", () => {
    expect(actualMetrics(baseRecipe(), { instrumentId: "a", rawVolatility: 0.0123 })[0])
      .toMatchObject({ label: "日收益波动率", value: "1.23%" });
    const turnoverRecipe = baseRecipe({
      factor: { kind: "mean_turnover", formula: "Log", lookbackWindow: 20, adjustment: "split_dividend", turnoverWindow: 20 },
      ranking: { topN: 15, direction: "asc" },
    });
    expect(actualMetrics(turnoverRecipe, { instrumentId: "a", rawValue: Math.log(0.0045) })[0])
      .toMatchObject({ label: "20日平均换手率", value: "0.45%" });
    const momRecipe = baseRecipe({
      factor: { kind: "momentum_skip", formula: "Ref", lookbackWindow: 250, adjustment: "split_dividend", skipBars: 20 },
      ranking: { topN: 15, direction: "desc" },
    });
    expect(actualMetrics(momRecipe, { instrumentId: "a", rawValue: 0.234 })[0])
      .toMatchObject({ label: "区间涨幅", value: "+23.40%" });
    const compRecipe = baseRecipe({
      factor: { kind: "lowvol_lowturn_composite", formula: "combo", lookbackWindow: 250, adjustment: "split_dividend", turnoverWindow: 20 },
      ranking: { topN: 20, direction: "desc" },
    });
    const metrics = actualMetrics(compRecipe, { instrumentId: "a", rawVolatility: 0.02, rawTurn: Math.log(0.01) });
    expect(metrics.map(m => m.value)).toEqual(["2.00%", "1.00%"]);
    expect(actualMetrics(baseRecipe(), {}).length).toBe(1);
  });

  it("provides a human selection reason per factor kind and states the industry/size adjustment", () => {
    expect(selectionReason(baseRecipe(), { instrumentId: "a", rank: 3 })).toContain("行业与市值调整后波动相对较低");
    expect(selectionReason(baseRecipe({
      factor: { kind: "momentum_skip", formula: "Ref", lookbackWindow: 250, adjustment: "split_dividend", skipBars: 20 },
      ranking: { topN: 15, direction: "desc" },
    }), { instrumentId: "a", rank: 2 })).toContain("调整后 12–1 动量相对居前");
  });
});

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SnapshotBoard } from "./SnapshotBoard";
import type { Snapshot } from "./model";

describe("tentative list surface and Scheme B layout", () => {
  it("keeps tentative missing details in inspector, uses dynamic metric/industry/close columns, and keeps missing stock out of exits", () => {
    const ranking = rankingOf(20).map((row, i) => ({
      ...row,
      rawVolatility: 0.015 + i * 0.001,
      industry: "电子",
      rawClose: 12.34,
      matchScore: Math.round((100 * (20 - i - 1)) / 19 * 10) / 10,
    }));
    const payload: Payload = {
      channel: "watch", mode: "forward", validity: "current", outcome: "selected",
      sessionDate: "2026-12-15", strategyName: "测试策略", recipeId: "lowvol-daily-v1",
      targets: ranking.slice(0, 10), ranking, rankedCount: 20, selectedCount: 10,
      universeCount: 500, completeCount: 499, tentative: true, evidenceStatus: "tentative",
      missingLimit: 5, nextBackfillAt: "2026-12-16T02:00:00+08:00",
      missingStocks: [{ instrumentId: "missing-1", symbol: "600999.SH", name: "缺失股", fields: ["bars", "shares"] }],
      dataQuality: { status: "tentative", validInputCount: 499, universeCount: 500 },
      diff: { first: false, comparisonState: "compared", previousSessionDate: "2026-12-14", topListDelta: [], exitedDetails: [] },
    };
    const snapshot: Snapshot = { snapshotId: "s1", revisionNo: 1, validity: "current", payload };
    const html = renderToStaticMarkup(createElement(SnapshotBoard, {
      snapshot, recipe: baseRecipe(), channel: "watch", splitWidth: 360, onSplitWidth: () => {},
      narrow: false, summary: undefined, nowIso: "2026-12-15T20:00:00+08:00",
    }));
    // No redundant top meta-strip or yellow tentative banner above table; missing details live cleanly in inspector.
    expect(html).not.toContain("rec-meta-strip");
    expect(html).not.toContain("rec-tentative");
    expect(html).toContain("499/500 data complete · missing 1");
    expect(html).toContain("Next auto backfill");
    expect(html).toContain("600999.SH");
    expect(html).toContain("Daily bars/Share capital");
    expect(html).toContain("Match score");
    expect(html).toContain("250d volatility");
    expect(html).toContain("Industry");
    expect(html).toContain("Close");
    expect(html).not.toContain("Why selected");
    expect(html).toContain("Tentative list: missing stocks are not reported as exits.");
    // Expired backfill timestamps are omitted instead of displaying stale past times.
    const staleHtml = renderToStaticMarkup(createElement(SnapshotBoard, {
      snapshot, recipe: baseRecipe(), channel: "watch", splitWidth: 360, onSplitWidth: () => {},
      narrow: false, summary: undefined, nowIso: "2026-12-18T22:00:00+08:00",
    }));
    expect(staleHtml).not.toContain("Next auto backfill");
  });

  it("TodayView hides strategy switcher when only 1 strategy exists, merges same-day backfill+gap notices, and displays missingCount", () => {
    const recipe = baseRecipe();
    const dashboard: Dashboard = {
      today: "2026-12-18", now: "2026-12-18T22:00:00+08:00", recipes: [recipe],
      bindings: [{
        bindingId: "b", activation: "enabled", currentRevision: 1, activeRevision: 1,
        verified: true, recipeId: recipe.recipeId, baselineRunId: "run",
      }],
      history: [],
      backfills: [{
        workspaceId: "ws", bindingId: "b", revision: 1, recipeId: recipe.recipeId,
        sessionDate: "2026-12-18", state: "pending", attempts: 0,
        nextAtMs: Date.parse("2026-12-19T02:00:00+08:00"),
        lastError: "500 stocks stale",
      }],
      jobs: [{
        id: "j1", bindingId: "b", revision: 1, mode: "forward", sessionDate: "2026-12-18",
        state: "blocked", stage: "readiness", createdAtMs: 1000, finishedAtMs: 2000, cancellable: false,
        result: {
          blockingCodes: ["signal_stale", "coverage_unexplained"],
          missingSymbols: ["000009.SZ", "000021.SZ"],
          missingCount: 500,
          waitingMarket: true,
        },
      }],
      continuous: { status: "ok", blockingCodes: [], reasons: [] },
      notifications: false,
    };
    const html = renderToStaticMarkup(createElement(TodayView, {
      dashboard, recipeId: recipe.recipeId, onSelectRecipe: () => {}, channel: "watch", onSelectChannel: () => {},
      selectedSnapshotId: null, onSelectSnapshot: () => {}, snapshot: null, snapshotLoading: false,
      snapshotError: null, onRetrySnapshot: () => {}, onStartRun: async () => {}, onCancelJob: async () => {},
      onToggleBinding: async () => {}, actionBusy: false, splitWidth: 360, onSplitWidth: () => {},
      narrow: false, onLookupInstrument: () => {}, onOpenManage: () => {},
    }));
    expect(html).not.toContain("rec-roster");
    expect((html.match(/class="rec-notice[" ]/g) ?? []).length).toBe(1);
    expect(html).toContain("Waiting for post-close market data (2026-12-18)");
    expect(html).toContain("Missing symbols (500): 000009.SZ, 000021.SZ");
  });
});

import {
  bestSnapshot, buildDraftRecipe, initialRecipeTargetState, isLiveSnapshot, previewDraftSignature,
  recipeTargetReducer, resolveDisplayedSummary, todayPrimaryAction, type Dashboard, type Summary,
} from "./model";
import { strategyRationaleText } from "./labels";
import { TodayView } from "./TodayView";

describe("realtime snapshot classification", () => {
  const summary = (over: Partial<Summary>): Summary => ({
    snapshotId: "s", bindingId: "b", bindingRevision: 1, revisionNo: 1, market: "CN",
    sessionDate: "2026-12-14", channel: "watch", mode: "forward", outcome: "selected",
    validity: "current", isLatest: true, publishedAtMs: 1, ...over,
  });
  it("does not label historical backfill, tentative snapshots or stale dates as live", () => {
    expect(isLiveSnapshot(summary({ realtime: true }))).toBe(true);
    expect(isLiveSnapshot(summary({ realtime: false }))).toBe(false);
    expect(isLiveSnapshot(summary({ realtime: true, tentative: true }))).toBe(false);
    expect(isLiveSnapshot(summary({ sessionDate: "2026-12-14", realtime: true }), "2026-12-15")).toBe(false);
    expect(isLiveSnapshot(summary({ sessionDate: "2026-12-15", realtime: true }), "2026-12-15")).toBe(true);
  });

  it("bestSnapshot prioritises the latest trading day even when it is tentative or a non-realtime revision", () => {
    const live14 = summary({ snapshotId: "live14", sessionDate: "2026-12-14", realtime: true });
    const tent15 = summary({ snapshotId: "tent15", sessionDate: "2026-12-15", tentative: true, realtime: true });
    const rev15 = summary({ snapshotId: "rev15", sessionDate: "2026-12-15", realtime: false, revisionKind: "data_revision" });
    expect(bestSnapshot([live14, tent15])?.snapshotId).toBe("tent15");
    expect(bestSnapshot([live14, rev15])?.snapshotId).toBe("rev15");
    expect(isLiveSnapshot(bestSnapshot([live14, tent15]), "2026-12-15")).toBe(false);
    expect(isLiveSnapshot(bestSnapshot([live14, rev15]), "2026-12-15")).toBe(false);
    // Multi-version same day picks the latest revision (highest revisionNo) over an older one.
    const v1 = summary({ snapshotId: "v1", sessionDate: "2026-12-15", revisionNo: 1, tentative: true, isLatest: true, publishedAtMs: 10 });
    const v2 = summary({ snapshotId: "v2", sessionDate: "2026-12-15", revisionNo: 2, isLatest: true, publishedAtMs: 20 });
    expect(bestSnapshot([v1, v2])?.snapshotId).toBe("v2");
    // Latest-day replay does not override a same-day forward current list.
    const replay15 = summary({ snapshotId: "replay15", sessionDate: "2026-12-15", mode: "replay", validity: "historical", isLatest: true, publishedAtMs: 99 });
    expect(bestSnapshot([replay15, live14, v2])?.snapshotId).toBe("v2");
  });

  it("fixed historical selection is respected while default selection follows the newest day", () => {
    const live14 = summary({ snapshotId: "live14", sessionDate: "2026-12-14", realtime: true });
    const tent15 = summary({ snapshotId: "tent15", sessionDate: "2026-12-15", tentative: true, realtime: true });
    const rows = [tent15, live14];
    expect(resolveDisplayedSummary(rows, rows, "watch", "b", null)?.snapshotId).toBe("tent15");
    expect(resolveDisplayedSummary(rows, rows, "watch", "b", "live14")?.snapshotId).toBe("live14");
    // A replay from another binding/channel cannot steal the fixed selection.
    expect(resolveDisplayedSummary(rows, rows, "watch", "b", "other")).toBeDefined();
    expect(resolveDisplayedSummary(rows, rows, "watch", "b", "other")?.snapshotId).toBe("tent15");
  });
});

describe("today primary action target state", () => {
  const renderToday = (over: Record<string, unknown>) => {
    const recipe = baseRecipe();
    const dashboard: Dashboard = {
      today: "2026-12-15", now: "2026-12-15T16:00:00+08:00", recipes: [recipe],
      bindings: [{ bindingId: "b", activation: "enabled", currentRevision: 1, activeRevision: 1,
        verified: true, recipeId: recipe.recipeId, baselineRunId: "run" }],
      history: [], jobs: [], continuous: { status: "ok", blockingCodes: [], reasons: [] }, notifications: false,
      ...(over.dashboard as object ?? {}),
    };
    return renderToStaticMarkup(createElement(TodayView, {
      dashboard, recipeId: recipe.recipeId, onSelectRecipe: () => {}, channel: "watch", onSelectChannel: () => {},
      selectedSnapshotId: null, onSelectSnapshot: () => {}, snapshot: null, snapshotLoading: false,
      snapshotError: null, onRetrySnapshot: () => {}, onStartRun: async () => {}, onCancelJob: async () => {},
      onToggleBinding: async () => {}, actionBusy: false, splitWidth: 360, onSplitWidth: () => {},
      narrow: false, onLookupInstrument: () => {}, onOpenManage: () => {},
      ...over,
    }));
  };

  it("uses the backend-resolved target date in the button and disables closed/loading/failed states", () => {
    expect(todayPrimaryAction({ verified: true, targetInfo: { status: "ready", sessionDate: "2026-12-15" } }))
      .toMatchObject({ kind: "generate", enabled: true, sessionDate: "2026-12-15", mode: "forward" });
    expect(todayPrimaryAction({ verified: true, targetLoading: true, targetInfo: null }))
      .toMatchObject({ kind: "loading", enabled: false });
    expect(todayPrimaryAction({ verified: true, targetError: "network", targetInfo: null }))
      .toMatchObject({ kind: "unavailable", enabled: false });
    expect(todayPrimaryAction({ verified: true, targetInfo: { status: "closed", sessionDate: null } }))
      .toMatchObject({ kind: "closed", enabled: false });
    expect(todayPrimaryAction({ verified: true, targetInfo: { status: "waiting_market", sessionDate: "2026-12-15" } }))
      .toMatchObject({ kind: "waiting", enabled: false });
    expect(todayPrimaryAction({ verified: true, targetInfo: { status: "calendar_unknown", sessionDate: null } }))
      .toMatchObject({ kind: "unavailable", enabled: false });
    expect(todayPrimaryAction({ verified: true, targetInfo: { status: "some_new_status", sessionDate: null } }))
      .toMatchObject({ kind: "unavailable", enabled: false });
    expect(todayPrimaryAction({ verified: false, targetInfo: null }))
      .toMatchObject({ kind: "trial", enabled: true, mode: "replay" });

    const readyHtml = renderToday({ targetInfo: { recipeId: "lowvol-daily-v1", status: "ready", sessionDate: "2026-12-15" } });
    expect(readyHtml).toContain("Generate 2026-12-15 list");
    expect(readyHtml).toContain("Run target");
    const loadingHtml = renderToday({ targetInfo: null, targetLoading: true, targetError: null });
    expect(loadingHtml).toContain("Resolving target trading day…");
    expect(loadingHtml).not.toContain(">Market closed<");
    const errorHtml = renderToday({ targetInfo: null, targetLoading: false, targetError: "network down" });
    expect(errorHtml).toContain("Target date unavailable");
    expect(errorHtml).not.toContain(">Market closed<");
    const unknownHtml = renderToday({ targetInfo: { recipeId: "lowvol-daily-v1", status: "calendar_unknown", sessionDate: null } });
    expect(unknownHtml).toContain("Target date unavailable");
    expect(unknownHtml).not.toContain(">Market closed<");
  });

  it("refreshes the target within one strategy, ignores late responses and recovers after a failure", () => {
    let state = recipeTargetReducer(initialRecipeTargetState, { type: "start", seq: 1, recipeId: "r1" });
    expect(state).toMatchObject({ recipeId: "r1", target: null, loading: true, error: null });
    state = recipeTargetReducer(state, { type: "failure", seq: 1, recipeId: "r1", message: "network down" });
    expect(state).toMatchObject({ target: null, loading: false, error: "network down" });
    // The next refresh retries and recovers; the earlier failure no longer sticks.
    state = recipeTargetReducer(state, { type: "start", seq: 2, recipeId: "r1" });
    expect(state).toMatchObject({ target: null, loading: true, error: null });
    state = recipeTargetReducer(state, {
      type: "success", seq: 2, recipeId: "r1",
      target: { sessionDate: "2026-12-14", status: "ready", realtime: false },
    });
    expect(state).toMatchObject({ target: { recipeId: "r1", sessionDate: "2026-12-14" }, loading: false, error: null });
    // Same recipe after the close: background refresh keeps the old date until the fresh target arrives.
    state = recipeTargetReducer(state, { type: "start", seq: 3, recipeId: "r1" });
    expect(state).toMatchObject({ target: { sessionDate: "2026-12-14" }, loading: false });
    state = recipeTargetReducer(state, {
      type: "success", seq: 3, recipeId: "r1",
      target: { sessionDate: "2026-12-15", status: "ready", realtime: true },
    });
    expect(state).toMatchObject({ target: { sessionDate: "2026-12-15" }, loading: false });
    // A late response from the older request must not overwrite the newer 15th target.
    const lateSuccess = recipeTargetReducer(state, {
      type: "success", seq: 2, recipeId: "r1",
      target: { sessionDate: "2026-12-14", status: "ready" },
    });
    const lateFailure = recipeTargetReducer(state, { type: "failure", seq: 2, recipeId: "r1", message: "old" });
    expect(lateSuccess.target?.sessionDate).toBe("2026-12-15");
    expect(lateFailure).toBe(state);
    // Switching strategy drops the old target and later responses for the previous strategy are ignored.
    state = recipeTargetReducer(state, { type: "start", seq: 4, recipeId: "r2" });
    expect(state).toMatchObject({ recipeId: "r2", target: null, loading: true });
    const staleRecipe = recipeTargetReducer(state, {
      type: "success", seq: 3, recipeId: "r1", target: { sessionDate: "2026-12-15", status: "ready" },
    });
    expect(staleRecipe).toBe(state);
  });
});

describe("draft recipe description and preview invalidation signatures", () => {
  it("builds the 120-day top-5 description from the draft and states adjusted relative ranking", () => {
    const draft = buildDraftRecipe(baseRecipe(), {
      name: "我的中证500低波", indexSymbol: "000300.SH", lookbackWindow: 120, topN: 5,
    });
    expect(draft?.universe.indexSymbol).toBe("000300.SH");
    expect(draft?.universe.expectedConstituentCount).toBe(300);
    expect(draft?.factor.lookbackWindow).toBe(120);
    expect(draft?.ranking.topN).toBe(5);
    const text = strategyRationaleText(draft);
    expect(text).toContain("120");
    expect(text).toContain("5 只");
    expect(text).toContain("行业与市值调整");
    expect(text).not.toContain("250");
    expect(text).not.toContain("20 只");
  });
  it("changes the preview signature whenever pool, window, topN or date changes", () => {
    const base = { name: "a", indexSymbol: "000905.SH", lookbackWindow: 250, topN: 20, previewDate: "2026-12-10" };
    const sig = previewDraftSignature(base);
    expect(previewDraftSignature({ ...base, indexSymbol: "000300.SH" })).not.toBe(sig);
    expect(previewDraftSignature({ ...base, lookbackWindow: 120 })).not.toBe(sig);
    expect(previewDraftSignature({ ...base, topN: 5 })).not.toBe(sig);
    expect(previewDraftSignature({ ...base, previewDate: "2026-12-11" })).not.toBe(sig);
    expect(previewDraftSignature({ ...base })).toBe(sig);
  });
});
