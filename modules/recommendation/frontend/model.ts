export type Channel = "watch" | "decision" | "simulation";
export type Mode = "forward" | "replay" | "backfill";

export type QuantSignal = {
  objectId: string;
  name: string;
  mode: string;
  version: number;
  projectDigest: string;
  universe: string | string[];
  universeKind?: string;
  indexSymbol?: string | null;
  symbols?: string[];
  calendarId: string;
  timezone: string;
  market?: string;
  boundRecipeId?: string | null;
  boundRecipeIds?: string[];
  hasUpdate?: boolean;
};

export type RecipeQuantInfo = {
  objectId?: string;
  objectName?: string;
  mode?: string;
  version?: number;
  projectDigest?: string;
  settingsDigest?: string;
  lookbackDays?: number;
  symbols?: string[];
  frozenSpec?: Record<string, unknown>;
};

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
  factor: { kind: string; formula: string; lookbackWindow: number; adjustment: string; turnoverWindow?: number; turnoverLog?: boolean; skipBars?: number };
  preprocessing: { neutralize: string; scale: string; extremes: string };
  ranking: { topN: number; direction: string };
  derivedFrom: { originalFormula?: string; baselineRunId?: string; originalCadence?: string; strategyObjectId?: string; templateRecipeId?: string };
  derivedChanges: Record<string, string>[];
  originalOnlyOmitted: Record<string, string>[];
  custom?: boolean;
  templateId?: string;
  customVersion?: string | null;
  sourceKind?: "builtin" | "template" | "quant_signal" | string;
  quant?: RecipeQuantInfo;
  hasUpdate?: boolean;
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
  tentative?: boolean;
  revisionKind?: string | null;
  nextBackfillAt?: string | null;
  completeCount?: number | null;
  realtime?: boolean;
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
  updatedAtMs?: number;
  cancellable: boolean;
  queuePosition?: number;
  progress?: {
    phase?: string;
    done?: number | null;
    total?: number | null;
    message?: string;
    updatedAtMs?: number;
    queuePosition?: number;
    blockingCodes?: string[];
    snapshotId?: string;
  } | null;
  result?: {
    snapshotId?: string;
    blockingCodes?: string[];
    blockingReasons?: { code?: string; message?: string }[];
    missingSymbols?: string[];
    missingCount?: number;
    waitingMarket?: boolean;
    reused?: boolean;
    decisionCount?: number;
    simulationCount?: number;
    bindingId?: string;
    outcome?: string;
    sessionDate?: string;
    tentative?: boolean;
    missingStocks?: MissingStock[];
    missingLimit?: number | null;
    completeCount?: number | null;
    nextBackfillAt?: string | null;
    revisionNo?: number | null;
    revisionKind?: string | null;
    realtime?: boolean | null;
    errorCode?: string;
    code?: string;
    message?: string;
    error?: string;
  } | null;
};

