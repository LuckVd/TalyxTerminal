import { ContractError, failure, type ModuleContext } from "@talyx/sdk";
import type { Binding, Dashboard, Job, Mode, Snapshot, Source } from "./model";

type RouteMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

export const at = (parts: TemplateStringsArray, ...values: string[]) =>
  String.raw({ raw: parts }, ...values.map(encodeURIComponent));

export class RecommendationApiError extends Error {
  readonly code: string;
  readonly status: number;
  readonly traceId?: string;

  constructor(code: string, message: string, status: number, traceId?: string) {
    super(message);
    this.code = code;
    this.status = status;
    this.traceId = traceId;
  }
}

const PERMISSION_CODES = new Set([
  "forbidden",
  "unauthorized",
  "permission_denied",
  "workspace_required",
  "ownership_refused",
  "workspace_ownership_refused",
  "access_denied",
]);

export function isPermissionError(error: unknown): boolean {
  if (error instanceof RecommendationApiError) {
    return error.status === 401 || error.status === 403 || PERMISSION_CODES.has(error.code);
  }
  if (error instanceof ContractError) {
    return PERMISSION_CODES.has(error.code);
  }
  return false;
}

export function errorInfo(error: unknown): { code: string; message: string; traceId?: string; permission: boolean } {
  if (error instanceof RecommendationApiError) {
    return { code: error.code, message: error.message, traceId: error.traceId, permission: isPermissionError(error) };
  }
  if (error instanceof ContractError) {
    return { code: error.code, message: error.message, traceId: error.value.requestId, permission: isPermissionError(error) };
  }
  if (error instanceof Error) {
    return { code: "error", message: error.message, permission: false };
  }
  return { code: "error", message: String(error), permission: false };
}

export async function route<T>(ctx: ModuleContext, method: RouteMethod, path: string, input?: object): Promise<T> {
  const query = method === "GET" && input
    ? new URLSearchParams(
      Object.entries(input)
        .filter(([, value]) => value !== undefined && value !== null && value !== "")
        .map(([key, value]) => [key, String(value)]),
    ).toString()
    : "";
  const url = query ? `${path}?${query}` : path;
  const response = await ctx.routes.fetch(
    url,
    method === "GET" || input === undefined
      ? { method }
      : { method, headers: { "content-type": "application/json" }, body: JSON.stringify(input) },
  );
  const contentType = response.headers?.get?.("content-type") ?? "";
  if (!response.ok && !contentType.includes("json")) {
    const reason = await response.text();
    const code = response.status === 401 ? "unauthorized" : response.status === 403 ? "forbidden" : "handler_error";
    throw new RecommendationApiError(code, reason.trim() || response.statusText || `${method} ${path}`, response.status);
  }
  const value = await response.json();
  if (response.ok) return value as T;
  if (value?.error && typeof value.error === "object") {
    const code = typeof value.error.code === "string" ? value.error.code : "handler_error";
    const message = typeof value.error.message === "string" && value.error.message ? value.error.message : code;
    const traceId = typeof value.error.traceId === "string" ? value.error.traceId : undefined;
    throw new RecommendationApiError(code, message, response.status, traceId);
  }
  const detail = Array.isArray(value?.detail)
    ? value.detail.map((item: { loc: (string | number)[]; msg: string }) => `${item.loc.slice(1).join("/")}: ${item.msg}`).join("; ")
    : value?.detail;
  if (response.status === 401 || response.status === 403) {
    throw new RecommendationApiError(response.status === 401 ? "unauthorized" : "forbidden", String(detail ?? response.status), response.status);
  }
  throw failure(response.status === 422 ? "invalid_input" : "handler_error", `${method} ${path}: ${detail ?? response.status}`);
}

