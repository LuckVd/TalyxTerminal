export type Channel = "watch" | "decision" | "simulation";
export type Mode = "forward" | "replay" | "backfill";

export type Recipe = {
  recipeId: string;
  recipeVersion: string;
  recipeDigest: string;
  displayName: string;
  strategyName: string;
  bindingId: string;
  historyBindingId: string | null;
  market: string;
  timezone: string;
  calendarId: string;
  universe: { indexSymbol?: string; expectedConstituentCount?: number };
  factor: { kind: string; formula: string; lookbackWindow: number; adjustment: string };
  preprocessing: { neutralize: string; scale: string; extremes: string };
  ranking: { topN: number; direction: string };
  derivedFrom: { originalFormula?: string; baselineRunId?: string; originalCadence?: string; strategyObjectId?: string };
  derivedChanges: Record<string, string>[];
  originalOnlyOmitted: Record<string, string>[];
};

export type Binding = {
  bindingId: string;
  activation: string;
  currentRevision: number;
  activeRevision: number | null;
  verified: boolean;
  recipeId: string | null;
  baselineRunId: string;
  name?: string | null;
};

export type Summary = {
  snapshotId: string;
  bindingId: string;
  bindingName?: string | null;
  bindingRevision: number;
  revisionNo: number;
  market: string;
  sessionDate: string;
  channel: Channel;
  mode: Mode;
  outcome: string;
  validity: string;
  isLatest: boolean;
  publishedAtMs: number;
  sourceRunId?: string | null;
  targetCounts?: number | null;
  eventCounts?: number | null;
  rankingCount?: number | null;
};

export type Job = {
  id: string;
  bindingId: string;
  revision: number;
  mode: "replay" | "forward" | "import";
  sessionDate: string;
  state: "queued" | "running" | "succeeded" | "blocked" | "failed" | "cancelled";
  stage: string;
  createdAtMs: number;
  finishedAtMs: number | null;
  cancellable: boolean;
  result?: {
    snapshotId?: string;
    blockingCodes?: string[];
    blockingReasons?: { code?: string; message?: string }[];
    missingSymbols?: string[];
    reused?: boolean;
    decisionCount?: number;
    simulationCount?: number;
    bindingId?: string;
    outcome?: string;
    sessionDate?: string;
    errorCode?: string;
    code?: string;
    message?: string;
    error?: string;
  } | null;
};

export type Notice = {
  id: string;
  bindingId: string;
  sessionDate: string;
  kind: "published" | "blocked" | "recovered";
  createdAtMs: number;
  snapshotId?: string;
  blockingCodes?: string[];
};

export type ContinuousReason = {
  requirement?: string;
  code: string;
  message: string;
  nextStep?: string;
  evidence?: string;
};

export type Dashboard = {
  today: string;
  suggestedReplayDate?: string;
  now: string;
  recipes: Recipe[];
  bindings: Binding[];
  history: Summary[];
  jobs: Job[];
  continuous: {
    status: string;
    blockingCodes: string[];
    reasons: (string | ContinuousReason)[];
  };
  notifications: boolean;
  notices?: Notice[];
};

export type Source = {
  objectId: string;
  runId: string;
  name: string;
  profile: string;
  bindingId: string;
  capability: string;
  channels: string[];
  reason?: string;
  verified?: boolean;
  totals?: Record<string, unknown>;
};

export type Stock = {
  instrumentId: string;
  symbol?: string;
  name?: string;
  nativeInstrument?: string;
  rank?: number | null;
  previousRank?: number | null;
  rankChange?: number | null;
  previousScore?: number | null;
  score?: number | null;
  weight?: number | null;
  direction?: string | null;
  selected?: boolean;
  watchStatus?: string;
  rawVolatility?: number | null;
  rawValue?: number | null;
  rawClose?: number | null;
  adjustedClose?: number | null;
  industry?: string | null;
  marketCap?: number | null;
  reason?: string;
  exitReason?: string;
  exclusionCode?: string;
  coverageClass?: string;
  evidence?: unknown;
};