export type MissingStock = {
  instrumentId?: string | null;
  symbol?: string | null;
  name?: string | null;
  fields?: string[];
  reasons?: { code?: string | null; field?: string | null; message?: string | null }[];
  coverageClass?: string;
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

export type WorkState = {
  session?: string;
  sessionDate?: string | null;
  today?: string;
  checkedAt?: string;
  nextCheckAt?: string;
};

export type BackfillTarget = {
  workspaceId: string;
  bindingId: string;
  revision: number;
  recipeId: string;
  sessionDate: string;
  state: string;
  attempts: number;
  nextAtMs: number | null;
  lastAttemptAtMs?: number | null;
  lastError?: string | null;
  lastErrorCode?: string | null;
  missingStocks?: MissingStock[];
  fields?: Record<string, string[]>;
};

export type Template = Recipe & {
  templateId: string;
  name: string;
  editable?: {
    pools: string[];
    lookbackWindow?: { min: number; max: number };
    topN?: { min: number; max: number };
    turnoverWindow?: { min: number; max: number } | null;
  };
};

export type Dashboard = {
  today: string;
  suggestedReplayDate?: string;
  now: string;
  nextCheckAt?: string;
  recipes: Recipe[];
  templates?: Template[];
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
  backfills?: BackfillTarget[];
  unresolvedIssues?: Job[];
  unresolvedCount?: number;
  workStates?: Record<string, WorkState>;
  quantSignals?: QuantSignal[];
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
  matchScore?: number | null;
  matchReason?: string | null;
  matchScoreBasis?: string;
  weight?: number | null;
  direction?: string | null;
  selected?: boolean;
  watchStatus?: string;
  rawVolatility?: number | null;
  rawValue?: number | null;
  rawTurn?: number | null;
  rawTurnover?: number | null;
  selectionReason?: string | null;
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
  stCoverage?: {
    constituentCount?: number;
    documentedCount?: number;
    undocumentedCount?: number;
    sessionRowCount?: number;
    knownStExcludedCount?: number;
  };
};

export type PreprocessingStats = {
  targetWeightSum?: number;
  cashWeight?: number;
  nonZeroCount?: number;
  top20WeightSum?: number;
  qualifiedPoolCount?: number;
  commonReturnDays?: number;
  solverStatus?: string;
  [key: string]: unknown;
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
  preprocessingStats?: PreprocessingStats | null;
  tentative?: boolean;
  completeCount?: number;
  missingStocks?: MissingStock[];
  missingLimit?: number;
  nextBackfillAt?: string | null;
  realtime?: boolean;
  revisionKind?: string | null;
  revisionDelta?: {
    kind?: string;
    previousSnapshotId?: string | null;
    previousRevisionNo?: number | null;
    added?: string[];
    removed?: string[];
    addedCount?: number;
    removedCount?: number;
    changed?: boolean;
    rankChanges?: { instrumentId?: string; symbol?: string; previousRank?: number | null; currentRank?: number | null; rankChange?: number | null }[];
  } | null;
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

export function isLiveSnapshot(item?: {
  mode?: string; validity?: string; realtime?: boolean | null; tentative?: boolean; sessionDate?: string | null;
} | null, today?: string | null): boolean {
  return Boolean(
    item && item.mode === "forward" && item.validity === "current"
    && item.realtime !== false && !item.tentative
    && (!today || !item.sessionDate || item.sessionDate === today),
  );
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
  if (valid.length === 0) return undefined;
  // Trading day first: a newer tentative list or non-realtime revision is still the newest day's list and must not
  // be hidden behind an older complete live snapshot. Within that day prefer the official forward-current row
  // (then latest published/revision via sort order) over a replay of the same date.
  const latestDate = valid[0]!.sessionDate;
  const sameDay = valid.filter(row => row.sessionDate === latestDate);
  return sameDay.find(row => row.mode === "forward" && row.validity === "current")
    ?? sameDay[0];
}

export type DraftRecipeParams = {
  name?: string;
  indexSymbol?: string;
  lookbackWindow: number;
  topN: number;
  turnoverWindow?: number;
  skipBars?: number;
  previewDate?: string;
};

export function buildDraftRecipe(base: Recipe | Template | undefined, draft: DraftRecipeParams): Recipe | undefined {
  if (!base) return undefined;
  const kind = base.factor.kind;
  const idx = draft.indexSymbol || base.universe.indexSymbol || "000905.SH";
  const lookback = Number(draft.lookbackWindow) || base.factor.lookbackWindow;
  const topN = Number(draft.topN) || base.ranking.topN;
  const hasTurnover = kind === "mean_turnover" || kind === "lowvol_lowturn_composite";
  const turnoverWindow = hasTurnover ? (Number(draft.turnoverWindow) || base.factor.turnoverWindow || 20)
    : base.factor.turnoverWindow;
  const skipBars = kind === "momentum_skip" ? (Number(draft.skipBars) || base.factor.skipBars || 20)
    : base.factor.skipBars;
  const shares = (base.templateId || base.recipeId) === "csi300-low-turnover-v1" ? "shares_float" : "shares_out";
  let formula = base.factor.formula;
  if (kind === "rolling_return_std") formula = `Std($close/Ref($close,1)-1, ${lookback})`;
  else if (kind === "momentum_skip") formula = `Ref($close,${skipBars ?? 20})/Ref($close,${lookback})-1`;
  else if (kind === "mean_turnover") formula = `Log(Mean($volume/${shares}, ${turnoverWindow ?? 20}))`;
  else if (kind === "lowvol_lowturn_composite") {
    formula = `0.5*(-Z(Std($close/Ref($close,1)-1, ${lookback}))) + 0.5*(-Z(Log(Mean($volume/${shares}, ${turnoverWindow ?? 20}))))`;
  }
  return {
    ...base,
    recipeId: base.recipeId,
    strategyName: (draft.name?.trim() || base.strategyName),
    displayName: base.displayName,
    universe: {
      ...base.universe,
      indexSymbol: idx,
      expectedConstituentCount: idx === "000300.SH" ? 300 : idx === "000905.SH" ? 500 : idx === "000906.SH" ? 800 : base.universe.expectedConstituentCount,
    },
    factor: {
      ...base.factor,
      kind,
      formula,
      lookbackWindow: lookback,
      turnoverWindow,
      skipBars,
    },
    ranking: { ...base.ranking, topN },
  };
}

export function previewDraftSignature(draft: DraftRecipeParams): string {
  return [draft.name ?? "", draft.indexSymbol ?? "", draft.lookbackWindow, draft.topN,
    draft.turnoverWindow ?? "", draft.skipBars ?? "", draft.previewDate ?? ""].join("|");
}

export function resolveDisplayedSummary(
  allHistory: Summary[], channelRows: Summary[], channel: Channel, bindingId: string | null,
  selectedSnapshotId: string | null,
): Summary | undefined {
  if (selectedSnapshotId) {
    const exact = allHistory.find(row => row.snapshotId === selectedSnapshotId);
    if (exact && exact.channel === channel && (!bindingId || exact.bindingId === bindingId)) return exact;
  }
  return bestSnapshot(channelRows);
}

export type TodayPrimaryAction = {
  kind: "trial" | "generate" | "loading" | "waiting" | "closed" | "unavailable" | "busy";
  mode: "replay" | "forward" | null;
  sessionDate: string;
  enabled: boolean;
};

export function todayPrimaryAction(opts: {
  verified: boolean;
  targetInfo?: { sessionDate?: string | null; status?: string } | null;
  targetLoading?: boolean;
  targetError?: string | null;
  busy?: boolean;
}): TodayPrimaryAction {
  if (opts.busy) return { kind: "busy", mode: null, sessionDate: "", enabled: false };
  if (!opts.verified) return { kind: "trial", mode: "replay", sessionDate: "", enabled: true };
  if (opts.targetLoading) return { kind: "loading", mode: null, sessionDate: "", enabled: false };
  if (opts.targetError) return { kind: "unavailable", mode: null, sessionDate: "", enabled: false };
  if (opts.targetInfo === undefined) {
    return { kind: "generate", mode: "forward", sessionDate: "", enabled: true };
  }
  if (opts.targetInfo === null) return { kind: "unavailable", mode: null, sessionDate: "", enabled: false };
  const status = opts.targetInfo.status;
  const date = opts.targetInfo.sessionDate || "";
  if (status && status !== "ready") {
    // A verified calendar that is temporarily unknown is not "market closed": keep the action disabled and say the
    // target date is unavailable so the next refresh can retry instead of claiming a closed session.
    if (status === "waiting_market") return { kind: "waiting", mode: null, sessionDate: date, enabled: false };
    if (status === "closed") return { kind: "closed", mode: null, sessionDate: date, enabled: false };
    return { kind: "unavailable", mode: null, sessionDate: "", enabled: false };
  }
  if (!date) return { kind: "unavailable", mode: null, sessionDate: "", enabled: false };
  return { kind: "generate", mode: "forward", sessionDate: date, enabled: true };
}

export type RecipeTargetInfo = {
  recipeId: string;
  sessionDate?: string | null;
  status?: string;
  realtime?: boolean;
  closeAt?: string | null;
  validUntil?: string | null;
};

export type RecipeTargetState = {
  latestSeq: number;
  recipeId: string | null;
  target: RecipeTargetInfo | null;
  loading: boolean;
  error: string | null;
};

export type RecipeTargetAction =
  | { type: "reset" }
  | { type: "start"; seq: number; recipeId: string }
  | { type: "success"; seq: number; recipeId: string; target: Omit<RecipeTargetInfo, "recipeId"> }
  | { type: "failure"; seq: number; recipeId: string; message: string };

export const initialRecipeTargetState: RecipeTargetState = {
  latestSeq: 0, recipeId: null, target: null, loading: false, error: null,
};

export function recipeTargetReducer(state: RecipeTargetState, action: RecipeTargetAction): RecipeTargetState {
  switch (action.type) {
    case "reset":
      return { ...state, latestSeq: state.latestSeq + 1, recipeId: null, target: null, loading: false, error: null };
    case "start": {
      // Refresh the target on every dashboard refresh. Keep the last target for the same recipe visible while the
      // request is in flight to avoid button flicker; a new recipe starts from loading with no stale target.
      const keep = state.recipeId === action.recipeId && state.target?.recipeId === action.recipeId;
      return {
        latestSeq: action.seq, recipeId: action.recipeId, target: keep ? state.target : null,
        loading: !keep, error: null,
      };
    }
    case "success":
      if (action.seq !== state.latestSeq || action.recipeId !== state.recipeId) return state;
      return { ...state, target: { ...action.target, recipeId: action.recipeId }, loading: false, error: null };
    case "failure":
      if (action.seq !== state.latestSeq || action.recipeId !== state.recipeId) return state;
      return { ...state, target: null, loading: false, error: action.message };
    default:
      return state;
  }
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

  const match = matchScoreBasis(payload);
  const attachMatch = (row: Stock): Stock => {
    if (row.matchScore != null) return row;
    const computed = match.scores.get(row.instrumentId);
    return computed == null ? row : { ...row, matchScore: computed };
  };
  const joined = new Map([...selected, ...exited].map(row => [row.instrumentId, row]));
  return {
    selected: selected.map(attachMatch),
    exited: exited.map(attachMatch),
    entered: selected.filter(row => row.watchStatus === "entered").map(attachMatch),
    retained: selected.filter(row => row.watchStatus === "retained").map(attachMatch),
    excluded: payload.exclusions ?? [],
    ranking: ranking.map(row => attachMatch(joined.get(row.instrumentId) ?? row)),
  };
}

export type MatchScoreBasis = {
  available: boolean;
  reason: "full" | "empty" | "single" | "missing_basis";
  n: number;
  scores: Map<string, number>;
};

/**
 * Unified "匹配分" over one snapshot's complete ranking. N is the complete ranked count; ties use the average
 * 1-based rank of the exact unrounded raw score. Higher is always better. With only TopN rows (no complete
 * ranking) or an incomplete basis no score is invented.
 */
export function matchScoreBasis(payload: Payload): MatchScoreBasis {
  const ranking = payload.ranking ?? [];
  const rankedCount = payload.rankedCount ?? ranking.length;
  if (payload.outcome === "empty" || rankedCount === 0) {
    return { available: false, reason: "empty", n: 0, scores: new Map() };
  }
  if (ranking.length < 2) {
    if (rankedCount === 1 && ranking.length === 1) {
      return { available: false, reason: "single", n: 1, scores: new Map() };
    }
    return { available: false, reason: "missing_basis", n: ranking.length, scores: new Map() };
  }
  if (ranking.length < rankedCount) {
    return { available: false, reason: "missing_basis", n: ranking.length, scores: new Map() };
  }
  const n = ranking.length;
  const groups = new Map<number, number[]>();
  ranking.forEach((row, idx) => {
    if (row.score == null || !Number.isFinite(row.score)) return;
    const list = groups.get(row.score) ?? [];
    list.push(idx);
    groups.set(row.score, list);
  });
  const averageRank = new Array<number>(n).fill(0);
  groups.forEach(indices => {
    const avg = indices.reduce((sum, idx) => sum + idx + 1, 0) / indices.length;
    indices.forEach(idx => { averageRank[idx] = avg; });
  });
  const scores = new Map<string, number>();
  ranking.forEach((row, idx) => {
    if (row.score == null || !Number.isFinite(row.score)) return;
    const value = 100 * (n - averageRank[idx]) / (n - 1);
    scores.set(row.instrumentId, Math.round(value * 10) / 10);
  });
  return { available: true, reason: "full", n, scores };
}

export function matchScoreLabel(row: Stock, payload: Payload): string {
  const basis = matchScoreBasis(payload);
  if (basis.reason === "empty") return "—";
  if (basis.reason === "single") return "仅 1 只";
  if (basis.reason !== "full") return "—";
  const value = row.matchScore ?? basis.scores.get(row.instrumentId);
  return value == null || !Number.isFinite(value) ? "—" : value.toFixed(1);
}

export type ActualMetric = { label: string; value: string; raw?: number | null };

export function actualMetrics(recipe: Recipe | undefined, row: Stock): ActualMetric[] {
  if (!recipe) return [];
  const kind = recipe.factor?.kind ?? "";
  if (kind === "quant_signal") {
    const raw = row.rawValue ?? row.score;
    return raw != null && Number.isFinite(raw)
      ? [{ label: "原始分", value: fixed(raw, 4), raw }]
      : [];
  }
  const pct = (value?: number | null, digits = 2) =>
    value == null || !Number.isFinite(value) ? "—" : `${(value * 100).toFixed(digits)}%`;
  const signedPct = (value?: number | null, digits = 2) =>
    value == null || !Number.isFinite(value) ? "—" : `${value >= 0 ? "+" : ""}${(value * 100).toFixed(digits)}%`;
  const vol = row.rawVolatility ?? (kind === "rolling_return_std" ? row.rawValue : null);
  if (kind === "rolling_return_std") {
    return [{ label: "日收益波动率", value: pct(vol, 2), raw: vol }];
  }
  if (kind === "mean_turnover") {
    const raw = row.rawTurnover ?? (row.rawValue != null ? Math.exp(row.rawValue) : null);
    return [{ label: `${recipe.factor.turnoverWindow ?? 20}日平均换手率`, value: pct(raw, 2), raw }];
  }
  if (kind === "momentum_skip") {
    return [{ label: "区间涨幅", value: signedPct(row.rawValue, 2), raw: row.rawValue }];
  }
  if (kind === "lowvol_lowturn_composite") {
    const rawTurn = row.rawTurnover ?? (row.rawTurn != null ? Math.exp(row.rawTurn) : null);
    return [
      { label: "日收益波动率", value: pct(vol, 2), raw: vol },
      { label: `${recipe.factor.turnoverWindow ?? 20}日平均换手率`, value: pct(rawTurn, 2), raw: rawTurn },
    ];
  }
  if (kind === "min_variance_weights") {
    const weight = row.weight ?? row.rawValue;
    return [{ label: "目标权重", value: pct(weight, 2), raw: weight }];
  }
  if (row.rawValue != null) return [{ label: "因子值", value: fixed(row.rawValue, 4), raw: row.rawValue }];
  return [];
}

export function selectionReason(recipe: Recipe | undefined, row: Stock): string {
  if (row.selectionReason || row.matchReason) return String(row.selectionReason ?? row.matchReason);
  const limit = recipe?.ranking?.topN ?? 0;
  const rank = row.rank ?? 0;
  switch (recipe?.factor?.kind) {
    case "rolling_return_std": return `行业与市值调整后波动相对较低，进入前 ${limit}（第 ${rank} 名）`;
    case "mean_turnover": return `行业与市值调整后换手相对较低，进入前 ${limit}（第 ${rank} 名）`;
    case "momentum_skip": return `行业与市值调整后 12–1 动量相对居前，进入前 ${limit}（第 ${rank} 名）`;
    case "lowvol_lowturn_composite": return `行业与市值调整后低波与低换手综合居前，进入前 ${limit}（第 ${rank} 名）`;
    case "min_variance_weights": return `最小方差优化目标权重居前，进入前 ${limit}（第 ${rank} 名）`;
    case "quant_signal": return limit > 0 ? `Quant 信号排名前 ${limit}（第 ${rank} 名）` : `Quant 信号排名第 ${rank}`;
    default: return limit > 0 ? `排名进入前 ${limit}（第 ${rank} 名）` : `排名第 ${rank}`;
  }
}

export function strategyRationale(recipe: Recipe | undefined): string {
  if (!recipe) return "";
  const pool = recipe.universe.indexSymbol === "000905.SH" ? "中证500"
    : recipe.universe.indexSymbol === "000300.SH" ? "沪深300"
    : recipe.universe.indexSymbol === "000906.SH" ? "中证800"
    : (recipe.universe.indexSymbol ?? recipe.market);
  const top = recipe.ranking.topN;
  const direction = recipe.ranking.direction === "asc" ? "越低越靠前" : "越高越靠前";
  switch (recipe.factor.kind) {
    case "min_variance_weights":
      return `${pool} · 按近 ${recipe.factor.lookbackWindow} 交易日日收益率协方差做 Ledoit-Wolf 收缩与最小方差优化（目标总仓 95.0%、单股上限 5.0%、现金 5.0%）；完整非零权重组合为防守底仓，权重最高前 ${top} 只构成每日精选观察榜。原月度回测（+7.44% / -12.66% / Sharpe 0.733）为月末调仓完整 95% 权重组合，本日频滚动观察榜不直接归属该回测收益`;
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

export function formatMetricValue(metric: ActualMetric): string {
  return metric.value;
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
      // Equal values keep the engine's original ranking order (same score never reorders arbitrarily).
      const rankA = a.rank ?? Number.MAX_SAFE_INTEGER;
      const rankB = b.rank ?? Number.MAX_SAFE_INTEGER;
      if (rankA !== rankB) return rankA - rankB;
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
    ...(mode === "replay"
      ? (sessionDate ? { sessionDate } : { autoDate: true })
      : (sessionDate ? { sessionDate } : {})),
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
  strategyName?: string | null;
  channel?: string | null;
  outcome?: string;
  rank?: number | null;
  score?: number | null;
  matchScore?: number | null;
  rankedCount?: number | null;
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
        strategyName: typeof src.strategyName === "string" ? src.strategyName : null,
        channel: typeof src.channel === "string" ? src.channel : null,
        outcome: typeof src.outcome === "string" ? src.outcome : undefined,
        rank: typeof src.rank === "number" ? src.rank : null,
        score: typeof src.score === "number" ? src.score : null,
        matchScore: typeof src.matchScore === "number" ? src.matchScore : null,
        rankedCount: typeof src.rankedCount === "number" ? src.rankedCount : null,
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
        strategyName: typeof src.strategyName === "string" ? src.strategyName : null,
        channel: typeof src.channel === "string" ? src.channel : null,
        outcome: typeof src.outcome === "string" ? src.outcome : undefined,
        rank: typeof src.rank === "number" ? src.rank : null,
        score: typeof src.score === "number" ? src.score : null,
        matchScore: typeof src.matchScore === "number" ? src.matchScore : null,
        rankedCount: typeof src.rankedCount === "number" ? src.rankedCount : null,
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
