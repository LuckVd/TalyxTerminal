import { useCallback, useEffect, useMemo, useState } from "react";
import {
  TxAlert, TxButton, TxCheckbox, TxDisclosure, TxEmpty, TxField, TxIcon, TxInput, TxSegmented, TxSelect,
  TxSkeleton, TxTable, TxTd, TxTh, type ModuleContext,
} from "@talyx/sdk";
import { errorInfo, recommendationApi } from "./api";
import { t } from "./i18n";
import { channelLabel, instrumentDayStatusLabel, modeLabel, outcomeLabel, shortStrategyName } from "./labels";
import {
  fixed, isIsoDate, isLiveSnapshot, normalizeInstrumentHistory, normalizeResonance, percent, resonanceDefaults,
  shiftDate, sortSummariesNewest, stamp,
  type Channel, type Dashboard, type Mode, type Recipe, type Snapshot, type Summary,
} from "./model";
import { SnapshotBoard } from "./SnapshotBoard";

export type HistorySubView = "snapshots" | "resonance" | "instrument";

interface HistoryViewProps {
  ctx: ModuleContext;
  dashboard: Dashboard;
  subView: HistorySubView;
  onSubView: (view: HistorySubView) => void;
  lookupInstrumentId: string;
  lookupSeq: number;
  onLookupInstrumentId: (id: string) => void;
  loadSnapshot: (snapshotId: string) => Promise<Snapshot>;
  onOpenInToday: (summary: Summary) => void;
  splitWidth: number;
  onSplitWidth: (width: number) => void;
  narrow: boolean;
}