export const recommendationApi = (ctx: ModuleContext) => ({
  dashboard: () => route<Dashboard>(ctx, "GET", "/dashboard"),
  snapshot: (snapshotId: string) => route<Snapshot>(ctx, "GET", at`/snapshots/${snapshotId}`),
  startRun: (input: { recipeId: string; mode: "replay" | "forward"; sessionDate?: string; autoDate?: boolean; revision?: number; requestId: string }) =>
    route<Job>(ctx, "POST", "/runs", input),
  recipes: () => route<{ templates: import("./model").Template[]; items: import("./model").Recipe[] }>(ctx, "GET", "/recipes"),
  createRecipe: (input: { templateId: string; name: string; overrides: Record<string, unknown> }) =>
    route<import("./model").Recipe>(ctx, "POST", "/recipes", input),
  updateRecipe: (recipeId: string, input: { name: string; overrides: Record<string, unknown> }) =>
    route<import("./model").Recipe>(ctx, "PUT", at`/recipes/${recipeId}`, input),
  copyRecipe: (recipeId: string, input: { name?: string; overrides?: Record<string, unknown> }) =>
    route<import("./model").Recipe>(ctx, "POST", at`/recipes/${recipeId}/copy`, input),
  recipeTarget: (recipeId: string) =>
    route<{ recipeId: string; sessionDate?: string | null; status?: string; realtime?: boolean; closeAt?: string | null; validUntil?: string | null }>(ctx, "GET", at`/recipes/${recipeId}/target`),
  previewRecipe: (input: { templateId?: string; recipeId?: string; name?: string; overrides: Record<string, unknown>; sessionDate?: string }) =>
    route<{ status: string; sessionDate?: string | null; payload?: import("./model").Payload | null; message?: string; blockingCodes?: string[]; missingStocks?: import("./model").MissingStock[]; tentative?: boolean; completeCount?: number }>(ctx, "POST", "/recipes/preview", input),
  cancelRun: (jobId: string) => route<Job>(ctx, "POST", at`/runs/${jobId}/cancel`, {}),
  enableBinding: (bindingId: string, revision: number) => route<Binding>(ctx, "POST", at`/bindings/${bindingId}/enable`, { revision }),
  pauseBinding: (bindingId: string, revision: number) => route<Binding>(ctx, "POST", at`/bindings/${bindingId}/pause`, { revision }),
  sources: () => route<{ items: Source[] }>(ctx, "GET", "/sources"),
  inspectSource: (input: { objectId: string; runId: string }) => route<Source>(ctx, "POST", "/inspect", input),
  importSource: (input: { objectId: string; runId: string; requestId: string }) => route<Job>(ctx, "POST", "/import", input),
  quantSignals: () => route<{ items: import("./model").QuantSignal[]; total: number }>(ctx, "GET", "/quant/signals"),
  createFromQuant: (input: { quantObjectId: string; name: string; topN: number; direction: "desc" | "asc" }) =>
    route<import("./model").Recipe>(ctx, "POST", "/recipes/from-quant", input),
  previewQuant: (input: { quantObjectId?: string; recipeId?: string; name?: string; topN?: number; direction?: "desc" | "asc"; sessionDate?: string }) =>
    route<{ status: string; sessionDate?: string | null; payload?: import("./model").Payload | null; message?: string; blockingCodes?: string[]; missingStocks?: import("./model").MissingStock[]; tentative?: boolean; completeCount?: number }>(ctx, "POST", "/recipes/preview", input),
  syncQuant: (recipeId: string) =>
    route<import("./model").Recipe & { bindingRevision?: number; previousRevision?: number }>(ctx, "POST", at`/recipes/${recipeId}/sync-quant`, {}),
  setNotifications: (enabled: boolean) => route<{ notifications: boolean }>(ctx, "POST", "/notifications", { enabled }),
  resonance: (params: { sessionDate: string; market?: string; channel?: "watch" | "decision"; mode?: Mode }) =>
    route<unknown>(ctx, "GET", "/resonance", { market: "CN", channel: "watch", mode: "forward", ...params }),
  instrumentHistory: (instrumentId: string, params: { dateFrom: string; dateTo: string; channel?: "watch" | "decision"; mode?: Mode; market?: string }) =>
    route<unknown>(ctx, "GET", at`/instruments/${instrumentId}/history`, { channel: "watch", mode: "forward", ...params }),
});
