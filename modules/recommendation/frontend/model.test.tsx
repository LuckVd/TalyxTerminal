import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { at, isPermissionError, RecommendationApiError, route } from "./api";
import {
  actualMetrics,
  bestSnapshot, channelBindingId, classifyRankChange, fixed, formatMarketCap, formatRankDeltaNumber,
  isIsoDate, isLiveSnapshot, latestGap, lists, normalizeContinuousReasons, normalizeInstrumentHistory,
  normalizeResonance, percent, recipeHasHistoryBinding, resonanceDefaults, runRequest, searchRank, shiftDate,
  suggestedReplayDate,
  type Binding, type Dashboard, type Job, type Payload, type Recipe, type Snapshot, type Summary,
} from "./model";
import { metricColumnLabel, poolLabel, strategyRationaleText, templateName } from "./labels";
import { ManageView } from "./ManageView";
import { SnapshotBoard } from "./SnapshotBoard";
import { TodayView } from "./TodayView";

const sampleRecipe: Recipe = {
  recipeId: "lowvol-daily-v1",
  recipeVersion: "1.1.0",
  recipeDigest: "abcdef1234567890abcdef1234567890",
  displayName: "#8 CSI 500 Low Volatility Daily Watch",
  strategyName: "Strategy 8 CSI 500 LowVol Top20",
  bindingId: "bind-watch-1",
  historyBindingId: "bind-history-1",
  market: "CN",
  timezone: "Asia/Shanghai",
  calendarId: "XSHG",
  universe: { indexSymbol: "000905.SH", expectedConstituentCount: 500 },
  factor: { kind: "rolling_return_std", formula: "Std($close/Ref($close,1)-1, 250)", lookbackWindow: 250, adjustment: "split_dividend" },
  preprocessing: { neutralize: "industry+size", scale: "zscore", extremes: "mad3" },
  ranking: { topN: 20, direction: "asc" },
  derivedFrom: { baselineRunId: "run-baseline-8", originalCadence: "monthly" },
  derivedChanges: [{ item: "daily", detail: "Removed monthly resample" }],
  originalOnlyOmitted: [{ item: "weights", detail: "No 4.75% target weights" }],
};

const sampleSummary = (overrides: Partial<Summary> = {}): Summary => ({
  snapshotId: "snap-1",
  bindingId: "bind-watch-1",
  bindingRevision: 1,
  revisionNo: 1,
  market: "CN",
  sessionDate: "2026-12-11",
  channel: "watch",
  mode: "replay",
  outcome: "selected",
  validity: "historical",
  isLatest: true,
  publishedAtMs: 1_700_000_000_000,
  targetCounts: 20,
  eventCounts: 0,
  rankingCount: 498,
  ...overrides,
});

