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

  it("provides a human selection reason per factor kind", () => {
    expect(selectionReason(baseRecipe(), { instrumentId: "a", rank: 3 })).toContain("波动率较低");
    expect(selectionReason(baseRecipe({
      factor: { kind: "momentum_skip", formula: "Ref", lookbackWindow: 250, adjustment: "split_dividend", skipBars: 20 },
      ranking: { topN: 15, direction: "desc" },
    }), { instrumentId: "a", rank: 2 })).toContain("动量居前");
  });
});

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SnapshotBoard } from "./SnapshotBoard";
import type { Snapshot } from "./model";

describe("tentative list surface", () => {
  it("shows 暂定 banner text, missing stocks and keeps missing stock out of exits", () => {
    const ranking = rankingOf(20).map((row, i) => ({ ...row, matchScore: Math.round((100 * (20 - i - 1)) / 19 * 10) / 10 }));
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
      narrow: false, summary: undefined,
    }));
    expect(html).toContain("Tentative · 499/500 data complete · missing 1 · next backfill");
    expect(html).toContain("600999.SH");
    expect(html).toContain("Daily bars/Share capital");
    expect(html).toContain("Match score");
    expect(html).toContain("Why selected");
    expect(html).toContain("Actual metric");
    expect(html).toContain("Tentative list: missing stocks are not reported as exits.");
    expect(html).toContain("Match score only reflects");
  });
});

import { bestSnapshot, isLiveSnapshot, type Summary } from "./model";

describe("realtime snapshot classification", () => {
  const summary = (over: Partial<Summary>): Summary => ({
    snapshotId: "s", bindingId: "b", bindingRevision: 1, revisionNo: 1, market: "CN",
    sessionDate: "2026-12-14", channel: "watch", mode: "forward", outcome: "selected",
    validity: "current", isLatest: true, publishedAtMs: 1, ...over,
  });
  it("does not label historical backfill or tentative snapshots as live", () => {
    expect(isLiveSnapshot(summary({ realtime: true }))).toBe(true);
    expect(isLiveSnapshot(summary({ realtime: false }))).toBe(false);
    expect(isLiveSnapshot(summary({ realtime: true, tentative: true }))).toBe(false);
  });
  it("bestSnapshot prefers a realtime complete current list before historical revision/tentative fallbacks", () => {
    const revised = summary({ snapshotId: "rev", realtime: false, revisionKind: "data_revision" });
    const live = summary({ snapshotId: "live", sessionDate: "2026-12-13", realtime: true });
    expect(bestSnapshot([revised, live])?.snapshotId).toBe("live");
    expect(bestSnapshot([revised])?.snapshotId).toBe("rev");
    const tent = summary({ snapshotId: "tent", tentative: true, realtime: true });
    expect(bestSnapshot([tent])?.snapshotId).toBe("tent");
  });
});