export type Order = {
  name: string;
  side: string;
  qty: number | null;
  filled: number | null;
  price: number | null;
  status: string;
  reason?: string | null;
};

export type SnapshotEvent = {
  eventKey?: string;
  kind: string;
  tsMs: number;
  payload?: Record<string, unknown>;
};

export type DataQuality = {
  status: string;
  universeCount?: number;
  validInputCount?: number;
  excludedExplainableCount?: number;
  unknownMissingCount?: number;
  invalidCount?: number;
  barCoveredCount?: number;
  blockingCodes?: string[];
};

export type Payload = {
  sessionDate?: string;
  channel?: Channel;
  mode?: Mode;
  validity?: string;
  outcome?: string;
  strategyName?: string;
  targets?: Stock[];
  ranking?: Stock[];
  exclusions?: Stock[];
  universeCount?: number;
  rankedCount?: number;
  selectedCount?: number;
  excludedCount?: number;
  targetCashWeight?: number | null;
  cashSource?: string | null;
  explicitZeroTargetSymbols?: string[];
  decisionId?: string | null;
  decisionAt?: string | null;
  sourceRunId?: string | null;
  dataCutoffAt?: string | null;
  dataThrough?: string | null;
  observedAt?: string | null;
  recipeId?: string;
  recipeVersion?: string;
  recipeDigest?: string;
  evidenceStatus?: string;
  historyGap?: boolean;
  dataQuality?: DataQuality;
  diff?: {
    first: boolean;
    comparisonState: string;
    previousSessionDate?: string | null;
    previousSnapshotId?: string | null;
    historyGap?: boolean;
    gapTradingDays?: string[];
    entered?: string[];
    retained?: string[];
    exited?: string[];
    enteredCount?: number;
    exitedCount?: number;
    retainedCount?: number;
    rankChanges?: Record<string, number | null>;
    exitedDetails?: (Stock & { currentRank?: number | null; currentScore?: number | null })[];
    topListDelta?: (Stock & { currentRank?: number | null; status: string })[];
  };
  simulation?: {
    ordersCount?: number;
    orderStatusCounts?: Record<string, number>;
    orders: Order[];
    unfilled: { name?: string; symbol?: string; reason?: string }[];
    actualWeights: Record<string, number>;
    executionTimes?: { orderAt?: string; fillAt?: string; evidence?: string };
    explicitZeroTargetSymbols?: string[];
  };
  events?: SnapshotEvent[];
  reasonCodes?: string[];
  coverage?: Record<string, unknown>;
};

export type Snapshot = {
  snapshotId: string;
  revisionNo: number;
  publishedAtMs?: number;
  validity?: string;
  manifestId?: string;
  contentDigest?: string;
  payload: Payload;
};

export type PickFilter = "selected" | "entered" | "exited" | "retained" | "ranking" | "excluded";
export type SortKey = "rank" | "previousRank" | "rankChange" | "score" | "weight" | "symbol";

export const isBusy = (job: Job) => job.state === "queued" || job.state === "running";
export const isFailure = (job: Job) => job.state === "blocked" || job.state === "failed";

export function isLiveSnapshot(item?: { mode?: string; validity?: string } | null): boolean {
  return Boolean(item && item.mode === "forward" && item.validity === "current");
}

export function sortSummariesNewest(history: Summary[]): Summary[] {
  return [...history].sort((a, b) =>
    b.sessionDate.localeCompare(a.sessionDate)
    || (b.publishedAtMs - a.publishedAtMs)
    || (b.revisionNo - a.revisionNo)
    || b.snapshotId.localeCompare(a.snapshotId),
  );
}

export function bestSnapshot(history: Summary[], mode?: Mode): Summary | undefined {
  const valid = sortSummariesNewest(history).filter(
    row => row.isLatest && row.validity !== "expired" && (!mode || row.mode === mode),
  );
  return valid.find(row => row.mode === "forward" && row.validity === "current")
    ?? valid.find(row => row.mode !== "forward" && row.validity === "historical");
}