describe("recommendation pure model logic", () => {
  it("bestSnapshot prefers live forward current over replay, and falls back to newest valid replay", () => {
    const olderReplay = sampleSummary({ snapshotId: "s-old", sessionDate: "2026-12-09", mode: "replay", validity: "historical" });
    const newerReplay = sampleSummary({ snapshotId: "s-new", sessionDate: "2026-12-11", mode: "replay", validity: "historical" });
    const expiredForward = sampleSummary({ snapshotId: "s-exp", sessionDate: "2026-12-12", mode: "forward", validity: "expired" });
    const liveForward = sampleSummary({ snapshotId: "s-live", sessionDate: "2026-12-12", mode: "forward", validity: "current" });

    expect(bestSnapshot([olderReplay, newerReplay, expiredForward])?.snapshotId).toBe("s-new");
    expect(bestSnapshot([olderReplay, liveForward, newerReplay])?.snapshotId).toBe("s-live");
    expect(isLiveSnapshot(liveForward)).toBe(true);
    expect(isLiveSnapshot(newerReplay)).toBe(false);
    expect(isLiveSnapshot(expiredForward)).toBe(false);
  });

  it("latestGap flags unresolved blocked runs on or after shown date and ignores superseded or import jobs", () => {
    const shown = sampleSummary({ sessionDate: "2026-12-10" });
    const jobs: Job[] = [
      { id: "j-import", bindingId: "bind-watch-1", revision: 1, mode: "import", sessionDate: "2026-12-12", state: "failed", stage: "error", createdAtMs: 500, finishedAtMs: 510, cancellable: false },
      { id: "j-old-block", bindingId: "bind-watch-1", revision: 1, mode: "replay", sessionDate: "2026-12-11", state: "blocked", stage: "readiness", createdAtMs: 100, finishedAtMs: 110, cancellable: false, result: { blockingCodes: ["market_incomplete"] } },
      { id: "j-retry-ok", bindingId: "bind-watch-1", revision: 1, mode: "replay", sessionDate: "2026-12-11", state: "succeeded", stage: "published", createdAtMs: 200, finishedAtMs: 210, cancellable: false },
      { id: "j-live-block", bindingId: "bind-watch-1", revision: 1, mode: "forward", sessionDate: "2026-12-12", state: "blocked", stage: "readiness", createdAtMs: 300, finishedAtMs: 310, cancellable: false, result: { blockingCodes: ["coverage_unexplained"], missingSymbols: ["000001.SZ"] } },
    ];
    expect(latestGap(jobs, "bind-watch-1", shown)?.id).toBe("j-live-block");
    expect(latestGap(jobs.slice(0, 3), "bind-watch-1", shown)).toBeUndefined();
  });

  it("lists computes entered, retained, exited and rank deltas for compared and compared_across_gap", () => {
    const makePayload = (comparisonState: string, first = false): Payload => ({
      targets: [
        { instrumentId: "CN:000001", symbol: "000001.SZ", name: "PingAn", rank: 1, score: -2.1, rawVolatility: 0.012, industry: "Finance", watchStatus: "retained", previousRank: 4, rankChange: 3 },
        { instrumentId: "CN:600000", symbol: "600000.SH", name: "SPDB", rank: 2, score: -1.9, rawVolatility: 0.013, industry: "Finance", watchStatus: "entered", previousRank: 24, rankChange: 22 },
      ],
      ranking: [
        { instrumentId: "CN:000001", symbol: "000001.SZ", name: "PingAn", rank: 1, score: -2.1, rawClose: 11.2 },
        { instrumentId: "CN:600000", symbol: "600000.SH", name: "SPDB", rank: 2, score: -1.9, rawClose: 9.8 },
        { instrumentId: "CN:600036", symbol: "600036.SH", name: "CMB", rank: 25, score: -0.8, rawClose: 34.5 },
      ],
      exclusions: [
        { instrumentId: "CN:300001", symbol: "300001.SZ", name: "TELD", coverageClass: "insufficient_history", exclusionCode: "new_listing", reason: "Listed under 60 days" },
      ],
      diff: {
        first,
        comparisonState,
        previousSessionDate: first ? null : "2026-12-09",
        historyGap: comparisonState === "compared_across_gap",
        gapTradingDays: comparisonState === "compared_across_gap" ? ["2026-12-10"] : [],
        topListDelta: [
          { instrumentId: "CN:000001", status: "retained", previousRank: 4, currentRank: 1, rankChange: 3, previousScore: -1.8 },
          { instrumentId: "CN:600000", status: "entered", previousRank: 24, currentRank: 2, rankChange: 22, previousScore: -1.1 },
        ],
        exitedDetails: [
          { instrumentId: "CN:600036", symbol: "600036.SH", name: "CMB", previousRank: 18, currentRank: 25, rankChange: -7, currentScore: -0.8, exitReason: "dropped_below_top_n" },
        ],
      },
    });

    const normal = lists(makePayload("compared"));
    expect(normal.entered.map(r => r.symbol)).toEqual(["600000.SH"]);
    expect(normal.retained.map(r => r.symbol)).toEqual(["000001.SZ"]);
    expect(normal.selected[0]?.rawClose).toBe(11.2);
    expect(normal.selected[0]?.previousScore).toBe(-1.8);
    expect(normal.exited).toHaveLength(1);
    expect(normal.exited[0]?.rank).toBe(25);
    expect(normal.exited[0]?.rankChange).toBe(-7);
    expect(normal.excluded).toHaveLength(1);

    // Regression: compared_across_gap must NOT drop deltas or exits
    const acrossGap = lists(makePayload("compared_across_gap"));
    expect(acrossGap.entered).toHaveLength(1);
    expect(acrossGap.exited).toHaveLength(1);
    expect(acrossGap.selected[1]?.rankChange).toBe(22);

    // First observation must clear previousRank/rankChange and report zero exits
    const firstObs = lists(makePayload("first_observation", true));
    expect(firstObs.exited).toEqual([]);
    expect(firstObs.selected[0]?.previousRank).toBeNull();
    expect(firstObs.selected[0]?.rankChange).toBeNull();
    expect(firstObs.selected[0]?.watchStatus).toBe("first_observation");
  });

  it("searchRank filters across fields and sorts with nulls last", () => {
    const rows = [
      { instrumentId: "a", symbol: "600010.SH", name: "Alpha", industry: "Steel", rank: 5, rankChange: -2, score: -1.1 },
      { instrumentId: "b", symbol: "000002.SZ", name: "Beta", industry: "Bank", rank: 1, rankChange: null, score: -2.5 },
      { instrumentId: "c", symbol: "600020.SH", name: "Gamma", industry: "Bank", rank: 3, rankChange: 8, score: -1.8 },
    ];
    expect(searchRank(rows, "bank", "rank", false).map(r => r.instrumentId)).toEqual(["b", "c"]);
    expect(searchRank(rows, "", "rankChange", true).map(r => r.instrumentId)).toEqual(["c", "a", "b"]);
  });

  it("formats rank deltas, numbers, dates, and builds runRequest accurately", () => {
    expect(classifyRankChange(5, false)).toBe("up");
    expect(classifyRankChange(-3, false)).toBe("down");
    expect(classifyRankChange(0, false)).toBe("flat");
    expect(classifyRankChange(null, false)).toBe("unknown");
    expect(classifyRankChange(5, true)).toBe("first");
    expect(formatRankDeltaNumber(7)).toBe("+7");
    expect(formatRankDeltaNumber(-4)).toBe("-4");
    expect(formatRankDeltaNumber(0)).toBe("0");
    expect(formatRankDeltaNumber(null)).toBe("—");
    expect(percent(0.0475)).toBe("4.75%");
    expect(percent(null)).toBe("—");
    expect(fixed(-1.23456, 4)).toBe("-1.2346");
    expect(formatMarketCap(2.5e10)).toBe("250.00e8");
    expect(shiftDate("2026-12-14", -30)).toBe("2026-11-14");
    expect(isIsoDate("2026-12-14")).toBe(true);
    expect(isIsoDate("2026-02-30")).toBe(false);

    expect(runRequest(sampleRecipe, undefined, "replay", "2026-12-11", "req-1")).toEqual({
      recipeId: "lowvol-daily-v1", mode: "replay", revision: 0, requestId: "req-1", sessionDate: "2026-12-11",
    });
    const binding: Binding = { bindingId: "bind-watch-1", activation: "enabled", currentRevision: 2, activeRevision: 2, verified: true, recipeId: "lowvol-daily-v1", baselineRunId: "run-baseline-8" };
    expect(runRequest(sampleRecipe, binding, "forward", "", "req-2")).toEqual({
      recipeId: "lowvol-daily-v1", mode: "forward", revision: 2, requestId: "req-2",
    });
    expect(runRequest(sampleRecipe, binding, "forward", "2026-12-14", "req-3")).toEqual({
      recipeId: "lowvol-daily-v1", mode: "forward", revision: 2, requestId: "req-3", sessionDate: "2026-12-14",
    });
    expect(channelBindingId(sampleRecipe, "watch", [binding], [])).toBe("bind-watch-1");
    expect(channelBindingId(sampleRecipe, "decision", [binding], [])).toBe("bind-history-1");
  });

  it("channelBindingId never borrows another strategy's history channel", () => {
    const recipeWithoutHistory: Recipe = {
      ...sampleRecipe,
      recipeId: "csi300-lowvol-v1",
      historyBindingId: null,
      derivedFrom: { baselineRunId: "run-csi300-baseline" },
    };
    const watchBinding: Binding = {
      bindingId: "bind-watch-1", activation: "disabled", currentRevision: 1, activeRevision: null, verified: false,
      recipeId: "lowvol-daily-v1", baselineRunId: "run-baseline-8",
    };
    const otherHistory = sampleSummary({
      snapshotId: "snap-dec-8", bindingId: "bind-history-1", channel: "decision", mode: "replay", validity: "historical",
    });
    expect(channelBindingId(recipeWithoutHistory, "decision", [watchBinding], [otherHistory])).toBeNull();
    expect(channelBindingId(recipeWithoutHistory, "simulation", [watchBinding], [otherHistory])).toBeNull();
    expect(recipeHasHistoryBinding(recipeWithoutHistory, [watchBinding])).toBe(false);
    expect(channelBindingId(recipeWithoutHistory, "watch", [watchBinding], [otherHistory])).toBe("bind-watch-1");

    // A matching baselineRunId binding is still a valid strategy-owned history channel.
    const ownHistory: Binding = {
      ...watchBinding, bindingId: "bind-csi300-history", recipeId: null, baselineRunId: "run-csi300-baseline",
    };
    expect(channelBindingId(recipeWithoutHistory, "decision", [watchBinding, ownHistory], [otherHistory]))
      .toBe("bind-csi300-history");
    expect(recipeHasHistoryBinding(recipeWithoutHistory, [watchBinding, ownHistory])).toBe(true);
    expect(recipeHasHistoryBinding(sampleRecipe, [watchBinding])).toBe(true);
  });

  it("resonanceDefaults picks forward when present, otherwise replay, on the latest watch date; suggestedReplayDate falls back to today", () => {
    const replayWatch = sampleSummary({ snapshotId: "s-r", sessionDate: "2026-12-10", channel: "watch", mode: "replay", validity: "historical" });
    const expiredForward = sampleSummary({ snapshotId: "s-o", sessionDate: "2026-12-09", channel: "watch", mode: "forward", validity: "expired" });
    const liveForward = sampleSummary({ snapshotId: "s-live", sessionDate: "2026-12-08", channel: "watch", mode: "forward", validity: "current" });
    const watchForward = sampleSummary({ snapshotId: "s-d", sessionDate: "2026-12-12", channel: "decision", mode: "forward", validity: "current" });
    // Expired or non-watch forward snapshots fall back to replay instead of querying an empty forward resonance.
    expect(resonanceDefaults([replayWatch, expiredForward], "2026-12-14")).toEqual({ mode: "replay", date: "2026-12-10" });
    expect(resonanceDefaults([watchForward, replayWatch], "2026-12-14")).toEqual({ mode: "replay", date: "2026-12-10" });
    // A current live watch snapshot is preferred in forward mode and keeps its own date even if replay is newer.
    expect(resonanceDefaults([replayWatch, liveForward], "2026-12-14")).toEqual({ mode: "forward", date: "2026-12-08" });
    expect(resonanceDefaults([replayWatch], "2026-12-14")).toEqual({ mode: "replay", date: "2026-12-10" });
    expect(resonanceDefaults([expiredForward], "2026-12-14")).toEqual({ mode: "replay", date: "2026-12-09" });
    expect(resonanceDefaults([], "2026-12-14")).toEqual({ mode: "replay", date: "2026-12-14" });
    expect(suggestedReplayDate({ today: "2026-12-14" })).toBe("2026-12-14");
    expect(suggestedReplayDate({ today: "2026-12-14", suggestedReplayDate: "2026-12-10" })).toBe("2026-12-10");
  });

  it("normalizes continuous reasons, resonance and instrument history loosely", () => {
    const reasons = normalizeContinuousReasons([
      "plain blocker",
      { code: "capability_missing", requirement: "frozenStrategy", message: "Missing frozen run", nextStep: "Add Quant support", evidence: "quant.create_object" },
    ]);
    expect(reasons).toHaveLength(2);
    expect(reasons[0]).toEqual({ code: "reason_1", message: "plain blocker" });
    expect(reasons[1]?.nextStep).toBe("Add Quant support");

    const structuredRes = normalizeResonance({
      sessionDate: "2026-12-11",
      validCount: 2,
      familyCount: 3,
      absent: [{ bindingId: "b3", reason: "blocked", blockingCodes: ["market_incomplete"] }],
      rows: [{ instrumentId: "CN:000001", symbol: "000001.SZ", name: "PingAn", votes: 2, sources: [{ recipeId: "lowvol-daily-v1", rank: 1, score: -2.0 }] }],
    });
    expect(structuredRes.structured).toBe(true);
    expect(structuredRes.rows[0]?.votes).toBe(2);
    expect(structuredRes.absent[0]?.blockingCodes).toEqual(["market_incomplete"]);

    const unknownRes = normalizeResonance({ customMetric: 42 });
    expect(unknownRes.structured).toBe(false);
    expect(unknownRes.raw).toEqual({ customMetric: 42 });

    const inst = normalizeInstrumentHistory({
      instrumentId: "CN:000001",
      days: [{ sessionDate: "2026-12-11", status: "selected", votes: 1, sources: [{ recipeId: "lowvol-daily-v1", rank: 3 }] }],
    });
    expect(inst.structured).toBe(true);
    expect(inst.days[0]?.status).toBe("selected");
  });
});

