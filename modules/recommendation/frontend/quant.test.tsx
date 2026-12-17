import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { recommendationApi } from "./api";
import { ManageView, QuantSignalChoices } from "./ManageView";
import type { Dashboard, QuantSignal, Recipe } from "./model";

const signals: QuantSignal[] = [
  {
    objectId: "sig_1", name: "Momentum 20", mode: "formula", version: 3, projectDigest: "a".repeat(64),
    universe: "000905.SH", calendarId: "XSHG", timezone: "Asia/Shanghai",
    boundRecipeId: "quant-1", hasUpdate: true,
  },
  {
    objectId: "sig_2", name: "My Python Alpha", mode: "code", version: 1, projectDigest: "b".repeat(64),
    universe: ["600000.SH", "000001.SZ"], calendarId: "XSHG", timezone: "Asia/Shanghai",
    boundRecipeId: null, hasUpdate: false,
  },
  {
    objectId: "sig_3", name: "Combo", mode: "multi_factor", version: 2, projectDigest: "c".repeat(64),
    universe: "000300.SH", calendarId: "XSHG", timezone: "Asia/Shanghai",
  },
  {
    objectId: "sig_4", name: "LightGBM", mode: "tabular_ml", version: 5, projectDigest: "d".repeat(64),
    universe: "000300.SH", calendarId: "XSHG", timezone: "Asia/Shanghai",
  },
];

const quantRecipe = (over: Partial<Recipe> = {}): Recipe => ({
  recipeId: "quant-1",
  recipeVersion: "1.0.0",
  recipeDigest: "digest",
  displayName: "我的 Quant 动量 · Quant 信号 (quant-1)",
  strategyName: "我的 Quant 动量",
  bindingId: "bind-quant-1",
  historyBindingId: null,
  market: "CN",
  timezone: "Asia/Shanghai",
  calendarId: "XSHG",
  universe: { indexSymbol: "000905.SH" },
  factor: { kind: "quant_signal", formula: "CSRank($close)", lookbackWindow: 420, adjustment: "split_dividend" },
  preprocessing: { neutralize: "none", scale: "zscore", extremes: "mad3" },
  ranking: { topN: 5, direction: "desc" },
  derivedFrom: {},
  derivedChanges: [],
  originalOnlyOmitted: [],
  sourceKind: "quant_signal",
  quant: {
    objectId: "sig_1", objectName: "Momentum 20", mode: "formula", version: 1,
    projectDigest: "a".repeat(64), settingsDigest: "e".repeat(64), lookbackDays: 420,
  },
  hasUpdate: true,
  ...over,
});

describe("Quant signal picker and version sync UI", () => {
  it("renders the available Quant signals with type badges, universe and version", () => {
    const html = renderToStaticMarkup(createElement(QuantSignalChoices, {
      signals, selectedId: "sig_1", onSelect: () => {},
    }));
    expect(html).toContain("Momentum 20");
    expect(html).toContain("Formula");
    expect(html).toContain("Python code");
    expect(html).toContain("Multi-factor");
    expect(html).toContain("Tabular ML");
    expect(html).toContain("CSI 500");
    expect(html).toContain("600000.SH, 000001.SZ");
    expect(html).toContain("Version 3");
    expect(html).toContain("Version 5");
    expect(html).toContain("aria-selected=\"true\"");
  });

  it("renders a clear empty state when Quant has no signals yet", () => {
    const html = renderToStaticMarkup(createElement(QuantSignalChoices, { signals: [] }));
    expect(html).toContain("No Quant signals in this workspace yet. Create a signal in Quant first.");
  });

  it("shows the Quant source, frozen version and sync action with the newer-version hint", () => {
    const dashboard: Dashboard = {
      today: "2026-12-17", now: "2026-12-17T16:00:00+08:00",
      recipes: [quantRecipe()],
      bindings: [{
        bindingId: "bind-quant-1", activation: "disabled", currentRevision: 1, activeRevision: null,
        verified: false, recipeId: "quant-1", baselineRunId: "quant:sig_1:v1",
      }],
      history: [], jobs: [], continuous: { status: "ok", blockingCodes: [], reasons: [] }, notifications: false,
      quantSignals: signals,
    };
    const html = renderToStaticMarkup(createElement(ManageView, {
      ctx: {} as ModuleContext,
      dashboard,
      actionBusy: false,
      onToggleBinding: async () => {},
      onStartRun: async () => {},
      onCancelJob: async () => {},
      onSetNotifications: async () => {},
      onRefreshDashboard: async () => {},
      onOpenSnapshotId: () => {},
    }));
    expect(html).toContain("Add strategy from Quant");
    expect(html).toContain("Source: Quant (Formula) v1");
    expect(html).toContain("A newer Quant version is available");
    expect(html).toContain("Sync latest version");
  });

  it("sends the expected create-from-Quant, preview and sync HTTP requests", async () => {
    const calls: { url: string; method: string; body?: string }[] = [];
    const ctx = {
      routes: {
        fetch: async (url: string, init?: { method?: string; body?: string }) => {
          calls.push({ url, method: init?.method ?? "GET", body: init?.body });
          return {
            ok: true,
            headers: { get: () => "application/json" },
            json: async () => ({ recipeId: "quant-1", status: "ready", items: [] }),
          };
        },
      },
    } as unknown as ModuleContext;
    const api = recommendationApi(ctx);
    await api.createFromQuant({ quantObjectId: "sig_1", name: "我的策略", topN: 5, direction: "desc" });
    expect(calls[0]).toEqual({
      url: "/recipes/from-quant",
      method: "POST",
      body: JSON.stringify({ quantObjectId: "sig_1", name: "我的策略", topN: 5, direction: "desc" }),
    });
    await api.previewQuant({ quantObjectId: "sig_1", name: "我的策略", topN: 5, direction: "asc", sessionDate: "2026-12-16" });
    expect(calls[1].url).toBe("/recipes/preview");
    expect(calls[1].method).toBe("POST");
    expect(JSON.parse(calls[1].body ?? "{}")).toMatchObject({ quantObjectId: "sig_1", topN: 5, direction: "asc" });
    await api.syncQuant("quant-1");
    expect(calls[2]).toEqual({ url: "/recipes/quant-1/sync-quant", method: "POST", body: "{}" });
    await api.quantSignals();
    expect(calls[3]).toEqual({ url: "/quant/signals", method: "GET", body: undefined });
  });
});