export function historyBindingFor(recipe: Recipe | undefined, bindings: Binding[]): string | null {
  if (!recipe) return null;
  if (recipe.historyBindingId) return recipe.historyBindingId;
  const baseline = recipe.derivedFrom.baselineRunId;
  if (baseline) {
    const matched = bindings.find(b => b.baselineRunId === baseline && b.bindingId !== recipe.bindingId);
    if (matched) return matched.bindingId;
  }
  return null;
}

export function recipeHasHistoryBinding(recipe: Recipe | undefined, bindings: Binding[]): boolean {
  return historyBindingFor(recipe, bindings) !== null;
}

export function suggestedReplayDate(dashboard: Pick<Dashboard, "today" | "suggestedReplayDate">): string {
  return dashboard.suggestedReplayDate || dashboard.today;
}

export function channelBindingId(
  recipe: Recipe | undefined,
  channel: Channel,
  bindings: Binding[],
  _history: Summary[],
): string | null {
  if (!recipe) return channel === "watch" ? bindings[0]?.bindingId ?? null : null;
  if (channel === "watch") return recipe.bindingId;
  // Never borrow another strategy's imported history: a recipe without its own imported backtest has no
  // decision or simulation channel to show.
  return historyBindingFor(recipe, bindings);
}

export function resonanceDefaults(history: Summary[], today: string): { mode: "forward" | "replay"; date: string } {
  const sorted = sortSummariesNewest(history);
  // Forward resonance only accepts current live watch snapshots; expired or non-watch forwards would query empty.
  const liveWatch = sorted.find(row => row.channel === "watch" && row.mode === "forward" && row.validity === "current");
  if (liveWatch) return { mode: "forward", date: liveWatch.sessionDate };
  const replayWatch = sorted.find(row => row.channel === "watch" && row.mode === "replay");
  const anyWatch = sorted.find(row => row.channel === "watch");
  return { mode: "replay", date: replayWatch?.sessionDate ?? anyWatch?.sessionDate ?? today };
}

export function channelHistory(history: Summary[], bindingId: string | null, channel: Channel): Summary[] {
  if (!bindingId) return [];
  return sortSummariesNewest(history.filter(row => row.bindingId === bindingId && row.channel === channel && row.isLatest));
}

// A blocked attempt has no snapshot and is never an empty selection or an exit list.
export function latestGap(jobs: Job[], bindingId: string, shown?: Summary) {
  const attempts = jobs
    .filter(job => job.bindingId === bindingId && job.mode !== "import" && job.state !== "cancelled")
    .sort((a, b) => b.createdAtMs - a.createdAtMs);
  return attempts.find(
    (job, index) => isFailure(job)
      && (!shown || job.sessionDate >= shown.sessionDate)
      && !attempts.slice(0, index).some(
        other => other.mode === job.mode && other.sessionDate === job.sessionDate && other.state === "succeeded",
      ),
  );
}

export function isComparableDiff(diff?: Payload["diff"]): boolean {
  if (!diff || diff.first) return false;
  return diff.comparisonState === "compared" || diff.comparisonState === "compared_across_gap";
}