describe("recommendation api helper", () => {
  it("encodes path segments, query parameters and surfaces structured API & permission errors", async () => {
    expect(at`/instruments/${"CN:000001/A"}/history`).toBe("/instruments/CN%3A000001%2FA/history");

    const calls: { url: string; init?: RequestInit }[] = [];
    const ctx = {
      routes: {
        fetch: async (url: string, init?: RequestInit) => {
          calls.push({ url, init });
          if (url.startsWith("/forbidden")) {
            return {
              ok: false,
              status: 403,
              statusText: "Forbidden",
              headers: { get: () => "application/json" },
              json: async () => ({ error: { code: "forbidden", message: "Workspace access denied", traceId: "tr-99" } }),
            };
          }
          return {
            ok: true,
            status: 200,
            headers: { get: () => "application/json" },
            json: async () => ({ ok: true }),
          };
        },
      },
    } as unknown as ModuleContext;

    await route(ctx, "GET", "/resonance", { sessionDate: "2026-12-11", channel: "watch", empty: undefined });
    expect(calls[0]?.url).toBe("/resonance?sessionDate=2026-12-11&channel=watch");

    try {
      await route(ctx, "GET", "/forbidden");
      expect.unreachable("should throw");
    } catch (error) {
      expect(error).toBeInstanceOf(RecommendationApiError);
      expect(isPermissionError(error)).toBe(true);
      expect((error as RecommendationApiError).traceId).toBe("tr-99");
    }
  });
});