export function HistoryView({
  ctx, dashboard, subView, onSubView, lookupInstrumentId, lookupSeq, onLookupInstrumentId,
  loadSnapshot, onOpenInToday, splitWidth, onSplitWidth, narrow,
}: HistoryViewProps) {
  const api = useMemo(() => recommendationApi(ctx), [ctx]);

  // Snapshot history filters: one readable Strategy selector covers recipes and their imported history bindings.
  const [strategyFilter, setStrategyFilter] = useState("all");
  const [channelFilter, setChannelFilter] = useState<"all" | Channel>("all");
  const [modeFilter, setModeFilter] = useState<"all" | Mode>("all");
  const [inspectedSummary, setInspectedSummary] = useState<Summary | null>(null);
  const [inspectedSnapshot, setInspectedSnapshot] = useState<Snapshot | null>(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState<{ code: string; message: string; traceId?: string; permission: boolean } | null>(null);

  // Resonance query state: smart defaults from the workspace history (forward when present, else replay).
  const initialResonance = useMemo(
    () => resonanceDefaults(dashboard.history, dashboard.today),
    [dashboard.history, dashboard.today],
  );
  const [resDate, setResDate] = useState(initialResonance.date);
  const [resChannel, setResChannel] = useState<"watch" | "decision">("watch");
  const [resMode, setResMode] = useState<Mode>(initialResonance.mode);
  const [resData, setResData] = useState<unknown>(null);
  const [resLoading, setResLoading] = useState(false);
  const [resError, setResError] = useState<{ code: string; message: string; traceId?: string; permission: boolean } | null>(null);
  const [resFetched, setResFetched] = useState(false);

  // Instrument history query state
  const [instFrom, setInstFrom] = useState(() => shiftDate(dashboard.today, -30));
  const [instTo, setInstTo] = useState(dashboard.today);
  const [instChannel, setInstChannel] = useState<"watch" | "decision">("watch");
  const [instMode, setInstMode] = useState<Mode>("replay");
  const [instSelectedOnly, setInstSelectedOnly] = useState(false);
  const [instData, setInstData] = useState<unknown>(null);
  const [instLoading, setInstLoading] = useState(false);
  const [instError, setInstError] = useState<{ code: string; message: string; traceId?: string; permission: boolean } | null>(null);
  const [instFetched, setInstFetched] = useState(false);

  const recipeByBinding = useMemo(() => {
    const map = new Map<string, Recipe>();
    for (const r of dashboard.recipes) {
      map.set(r.bindingId, r);
      if (r.historyBindingId) map.set(r.historyBindingId, r);
    }
    return map;
  }, [dashboard.recipes]);

  const recipeById = useMemo(
    () => new Map(dashboard.recipes.map(recipe => [recipe.recipeId, recipe])),
    [dashboard.recipes],
  );
  const bindingById = useMemo(
    () => new Map(dashboard.bindings.map(binding => [binding.bindingId, binding])),
    [dashboard.bindings],
  );
  const sourceName = useCallback((src: { recipeId?: string | null; bindingId?: string; familyId?: string; strategyName?: string | null }): string => {
    const direct = src.recipeId ? recipeById.get(src.recipeId) : undefined;
    const bound = !direct && src.bindingId ? bindingById.get(src.bindingId) : undefined;
    const matched = direct ?? (bound?.recipeId ? recipeById.get(bound.recipeId) : undefined) ?? (src.bindingId ? recipeByBinding.get(src.bindingId) : undefined);
    if (matched) return shortStrategyName(matched);
    if (src.strategyName) return src.strategyName;
    if (bound?.name) return bound.name;
    return t("Strategy");
  }, [recipeById, bindingById, recipeByBinding]);

  const sourceSummary = useCallback((src: {
    recipeId?: string | null; bindingId?: string; familyId?: string; strategyName?: string | null;
    channel?: string | null; rank?: number | null; score?: number | null; matchScore?: number | null;
    rankedCount?: number | null; weight?: number | null;
  }, channelHint?: string): { label: string; title?: string } => {
    const name = sourceName(src);
    const rank = src.rank != null ? `#${src.rank}` : "";
    const isWatch = (src.channel ?? channelHint) === "watch";
    if (isWatch) {
      const match = src.matchScore != null
        ? `${t("Match score")} ${src.matchScore.toFixed(1)}`
        : (src.rank != null ? t("Rank {rank}", { rank: src.rank }) : "");
      return {
        label: [name, rank, match].filter(Boolean).join(" · "),
        title: src.score != null ? `${t("Raw factor score")}: ${fixed(src.score, 4)}` : undefined,
      };
    }
    const metric = src.weight != null ? ` (${percent(src.weight)})`
      : src.score != null ? ` (${fixed(src.score, 3)})` : "";
    return { label: `${name}${rank ? ` ${rank}` : ""}${metric}` };
  }, [sourceName]);

  const strategyOptions = useMemo(() => {
    const covered = new Set<string>();
    const options: { value: string; label: string }[] = [];
    for (const recipe of dashboard.recipes) {
      covered.add(recipe.bindingId);
      if (recipe.historyBindingId) covered.add(recipe.historyBindingId);
      options.push({ value: `recipe:${recipe.recipeId}`, label: shortStrategyName(recipe) });
    }
    let imported = 0;
    for (const binding of dashboard.bindings) {
      if (covered.has(binding.bindingId)) continue;
      imported += 1;
      const matched = binding.recipeId ? recipeById.get(binding.recipeId) : undefined;
      const label = binding.name || (matched ? shortStrategyName(matched) : t("Imported history binding {n}", { n: imported }));
      options.push({ value: `binding:${binding.bindingId}`, label });
    }
    return options;
  }, [dashboard.recipes, dashboard.bindings, recipeById]);

  const filteredHistory = useMemo(() => {
    const chosenRecipe = strategyFilter.startsWith("recipe:")
      ? dashboard.recipes.find(r => r.recipeId === strategyFilter.slice("recipe:".length)) ?? null
      : null;
    const chosenBinding = strategyFilter.startsWith("binding:") ? strategyFilter.slice("binding:".length) : null;
    return sortSummariesNewest(dashboard.history).filter(row => {
      if (chosenRecipe && row.bindingId !== chosenRecipe.bindingId && row.bindingId !== chosenRecipe.historyBindingId) return false;
      if (chosenBinding && row.bindingId !== chosenBinding) return false;
      if (channelFilter !== "all" && row.channel !== channelFilter) return false;
      if (modeFilter !== "all" && row.mode !== modeFilter) return false;
      return true;
    });
  }, [dashboard.history, dashboard.recipes, strategyFilter, channelFilter, modeFilter]);

  const openSnapshot = useCallback(async (row: Summary) => {
    setInspectedSummary(row);
    setInspectLoading(true);
    setInspectError(null);
    try {
      const snap = await loadSnapshot(row.snapshotId);
      setInspectedSnapshot(snap);
    } catch (error) {
      setInspectedSnapshot(null);
      setInspectError(errorInfo(error));
    } finally {
      setInspectLoading(false);
    }
  }, [loadSnapshot]);

  const queryResonance = useCallback(async () => {
    if (!isIsoDate(resDate)) return;
    setResLoading(true);
    setResError(null);
    try {
      const result = await api.resonance({ sessionDate: resDate, market: "CN", channel: resChannel, mode: resMode });
      setResData(result);
      setResFetched(true);
    } catch (error) {
      setResError(errorInfo(error));
    } finally {
      setResLoading(false);
    }
  }, [api, resDate, resChannel, resMode]);

  const queryInstrument = useCallback(async (explicitId?: string) => {
    const id = (explicitId ?? lookupInstrumentId).trim();
    if (!id || !isIsoDate(instFrom) || !isIsoDate(instTo)) return;
    setInstLoading(true);
    setInstError(null);
    try {
      const result = await api.instrumentHistory(id, {
        dateFrom: instFrom,
        dateTo: instTo,
        channel: instChannel,
        mode: instMode,
      });
      setInstData(result);
      setInstFetched(true);
    } catch (error) {
      setInstError(errorInfo(error));
    } finally {
      setInstLoading(false);
    }
  }, [api, lookupInstrumentId, instFrom, instTo, instChannel, instMode]);

  // Auto-run instrument lookup only when jumped programmatically via lookupSeq (never on manual typing)
  useEffect(() => {
    if (lookupSeq > 0 && subView === "instrument" && lookupInstrumentId.trim()) {
      void queryInstrument(lookupInstrumentId);
    }
  }, [lookupSeq]);

  // Auto-run one resonance query when switching to this sub-view (smart defaults are already populated).
  useEffect(() => {
    if (subView === "resonance") {
      void queryResonance();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [subView]);

  const jumpToInstrument = (instrumentId: string) => {
    onLookupInstrumentId(instrumentId);
    onSubView("instrument");
    void queryInstrument(instrumentId);
  };

  const resonanceView = useMemo(() => normalizeResonance(resData), [resData]);
  const instrumentView = useMemo(() => normalizeInstrumentHistory(instData), [instData]);

  const visibleInstrumentDays = useMemo(() => {
    const days = [...instrumentView.days].reverse();
    return instSelectedOnly ? days.filter(day => day.status === "selected" || day.votes > 0) : days;
  }, [instrumentView.days, instSelectedOnly]);

  return (
    <div className="rec-body">
      <div className="rec-controls">
        <TxSegmented<HistorySubView>
          size="sm"
          label={t("History view")}
          value={subView}
          onChange={onSubView}
          options={[
            { value: "snapshots", label: t("Snapshot history ({count})", { count: dashboard.history.length }) },
            { value: "resonance", label: t("Cross-strategy resonance") },
            { value: "instrument", label: t("Stock history lookup") },
          ]}
        />
        {subView === "snapshots" && inspectedSummary && (
          <>
            <span className="tx-spacer" />
            <TxButton size="sm" onClick={() => onOpenInToday(inspectedSummary)}>
              <TxIcon name="external" />
              {t("Open in Today view")}
            </TxButton>
            <TxButton size="sm" variant="quiet" onClick={() => { setInspectedSummary(null); setInspectedSnapshot(null); }}>
              <TxIcon name="arrow-left" />
              {t("Back to history list")}
            </TxButton>
          </>
        )}
      </div>

      {/* Sub-view 1: Reverse-chronological Snapshot History + Full Snapshot Viewer */}
      {subView === "snapshots" && (
        inspectedSummary ? (
          <div className="rec-body">
            {inspectError ? (
              <div className="rec-pad">
                <TxAlert
                  tone="failed"
                  title={inspectError.permission ? t("Permission denied") : t("Failed to load snapshot")}
                  actions={<TxButton size="sm" onClick={() => void openSnapshot(inspectedSummary)}>{t("Retry")}</TxButton>}
                >
                  {inspectError.message}
                  {inspectError.traceId ? ` (${inspectError.code} · ${inspectError.traceId})` : ""}
                </TxAlert>
              </div>
            ) : inspectLoading ? (
              <div className="rec-skeleton-wrap" aria-busy="true">
                <TxSkeleton width="40%" />
                <TxSkeleton width="100%" />
                <TxSkeleton width="100%" />
                <TxSkeleton width="86%" />
              </div>
            ) : inspectedSnapshot ? (
              <SnapshotBoard
                snapshot={inspectedSnapshot}
                summary={inspectedSummary}
                recipe={recipeByBinding.get(inspectedSummary.bindingId)}
                channel={inspectedSummary.channel}
                splitWidth={splitWidth}
                onSplitWidth={onSplitWidth}
                narrow={narrow}
                onLookupInstrument={jumpToInstrument}
                today={dashboard.today}
              />
            ) : null}
          </div>
        ) : (
          <div className="rec-body">
            <div className="rec-filter-bar">
              <TxField label={t("Strategy")}>
                <TxSelect
                  className="rec-select-compact"
                  aria-label={t("Filter by strategy")}
                  value={strategyFilter}
                  onChange={e => setStrategyFilter(e.target.value)}
                >
                  <option value="all">{t("All strategies")}</option>
                  {strategyOptions.map(option => (
                    <option key={option.value} value={option.value}>{option.label}</option>
                  ))}
                </TxSelect>
              </TxField>
              <TxField label={t("Channel")}>
                <TxSelect
                  className="rec-select-compact"
                  aria-label={t("Filter by channel")}
                  value={channelFilter}
                  onChange={e => setChannelFilter(e.target.value as "all" | Channel)}
                >
                  <option value="all">{t("All channels")}</option>
                  <option value="watch">{channelLabel("watch")}</option>
                  <option value="decision">{channelLabel("decision")}</option>
                  <option value="simulation">{channelLabel("simulation")}</option>
                </TxSelect>
              </TxField>
              <TxField label={t("Mode")}>
                <TxSelect
                  className="rec-select-compact"
                  aria-label={t("Filter by mode")}
                  value={modeFilter}
                  onChange={e => setModeFilter(e.target.value as "all" | Mode)}
                >
                  <option value="all">{t("All modes")}</option>
                  <option value="forward">{t("Forward")}</option>
                  <option value="replay">{t("Historical replay")}</option>
                  <option value="backfill">{t("Backfill")}</option>
                </TxSelect>
              </TxField>
              {(strategyFilter !== "all" || channelFilter !== "all" || modeFilter !== "all") && (
                <TxButton
                  size="sm"
                  variant="quiet"
                  onClick={() => { setStrategyFilter("all"); setChannelFilter("all"); setModeFilter("all"); }}
                >
                  {t("Reset filters")}
                </TxButton>
              )}
            </div>
            <div className="rec-scroll">
              {filteredHistory.length === 0 ? (
                <div className="rec-center">
                  <TxEmpty
                    title={t("No snapshots found")}
                    text={dashboard.history.length === 0
                      ? t("No historical or live snapshots have been recorded yet.")
                      : t("No snapshots match the selected filters.")}
                  />
                </div>
              ) : (
                <div className="rec-table-wrap">
                  <TxTable density="compact" stickyHead>
                    <thead>
                      <tr>
                        <TxTh>{t("Session date")}</TxTh>
                        <TxTh>{t("Channel")}</TxTh>
                        <TxTh>{t("Mode / Validity")}</TxTh>
                        <TxTh>{t("Outcome")}</TxTh>
                        <TxTh>{t("Strategy / Binding")}</TxTh>
                        <TxTh numeric>{t("Targets")}</TxTh>
                        <TxTh numeric>{t("Ranked")}</TxTh>
                        <TxTh numeric>{t("Events")}</TxTh>
                        <TxTh numeric>{t("Rev")}</TxTh>
                        <TxTh>{t("Published at")}</TxTh>
                        <TxTh align="right">{t("Action")}</TxTh>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredHistory.map(row => {
                        const rowLive = isLiveSnapshot(row, dashboard.today);
                        const matchedRecipe = recipeByBinding.get(row.bindingId);
                        return (
                          <tr
                            key={row.snapshotId}
                            className="rec-row"
                            onClick={() => void openSnapshot(row)}
                          >
                            <TxTd className="tx-num">{row.sessionDate}</TxTd>
                            <TxTd>{channelLabel(row.channel)}</TxTd>
                            <TxTd>
                              <span className="rec-badge" data-tone={rowLive ? "live" : "replay"}>
                                {row.tentative
                                  ? t("Tentative")
                                  : row.revisionKind === "data_revision" || row.realtime === false
                                    ? t("Historical revision")
                                    : rowLive
                                      ? t("Live today")
                                      : row.mode === "forward" && row.validity === "current"
                                        ? t("Previous period")
                                        : modeLabel(row.mode, row.validity)}
                              </span>
                            </TxTd>
                            <TxTd>{outcomeLabel(row.outcome)}</TxTd>
                            <TxTd className="rec-sub">
                              {row.bindingName ?? matchedRecipe?.displayName ?? row.bindingId.slice(0, 12)}
                            </TxTd>
                            <TxTd numeric>{row.targetCounts ?? "—"}</TxTd>
                            <TxTd numeric>{row.rankingCount ?? "—"}</TxTd>
                            <TxTd numeric>{row.eventCounts ?? "—"}</TxTd>
                            <TxTd numeric>r{row.revisionNo}</TxTd>
                            <TxTd className="tx-num rec-sub">{stamp(row.publishedAtMs)}</TxTd>
                            <TxTd align="right">
                              <TxButton
                                size="sm"
                                variant="quiet"
                                onClick={event => { event.stopPropagation(); void openSnapshot(row); }}
                              >
                                {t("Inspect")}
                              </TxButton>
                            </TxTd>
                          </tr>
                        );
                      })}
                    </tbody>
                  </TxTable>
                </div>
              )}
            </div>
          </div>
        )
      )}

      {/* Sub-view 2: Cross-strategy Resonance (loose rendering) */}
      {subView === "resonance" && (
        <div className="rec-body">
          <div className="rec-filter-bar">
            <TxField label={t("Session date")} error={isIsoDate(resDate) ? undefined : t("Use YYYY-MM-DD")}>
              <TxInput className="rec-date-input" type="date" value={resDate} onChange={e => setResDate(e.target.value)} />
            </TxField>
            <TxField label={t("Channel")}>
              <TxSelect
                className="rec-select-compact"
                aria-label={t("Resonance channel")}
                value={resChannel}
                onChange={e => setResChannel(e.target.value as "watch" | "decision")}
              >
                <option value="watch">{channelLabel("watch")}</option>
                <option value="decision">{channelLabel("decision")}</option>
              </TxSelect>
            </TxField>
            <TxField label={t("Mode")}>
              <TxSelect
                className="rec-select-compact"
                aria-label={t("Resonance mode")}
                value={resMode}
                onChange={e => setResMode(e.target.value as Mode)}
              >
                <option value="forward">{t("Forward")}</option>
                <option value="replay">{t("Historical replay")}</option>
              </TxSelect>
            </TxField>
            <TxButton
              size="sm"
              variant="primary"
              loading={resLoading}
              disabled={!isIsoDate(resDate)}
              onClick={() => void queryResonance()}
            >
              <TxIcon name="search" />
              {t("Query resonance")}
            </TxButton>
          </div>
          <div className="rec-scroll">
            <div className="rec-pad">
              {resError && (
                <TxAlert
                  tone="failed"
                  title={resError.permission ? t("Permission denied") : t("Resonance query failed")}
                  actions={<TxButton size="sm" onClick={() => void queryResonance()}>{t("Retry")}</TxButton>}
                >
                  {resError.message}
                  {resError.traceId ? ` (${resError.code} · ${resError.traceId})` : ""}
                </TxAlert>
              )}
              {!resFetched && !resLoading && !resError && (
                <TxEmpty
                  title={t("Cross-strategy resonance")}
                  text={t("Select a trading date, channel and mode to compare stocks selected across multiple strategy families.")}
                  action={
                    <TxButton size="sm" variant="primary" onClick={() => void queryResonance()}>
                      {t("Query {date}", { date: resDate })}
                    </TxButton>
                  }
                />
              )}
              {resLoading && (
                <div className="rec-skeleton-wrap" aria-busy="true">
                  <TxSkeleton width="35%" />
                  <TxSkeleton width="100%" />
                  <TxSkeleton width="90%" />
                </div>
              )}
              {resFetched && !resLoading && !resError && (
                resonanceView.structured ? (
                  <>
                    <div className="rec-meta-strip">
                      <span className="rec-meta-item">
                        <span className="rec-meta-label">{t("Session")}</span>
                        <span className="rec-meta-value tx-num">{resonanceView.sessionDate ?? resDate}</span>
                      </span>
                      <span className="rec-meta-item">
                        <span className="rec-meta-label">{t("Valid families")}</span>
                        <span className="rec-meta-value tx-num">
                          {resonanceView.validCount ?? "—"} / {resonanceView.familyCount ?? "—"}
                        </span>
                      </span>
                      <span className="rec-meta-item">
                        <span className="rec-meta-label">{t("Matched stocks")}</span>
                        <span className="rec-meta-value tx-num">{resonanceView.rows.length}</span>
                      </span>
                    </div>
                    {resonanceView.absent.length > 0 && (
                      <TxDisclosure label={t("Absent strategies ({count})", { count: resonanceView.absent.length })} defaultOpen={false}>
                        <div className="rec-table-wrap">
                          <TxTable density="compact">
                            <thead>
                              <tr>
                                <TxTh>{t("Family / Binding")}</TxTh>
                                <TxTh>{t("Reason")}</TxTh>
                                <TxTh>{t("Blocking codes")}</TxTh>
                              </tr>
                            </thead>
                            <tbody>
                              {resonanceView.absent.map((item, idx) => (
                                <tr key={`${item.bindingId ?? item.familyId ?? idx}`}>
                                  <TxTd>{sourceName({ bindingId: item.bindingId, familyId: item.familyId })}</TxTd>
                                  <TxTd>{item.reason ?? "—"}</TxTd>
                                  <TxTd className="rec-sub">{item.blockingCodes?.join(", ") || "—"}</TxTd>
                                </tr>
                              ))}
                            </tbody>
                          </TxTable>
                        </div>
                      </TxDisclosure>
                    )}
                    {resonanceView.rows.length === 0 ? (
                      <TxEmpty
                        title={t("No resonant stocks for {date}", { date: resonanceView.sessionDate ?? resDate })}
                        text={t("No valid strategy snapshots selected stocks for this date, channel and mode.")}
                      />
                    ) : (
                      <div className="rec-table-wrap">
                        <TxTable density="compact" stickyHead>
                          <thead>
                            <tr>
                              <TxTh>{t("Code")}</TxTh>
                              <TxTh>{t("Name")}</TxTh>
                              <TxTh numeric>{t("Votes")}</TxTh>
                              <TxTh>{t("Sources")}</TxTh>
                              <TxTh align="right">{t("History")}</TxTh>
                            </tr>
                          </thead>
                          <tbody>
                            {resonanceView.rows.map(row => (
                              <tr key={row.instrumentId} className="rec-row" onClick={() => jumpToInstrument(row.instrumentId)}>
                                <TxTd className="rec-code">{row.symbol ?? row.instrumentId}</TxTd>
                                <TxTd className="rec-name">{row.name ?? "—"}</TxTd>
                                <TxTd numeric>
                                  <span className="rec-badge" data-tone={row.votes > 1 ? "select" : undefined}>
                                    {row.votes}
                                  </span>
                                </TxTd>
                                <TxTd className="tx-cell-wrap">
                                  <div className="rec-chips">
                                    {row.sources.map((src, idx) => {
                                      const summary = sourceSummary(src, resChannel === "watch" ? "watch" : undefined);
                                      return (
                                        <span key={idx} className="rec-chip" title={summary.title}>
                                          {summary.label}
                                        </span>
                                      );
                                    })}
                                  </div>
                                </TxTd>
                                <TxTd align="right">
                                  <TxButton
                                    size="sm"
                                    variant="quiet"
                                    onClick={event => { event.stopPropagation(); jumpToInstrument(row.instrumentId); }}
                                  >
                                    {t("Lookup")}
                                  </TxButton>
                                </TxTd>
                              </tr>
                            ))}
                          </tbody>
                        </TxTable>
                      </div>
                    )}
                  </>
                ) : (
                  <pre className="rec-json">{JSON.stringify(resonanceView.raw, null, 2)}</pre>
                )
              )}
            </div>
          </div>
        </div>
      )}

      {/* Sub-view 3: Instrument History Lookup (loose rendering) */}
      {subView === "instrument" && (
        <div className="rec-body">
          <div className="rec-filter-bar">
            <TxField label={t("Stock code or name")}>
              <TxInput
                className="rec-query-input"
                value={lookupInstrumentId}
                placeholder={t("e.g. 002032, 002032.SZ or 苏泊尔")}
                onChange={e => onLookupInstrumentId(e.target.value)}
              />
            </TxField>
            <TxField label={t("From")} error={isIsoDate(instFrom) ? undefined : t("Use YYYY-MM-DD")}>
              <TxInput className="rec-date-input" type="date" value={instFrom} onChange={e => setInstFrom(e.target.value)} />
            </TxField>
            <TxField label={t("To")} error={isIsoDate(instTo) ? undefined : t("Use YYYY-MM-DD")}>
              <TxInput className="rec-date-input" type="date" value={instTo} onChange={e => setInstTo(e.target.value)} />
            </TxField>
            <TxField label={t("Channel")}>
              <TxSelect
                className="rec-select-compact"
                aria-label={t("Lookup channel")}
                value={instChannel}
                onChange={e => setInstChannel(e.target.value as "watch" | "decision")}
              >
                <option value="watch">{channelLabel("watch")}</option>
                <option value="decision">{channelLabel("decision")}</option>
              </TxSelect>
            </TxField>
            <TxField label={t("Mode")}>
              <TxSelect
                className="rec-select-compact"
                aria-label={t("Lookup mode")}
                value={instMode}
                onChange={e => setInstMode(e.target.value as Mode)}
              >
                <option value="forward">{t("Forward")}</option>
                <option value="replay">{t("Historical replay")}</option>
              </TxSelect>
            </TxField>
            <TxButton
              size="sm"
              variant="primary"
              loading={instLoading}
              disabled={!lookupInstrumentId.trim() || !isIsoDate(instFrom) || !isIsoDate(instTo)}
              onClick={() => void queryInstrument()}
            >
              <TxIcon name="search" />
              {t("Query history")}
            </TxButton>
          </div>
          <div className="rec-scroll">
            <div className="rec-pad">
              {instError && (
                <TxAlert
                  tone="failed"
                  title={instError.permission ? t("Permission denied") : t("Stock lookup failed")}
                  actions={<TxButton size="sm" onClick={() => void queryInstrument()}>{t("Retry")}</TxButton>}
                >
                  {instError.message}
                  {instError.traceId ? ` (${instError.code} · ${instError.traceId})` : ""}
                </TxAlert>
              )}
              {!instFetched && !instLoading && !instError && (
                <TxEmpty
                  title={t("Stock history lookup")}
                  text={t("Enter a stock code (002032 or 002032.SZ), a stock name, or pick a stock from the Today view to see when it entered or left the list.")}
                />
              )}
              {instLoading && (
                <div className="rec-skeleton-wrap" aria-busy="true">
                  <TxSkeleton width="35%" />
                  <TxSkeleton width="100%" />
                  <TxSkeleton width="92%" />
                </div>
              )}
              {instFetched && !instLoading && !instError && (
                instrumentView.structured ? (
                  <>
                    <div className="rec-subbar">
                      <TxCheckbox
                        label={t("Show selected days only")}
                        checked={instSelectedOnly}
                        onCheckedChange={setInstSelectedOnly}
                      />
                      <span className="rec-sub">
                        {t("Days without a recorded sample are marked no sample and are never treated as exits.")}
                      </span>
                    </div>
                    {visibleInstrumentDays.length === 0 ? (
                      <TxEmpty
                        title={t("No matching dates")}
                        text={instSelectedOnly
                          ? t("This instrument was not selected during {from} to {to}.", { from: instFrom, to: instTo })
                          : t("No records returned for {from} to {to}.", { from: instFrom, to: instTo })}
                      />
                    ) : (
                      <div className="rec-table-wrap">
                        <TxTable density="compact" stickyHead>
                          <thead>
                            <tr>
                              <TxTh>{t("Date")}</TxTh>
                              <TxTh>{t("Status")}</TxTh>
                              <TxTh numeric>{t("Votes")}</TxTh>
                              <TxTh>{t("Strategy rankings")}</TxTh>
                              <TxTh>{t("Absent")}</TxTh>
                            </tr>
                          </thead>
                          <tbody>
                            {visibleInstrumentDays.map(day => (
                              <tr key={day.sessionDate}>
                                <TxTd className="tx-num">{day.sessionDate}</TxTd>
                                <TxTd>
                                  <span
                                    className="rec-badge"
                                    data-tone={day.status === "selected" ? "select" : day.status === "no_sample" ? "warn" : "muted"}
                                  >
                                    {instrumentDayStatusLabel(day.status)}
                                  </span>
                                </TxTd>
                                <TxTd numeric>{day.votes}</TxTd>
                                <TxTd className="tx-cell-wrap">
                                  {day.sources.length === 0 ? "—" : (
                                    <div className="rec-chips">
                                      {day.sources.map((src, idx) => {
                                        const summary = sourceSummary(src, instChannel === "watch" ? "watch" : undefined);
                                        return (
                                          <span key={idx} className="rec-chip" title={summary.title}>
                                            {summary.label}
                                          </span>
                                        );
                                      })}
                                    </div>
                                  )}
                                </TxTd>
                                <TxTd className="rec-sub">{day.absent.length || "—"}</TxTd>
                              </tr>
                            ))}
                          </tbody>
                        </TxTable>
                      </div>
                    )}
                  </>
                ) : (
                  <pre className="rec-json">{JSON.stringify(instrumentView.raw, null, 2)}</pre>
                )
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