export function lists(payload: Payload): Record<PickFilter, Stock[]> {
  const ranking = payload.ranking ?? [];
  const index = new Map(ranking.map(row => [row.instrumentId, row]));
  const diff = payload.diff;
  const compare = isComparableDiff(diff);
  const deltas = new Map((compare ? diff?.topListDelta ?? [] : []).map(d => [d.instrumentId, d]));
  const rankChanges = compare ? diff?.rankChanges ?? {} : {};

  const selected = (payload.targets ?? []).map(target => {
    const change = deltas.get(target.instrumentId);
    const mapDelta = target.instrumentId in rankChanges ? rankChanges[target.instrumentId] : undefined;
    return {
      ...index.get(target.instrumentId),
      ...target,
      selected: true,
      previousScore: change?.previousScore ?? target.previousScore,
      previousRank: compare ? target.previousRank ?? change?.previousRank ?? null : null,
      rankChange: compare ? target.rankChange ?? change?.rankChange ?? mapDelta ?? null : null,
      watchStatus: compare ? target.watchStatus ?? change?.status : (diff?.first ? "first_observation" : target.watchStatus),
    };
  });

  const exited = (compare ? diff?.exitedDetails ?? [] : []).map(row => {
    const current = index.get(row.instrumentId);
    const currentRank = row.currentRank ?? current?.rank ?? null;
    const prevRank = row.previousRank ?? null;
    const computedChange = row.rankChange !== undefined
      ? row.rankChange
      : (prevRank != null && currentRank != null ? prevRank - currentRank : null);
    return {
      ...current,
      ...row,
      rank: currentRank,
      score: row.currentScore ?? current?.score ?? null,
      rankChange: computedChange,
      selected: false,
      watchStatus: "exited",
    };
  });

  const joined = new Map([...selected, ...exited].map(row => [row.instrumentId, row]));
  return {
    selected,
    exited,
    entered: selected.filter(row => row.watchStatus === "entered"),
    retained: selected.filter(row => row.watchStatus === "retained"),
    excluded: payload.exclusions ?? [],
    ranking: ranking.map(row => joined.get(row.instrumentId) ?? row),
  };
}

export function searchRank(rows: Stock[], query: string, by: SortKey, descending: boolean): Stock[] {
  const term = query.trim().toLowerCase();
  return rows
    .filter(row => !term || [row.symbol, row.name, row.industry, row.instrumentId].some(v => v?.toLowerCase().includes(term)))
    .sort((a, b) => {
      const x = a[by];
      const y = b[by];
      if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1;
      const cmp = typeof x === "string" ? x.localeCompare(String(y)) : Number(x) - Number(y);
      if (cmp !== 0) return (descending ? -1 : 1) * cmp;
      return (a.symbol ?? a.instrumentId).localeCompare(b.symbol ?? b.instrumentId);
    });
}

export function runRequest(
  recipe: Recipe,
  binding: Binding | undefined,
  mode: "forward" | "replay",
  sessionDate: string,
  requestId: string,
) {
  return {
    recipeId: recipe.recipeId,
    mode,
    revision: binding?.currentRevision ?? 0,
    requestId,
    ...(mode === "replay" ? { sessionDate } : {}),
  };
}

export type RankDeltaKind = "first" | "up" | "down" | "flat" | "unknown";

export function classifyRankChange(change?: number | null, first?: boolean): RankDeltaKind {
  if (first) return "first";
  if (change == null || !Number.isFinite(change)) return "unknown";
  if (change > 0) return "up";
  if (change < 0) return "down";
  return "flat";
}

export function formatRankDeltaNumber(change?: number | null): string {
  if (change == null || !Number.isFinite(change)) return "—";
  if (change > 0) return `+${change}`;
  return String(change);
}

export const percent = (value?: number | null) => value == null || !Number.isFinite(value) ? "—" : `${(value * 100).toFixed(2)}%`;
export const fixed = (value?: number | null, digits = 4) => value == null || !Number.isFinite(value) ? "—" : value.toFixed(digits);

export function formatMarketCap(value?: number | null): string {
  if (value == null || !Number.isFinite(value)) return "—";
  const abs = Math.abs(value);
  if (abs >= 1e8) return `${(value / 1e8).toFixed(2)}e8`;
  if (abs >= 1e4) return `${(value / 1e4).toFixed(2)}e4`;
  return value.toFixed(2);
}

export function stamp(input?: string | number | null): string {
  if (input == null || input === "") return "—";
  const date = new Date(input);
  if (!Number.isFinite(date.valueOf())) return String(input);
  return new Intl.DateTimeFormat("sv-SE", { dateStyle: "short", timeStyle: "medium", timeZone: "Asia/Shanghai" }).format(date);
}