describe("recommendation UI markup smoke tests", () => {
  it("renders watch, decision and simulation channels cleanly with clear mode/channel separation", () => {
    const watchSnap: Snapshot = {
      snapshotId: "snap-w1",
      revisionNo: 1,
      payload: {
        sessionDate: "2026-12-11",
        channel: "watch",
        mode: "replay",
        validity: "historical",
        outcome: "selected",
        universeCount: 500,
        rankedCount: 498,
        selectedCount: 1,
        excludedCount: 2,
        dataQuality: { status: "passed", validInputCount: 498 },
        evidenceStatus: "verified",
        targets: [{ instrumentId: "CN:000001", symbol: "000001.SZ", name: "PingAn", rank: 1, previousRank: 5, rankChange: 4, score: -2.15, rawVolatility: 0.014, industry: "Finance", watchStatus: "entered" }],
        ranking: [{ instrumentId: "CN:000001", symbol: "000001.SZ", name: "PingAn", rank: 1, score: -2.15 }],
        exclusions: [{ instrumentId: "CN:300001", symbol: "300001.SZ", name: "TELD", coverageClass: "insufficient_history", exclusionCode: "new_listing", reason: "Under 60 days" }],
        diff: {
          first: false,
          comparisonState: "compared",
          previousSessionDate: "2026-12-10",
          exitedDetails: [{ instrumentId: "CN:600036", symbol: "600036.SH", name: "CMB", previousRank: 19, currentRank: 28, rankChange: -9, exitReason: "dropped_below_top_n" }],
          topListDelta: [{ instrumentId: "CN:000001", status: "entered", previousRank: 5, currentRank: 1, rankChange: 4 }],
        },
      },
    };
    const watchHtml = renderToStaticMarkup(createElement(SnapshotBoard, {
      snapshot: watchSnap, recipe: sampleRecipe, channel: "watch", splitWidth: 360, onSplitWidth: () => {}, narrow: false,
    }));
    expect(watchHtml).toContain("000001.SZ");
    expect(watchHtml).toContain("+4");
    expect(watchHtml).toContain("600036.SH");
    expect(watchHtml).toContain("Historical replay");
    expect(watchHtml).toContain("300001.SZ");

    const decisionSnap: Snapshot = {
      snapshotId: "snap-d1",
      revisionNo: 1,
      payload: {
        sessionDate: "2026-12-01",
        channel: "decision",
        mode: "replay",
        validity: "historical",
        outcome: "decided",
        decisionAt: "2026-12-01T15:00:00+08:00",
        targetCashWeight: 0.05,
        targets: [{ instrumentId: "CN:000001", symbol: "000001.SZ", rank: 1, score: -2.0, weight: 0.0475, direction: "long" }],
        ranking: [{ instrumentId: "CN:000001", symbol: "000001.SZ", name: "PingAn", rank: 1, score: -2.0, weight: 0.0475, selected: true }],
      },
    };
    const decisionHtml = renderToStaticMarkup(createElement(SnapshotBoard, {
      snapshot: decisionSnap, recipe: sampleRecipe, channel: "decision", splitWidth: 360, onSplitWidth: () => {}, narrow: false,
    }));
    expect(decisionHtml).toContain("4.75%");
    expect(decisionHtml).toContain("5.00%");
    expect(decisionHtml).toContain("Original strategy decision channel");

    const simSnap: Snapshot = {
      snapshotId: "snap-s1",
      revisionNo: 1,
      payload: {
        sessionDate: "2026-12-01",
        channel: "simulation",
        mode: "replay",
        validity: "historical",
        outcome: "updated",
        simulation: {
          ordersCount: 1,
          orders: [{ name: "000001.SZ", side: "buy", qty: 1000, filled: 1000, price: 11.2, status: "filled" }],
          unfilled: [],
          actualWeights: { "000001.SZ": 0.0472 },
        },
        events: [{ eventKey: "ev-1", kind: "order", tsMs: 1_700_000_000_000 }],
      },
    };
    const simHtml = renderToStaticMarkup(createElement(SnapshotBoard, {
      snapshot: simSnap, recipe: sampleRecipe, channel: "simulation", splitWidth: 360, onSplitWidth: () => {}, narrow: true,
    }));
    expect(simHtml).toContain("000001.SZ");
    expect(simHtml).toContain("Simulated execution ledger");
  });

  it("supports the CSI 800 minimum-variance recipe labels, weights, rationale and summary strip", () => {
    const minvRecipe: Recipe = {
      ...sampleRecipe,
      recipeId: "csi800-minv-daily-v1",
      recipeVersion: "1.0.0",
      displayName: "中证800最小方差（日频滚动 · Top 20 / 95%组合）",
      strategyName: "中证800最小方差（日频滚动）",
      universe: { indexSymbol: "000906.SH", expectedConstituentCount: 800 },
      factor: {
        kind: "min_variance_weights",
        formula: "MinVariance(LedoitWolf, Ret($close, 1), 252; budget=0.95, cap=0.05)",
        lookbackWindow: 252,
        adjustment: "split_dividend",
      },
      preprocessing: { neutralize: "none", scale: "none", extremes: "none" },
      ranking: { topN: 20, direction: "desc" },
    };
    expect(poolLabel("000906.SH")).toBe("CSI 800");
    expect(templateName("csi800-minv-daily-v1")).toBe("CSI 800 minimum variance");
    expect(metricColumnLabel(minvRecipe)).toBe("Target weight");
    expect(actualMetrics(minvRecipe, { instrumentId: "CN:000333", rank: 1, weight: 0.05 })).toEqual([
      { label: "目标权重", value: "5.00%", raw: 0.05 },
    ]);
    const rationale = strategyRationaleText(minvRecipe);
    expect(rationale).toContain("中证800");
    expect(rationale).toContain("95.0%");
    expect(rationale).toContain("7.44%");
    const customPool = strategyRationaleText({
      ...minvRecipe, universe: { indexSymbol: "000300.SH", expectedConstituentCount: 300 },
    });
    expect(customPool).toContain("沪深300");
    expect(customPool).not.toContain("中证800");

    const minvSnap: Snapshot = {
      snapshotId: "snap-minv",
      revisionNo: 1,
      payload: {
        sessionDate: "2026-12-10",
        channel: "watch",
        mode: "replay",
        validity: "historical",
        outcome: "selected",
        universeCount: 800,
        rankedCount: 78,
        selectedCount: 20,
        excludedCount: 722,
        preprocessingStats: {
          targetWeightSum: 0.95,
          cashWeight: 0.05,
          nonZeroCount: 78,
          top20WeightSum: 0.5938824801864181,
        },
        dataQuality: { status: "passed", validInputCount: 800 },
        evidenceStatus: "verified",
        targets: [{ instrumentId: "CN:000333", symbol: "000333.SZ", name: "Midea", rank: 1, score: 0.05, weight: 0.05, selected: true }],
        ranking: [{ instrumentId: "CN:000333", symbol: "000333.SZ", name: "Midea", rank: 1, score: 0.05, weight: 0.05, rawValue: 0.05, selected: true }],
      },
    };
    const minvHtml = renderToStaticMarkup(createElement(SnapshotBoard, {
      snapshot: minvSnap, recipe: minvRecipe, channel: "watch", splitWidth: 360, onSplitWidth: () => {}, narrow: false,
    }));
    expect(minvHtml).toContain("Target weight");
    expect(minvHtml).toContain("5.00%");
    expect(minvHtml).toContain("Target invested weight 95.0%");
    expect(minvHtml).toContain("cash 5.0%");
    expect(minvHtml).toContain("portfolio holdings 78");
    expect(minvHtml).toContain("Top 20 total weight 59.4%");
    expect(minvHtml).toContain("not directly attributable to this daily list");
  });

  it("TodayView surfaces blocked runs with blockingCodes and missingSymbols and empty guidance when no snapshot exists", () => {
    const emptyDashboard: Dashboard = {
      today: "2026-12-14",
      now: "2026-12-14T16:00:00+08:00",
      recipes: [sampleRecipe],
      bindings: [],
      history: [],
      jobs: [{
        id: "j-block",
        bindingId: "bind-watch-1",
        revision: 1,
        mode: "replay",
        sessionDate: "2026-12-14",
        state: "blocked",
        stage: "readiness",
        createdAtMs: 1_700_000_000_000,
        finishedAtMs: 1_700_000_001_000,
        cancellable: false,
        result: { blockingCodes: ["coverage_unexplained"], missingSymbols: ["000905.SH", "600519.SH"] },
      }],
      continuous: { status: "blocked", blockingCodes: ["capability_missing"], reasons: [] },
      notifications: false,
    };

    const html = renderToStaticMarkup(createElement(TodayView, {
      dashboard: emptyDashboard,
      recipeId: sampleRecipe.recipeId,
      onSelectRecipe: () => {},
      channel: "watch",
      onSelectChannel: () => {},
      selectedSnapshotId: null,
      onSelectSnapshot: () => {},
      snapshot: null,
      snapshotLoading: false,
      snapshotError: null,
      onRetrySnapshot: () => {},
      onStartRun: async () => {},
      onCancelJob: async () => {},
      onToggleBinding: async () => {},
      actionBusy: false,
      splitWidth: 360,
      onSplitWidth: () => {},
      narrow: false,
      onLookupInstrument: () => {},
      onOpenManage: () => {},
    }));
    expect(html).toContain("coverage_unexplained");
    expect(html).toContain("600519.SH");
    expect(html).toContain("Run historical replay");
  });

  it("TodayView shows the blocking reason message when a blocked run has no missing symbols", () => {
    const wholePoolMissing: Dashboard = {
      today: "2026-12-14",
      now: "2026-12-14T21:40:00+08:00",
      recipes: [sampleRecipe],
      bindings: [],
      history: [],
      jobs: [{
        id: "j-block-empty",
        bindingId: "bind-watch-1",
        revision: 1,
        mode: "forward",
        sessionDate: "2026-12-14",
        state: "blocked",
        stage: "readiness",
        createdAtMs: 1_700_000_000_000,
        finishedAtMs: 1_700_000_001_000,
        cancellable: false,
        result: {
          blockingCodes: ["coverage_unexplained"],
          missingSymbols: [],
          message: "时点有效成分数（0）与配方预期成分数（500）不一致；观测日 2026-12-14 缺少有效的指数成分股历史记录",
        },
      }],
      continuous: { status: "blocked", blockingCodes: [], reasons: [] },
      notifications: false,
    };

    const html = renderToStaticMarkup(createElement(TodayView, {
      dashboard: wholePoolMissing,
      recipeId: sampleRecipe.recipeId,
      onSelectRecipe: () => {},
      channel: "watch",
      onSelectChannel: () => {},
      selectedSnapshotId: null,
      onSelectSnapshot: () => {},
      snapshot: null,
      snapshotLoading: false,
      snapshotError: null,
      onRetrySnapshot: () => {},
      onStartRun: async () => {},
      onCancelJob: async () => {},
      onToggleBinding: async () => {},
      actionBusy: false,
      splitWidth: 360,
      onSplitWidth: () => {},
      narrow: false,
      onLookupInstrument: () => {},
      onOpenManage: () => {},
    }));
    expect(html).toContain("coverage_unexplained");
    // The human-readable blocking reason must be visible even without per-symbol missing entries
    expect(html).toContain("时点有效成分数（0）与配方预期成分数（500）不一致");
    expect(html).toContain("观测日 2026-12-14 缺少有效的指数成分股历史记录");
    expect(html).not.toContain("Missing symbols");
    expect(html).toContain("Data gate blocked");
  });

  it("ManageView shows the blocking reason message for a blocked job with no missing symbols", () => {
    const dashboard: Dashboard = {
      today: "2026-12-14",
      now: "2026-12-14T21:40:00+08:00",
      recipes: [sampleRecipe],
      bindings: [],
      history: [],
      jobs: [{
        id: "j-block-empty",
        bindingId: "bind-watch-1",
        revision: 1,
        mode: "forward",
        sessionDate: "2026-12-14",
        state: "blocked",
        stage: "readiness",
        createdAtMs: 1_700_000_000_000,
        finishedAtMs: 1_700_000_001_000,
        cancellable: false,
        result: {
          blockingCodes: ["coverage_unexplained"],
          missingSymbols: [],
          message: "时点有效成分数（0）与配方预期成分数（500）不一致",
        },
      }],
      continuous: { status: "blocked", blockingCodes: [], reasons: [] },
      notifications: false,
    };
    const stubCtx = { routes: { fetch: async () => ({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ items: [] }) }) } } as unknown as ModuleContext;

    const html = renderToStaticMarkup(createElement(ManageView, {
      ctx: stubCtx,
      dashboard,
      actionBusy: false,
      onToggleBinding: async () => {},
      onStartRun: async () => {},
      onCancelJob: async () => {},
      onSetNotifications: async () => {},
      onRefreshDashboard: async () => {},
      onOpenSnapshotId: () => {},
    }));
    expect(html).toContain("coverage_unexplained");
    expect(html).toContain("时点有效成分数（0）与配方预期成分数（500）不一致");
    expect(html).not.toContain("Blocked by data gate");
    // Jobs queue now names the strategy and offers an actionable next step for data-gate blocks.
    expect(html).toContain("CSI 500 · Low vol");
    expect(html).toContain("go to the Market module");
    expect(html).toContain("Advanced / system diagnostics");
  });

  it("TodayView hides empty decision/simulation channels for a strategy without imported history and shows compact strategy guidance", () => {
    const recipeNoHistory: Recipe = { ...sampleRecipe, recipeId: "csi300-lowvol-v1", historyBindingId: null, derivedFrom: {} };
    const dashboard: Dashboard = {
      today: "2026-12-14",
      suggestedReplayDate: "2026-12-10",
      now: "2026-12-14T16:00:00+08:00",
      recipes: [recipeNoHistory],
      bindings: [{
        bindingId: "bind-watch-1", activation: "disabled", currentRevision: 1, activeRevision: null, verified: false,
        recipeId: "csi300-lowvol-v1", baselineRunId: "run-baseline-300",
      }],
      history: [sampleSummary({
        snapshotId: "snap-8", bindingId: "bind-history-8", channel: "decision", mode: "replay", validity: "historical",
      })],
      jobs: [],
      continuous: { status: "blocked", blockingCodes: [], reasons: [] },
      notifications: false,
    };
    const html = renderToStaticMarkup(createElement(TodayView, {
      dashboard,
      recipeId: recipeNoHistory.recipeId,
      onSelectRecipe: () => {},
      channel: "watch",
      onSelectChannel: () => {},
      selectedSnapshotId: null,
      onSelectSnapshot: () => {},
      snapshot: null,
      snapshotLoading: false,
      snapshotError: null,
      onRetrySnapshot: () => {},
      onStartRun: async () => {},
      onCancelJob: async () => {},
      onToggleBinding: async () => {},
      actionBusy: false,
      splitWidth: 360,
      onSplitWidth: () => {},
      narrow: false,
      onLookupInstrument: () => {},
      onOpenManage: () => {},
    }));
    expect(html).toContain("CSI 300 · Low vol");
    expect(html).not.toContain("Strategy decision");
    expect(html).not.toContain("Simulated execution");
    expect(html).not.toContain("#8 CSI 500 Low Volatility Daily Watch");
    expect(html).toContain("Run a historical replay on 2026-12-10 to verify this strategy");
    expect(html).toContain("Suggested date: 2026-12-10");
  });
});