export function shiftDate(day: string, days: number): string {
  const parsed = Date.parse(`${day}T00:00:00Z`);
  if (!Number.isFinite(parsed)) return day;
  return new Date(parsed + days * 86400000).toISOString().slice(0, 10);
}

export function isIsoDate(value: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = Date.parse(`${value}T00:00:00Z`);
  return Number.isFinite(parsed) && new Date(parsed).toISOString().slice(0, 10) === value;
}

export function normalizeContinuousReasons(reasons: (string | ContinuousReason)[] | undefined): ContinuousReason[] {
  if (!Array.isArray(reasons)) return [];
  return reasons.map((item, idx) => {
    if (typeof item === "string") return { code: `reason_${idx + 1}`, message: item };
    return {
      requirement: item.requirement,
      code: item.code || `reason_${idx + 1}`,
      message: item.message || item.code || "",
      nextStep: item.nextStep,
      evidence: item.evidence,
    };
  });
}

export function createRequestId(): string {
  if (typeof globalThis.crypto?.randomUUID === "function") return globalThis.crypto.randomUUID();
  const hex = () => Math.floor((1 + Math.random()) * 0x10000).toString(16).slice(1);
  return `${hex()}${hex()}-${hex()}-4${hex().slice(1)}-a${hex().slice(1)}-${hex()}${hex()}${hex()}`;
}

export type LooseResonanceSource = {
  familyId?: string;
  bindingId?: string;
  recipeId?: string | null;
  recipeVersion?: string | null;
  outcome?: string;
  rank?: number | null;
  score?: number | null;
  weight?: number | null;
};

export type LooseResonanceRow = {
  instrumentId: string;
  symbol?: string | null;
  name?: string | null;
  votes: number;
  sources: LooseResonanceSource[];
};

export type LooseAbsentSource = {
  familyId?: string;
  bindingId?: string;
  reason?: string;
  blockingCodes?: string[];
};

export type NormalizedResonance = {
  structured: boolean;
  sessionDate?: string;
  market?: string;
  channel?: string;
  mode?: string;
  validCount?: number;
  familyCount?: number;
  rows: LooseResonanceRow[];
  absent: LooseAbsentSource[];
  raw: unknown;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

export function normalizeResonance(raw: unknown): NormalizedResonance {
  if (!isRecord(raw)) return { structured: false, rows: [], absent: [], raw };
  const candidateRows = Array.isArray(raw.rows) ? raw.rows : Array.isArray(raw.items) ? raw.items : null;
  if (!candidateRows) return { structured: false, rows: [], absent: [], raw };
  const rows: LooseResonanceRow[] = candidateRows.filter(isRecord).map(entry => {
    const sources = Array.isArray(entry.sources)
      ? entry.sources.filter(isRecord).map(src => ({
        familyId: typeof src.familyId === "string" ? src.familyId : undefined,
        bindingId: typeof src.bindingId === "string" ? src.bindingId : undefined,
        recipeId: typeof src.recipeId === "string" ? src.recipeId : null,
        recipeVersion: typeof src.recipeVersion === "string" ? src.recipeVersion : null,
        outcome: typeof src.outcome === "string" ? src.outcome : undefined,
        rank: typeof src.rank === "number" ? src.rank : null,
        score: typeof src.score === "number" ? src.score : null,
        weight: typeof src.weight === "number" ? src.weight : null,
      }))
      : [];
    return {
      instrumentId: String(entry.instrumentId ?? entry.symbol ?? entry.id ?? ""),
      symbol: typeof entry.symbol === "string" ? entry.symbol : null,
      name: typeof entry.name === "string" ? entry.name : null,
      votes: typeof entry.votes === "number" ? entry.votes : sources.length,
      sources,
    };
  });
  const absent: LooseAbsentSource[] = Array.isArray(raw.absent)
    ? raw.absent.filter(isRecord).map(entry => ({
      familyId: typeof entry.familyId === "string" ? entry.familyId : undefined,
      bindingId: typeof entry.bindingId === "string" ? entry.bindingId : undefined,
      reason: typeof entry.reason === "string" ? entry.reason : undefined,
      blockingCodes: Array.isArray(entry.blockingCodes) ? entry.blockingCodes.map(String) : undefined,
    }))
    : [];
  return {
    structured: true,
    sessionDate: typeof raw.sessionDate === "string" ? raw.sessionDate : undefined,
    market: typeof raw.market === "string" ? raw.market : undefined,
    channel: typeof raw.channel === "string" ? raw.channel : undefined,
    mode: typeof raw.mode === "string" ? raw.mode : undefined,
    validCount: typeof raw.validCount === "number" ? raw.validCount : undefined,
    familyCount: typeof raw.familyCount === "number" ? raw.familyCount : undefined,
    rows,
    absent,
    raw,
  };
}

export type LooseInstrumentDay = {
  sessionDate: string;
  status: string;
  votes: number;
  validCount?: number;
  familyCount?: number;
  sources: LooseResonanceSource[];
  absent: LooseAbsentSource[];
};

export type NormalizedInstrumentHistory = {
  structured: boolean;
  instrumentId?: string;
  dateFrom?: string;
  dateTo?: string;
  channel?: string;
  mode?: string;
  days: LooseInstrumentDay[];
  raw: unknown;
};

export function normalizeInstrumentHistory(raw: unknown): NormalizedInstrumentHistory {
  if (!isRecord(raw)) return { structured: false, days: [], raw };
  const candidateDays = Array.isArray(raw.days) ? raw.days : Array.isArray(raw.items) ? raw.items : null;
  if (!candidateDays) return { structured: false, days: [], raw };
  const days: LooseInstrumentDay[] = candidateDays.filter(isRecord).map(entry => {
    const sources = Array.isArray(entry.sources)
      ? entry.sources.filter(isRecord).map(src => ({
        familyId: typeof src.familyId === "string" ? src.familyId : undefined,
        bindingId: typeof src.bindingId === "string" ? src.bindingId : undefined,
        recipeId: typeof src.recipeId === "string" ? src.recipeId : null,
        recipeVersion: typeof src.recipeVersion === "string" ? src.recipeVersion : null,
        outcome: typeof src.outcome === "string" ? src.outcome : undefined,
        rank: typeof src.rank === "number" ? src.rank : null,
        score: typeof src.score === "number" ? src.score : null,
        weight: typeof src.weight === "number" ? src.weight : null,
      }))
      : [];
    const absent = Array.isArray(entry.absent)
      ? entry.absent.filter(isRecord).map(item => ({
        familyId: typeof item.familyId === "string" ? item.familyId : undefined,
        bindingId: typeof item.bindingId === "string" ? item.bindingId : undefined,
        reason: typeof item.reason === "string" ? item.reason : undefined,
        blockingCodes: Array.isArray(item.blockingCodes) ? item.blockingCodes.map(String) : undefined,
      }))
      : [];
    const votes = typeof entry.votes === "number" ? entry.votes : sources.length;
    return {
      sessionDate: String(entry.sessionDate ?? entry.date ?? ""),
      status: typeof entry.status === "string" ? entry.status : (votes > 0 ? "selected" : "not_selected"),
      votes,
      validCount: typeof entry.validCount === "number" ? entry.validCount : undefined,
      familyCount: typeof entry.familyCount === "number" ? entry.familyCount : undefined,
      sources,
      absent,
    };
  });
  return {
    structured: true,
    instrumentId: typeof raw.instrumentId === "string" ? raw.instrumentId : undefined,
    dateFrom: typeof raw.dateFrom === "string" ? raw.dateFrom : undefined,
    dateTo: typeof raw.dateTo === "string" ? raw.dateTo : undefined,
    channel: typeof raw.channel === "string" ? raw.channel : undefined,
    mode: typeof raw.mode === "string" ? raw.mode : undefined,
    days,
    raw,
  };
}
