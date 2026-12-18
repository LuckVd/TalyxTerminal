import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import {
  TxAlert, TxButton, TxDetails, TxEmpty, TxIcon, TxIconButton, TxSkeleton, TxStatus, TxTabs,
  type ModuleContext,
} from "@talyx/sdk";
import { errorInfo, recommendationApi } from "./api";
import { t } from "./i18n";
import {
  channelBindingId, channelHistory, createRequestId, initialRecipeTargetState, isBusy, recipeHasHistoryBinding,
  recipeTargetReducer, resolveDisplayedSummary, runRequest, stamp,
  type Binding, type Channel, type Dashboard, type Recipe, type Snapshot, type Summary,
} from "./model";
import { TodayView } from "./TodayView";
import { HistoryView, type HistorySubView } from "./HistoryView";
import { ManageView } from "./ManageView";

export type PanelTab = "today" | "history" | "manage";

export interface SavedPanelState {
  tab?: PanelTab;
  recipeId?: string;
  channel?: Channel;
  snapshotId?: string | null;
  splitWidth?: number;
  historySubView?: HistorySubView;
  lookupInstrumentId?: string;
}

export function readSavedState(raw: unknown): SavedPanelState {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const obj = raw as Record<string, unknown>;
  const tab = obj.tab === "today" || obj.tab === "history" || obj.tab === "manage" ? obj.tab : undefined;
  const channel = obj.channel === "watch" || obj.channel === "decision" || obj.channel === "simulation" ? obj.channel : undefined;
  const historySubView = obj.historySubView === "snapshots" || obj.historySubView === "resonance" || obj.historySubView === "instrument"
    ? obj.historySubView : undefined;
  return {
    tab,
    recipeId: typeof obj.recipeId === "string" ? obj.recipeId : undefined,
    channel,
    snapshotId: typeof obj.snapshotId === "string" ? obj.snapshotId : null,
    splitWidth: typeof obj.splitWidth === "number" && Number.isFinite(obj.splitWidth) ? obj.splitWidth : undefined,
    historySubView,
    lookupInstrumentId: typeof obj.lookupInstrumentId === "string" ? obj.lookupInstrumentId : undefined,
  };
}

interface RecommendationPanelProps {
  ctx: ModuleContext;
  stateRef: { current: SavedPanelState };
}

export function RecommendationPanel({ ctx, stateRef }: RecommendationPanelProps) {
  const api = useMemo(() => recommendationApi(ctx), [ctx]);
  const rootRef = useRef<HTMLDivElement>(null);

  const [tab, setTab] = useState<PanelTab>(stateRef.current.tab ?? "today");
  const [recipeId, setRecipeId] = useState<string>(stateRef.current.recipeId ?? "");
  const [channel, setChannel] = useState<Channel>(stateRef.current.channel ?? "watch");
  const [selectedSnapshotId, setSelectedSnapshotId] = useState<string | null>(stateRef.current.snapshotId ?? null);
  const [splitWidth, setSplitWidth] = useState<number>(stateRef.current.splitWidth ?? 360);
  const [historySubView, setHistorySubView] = useState<HistorySubView>(stateRef.current.historySubView ?? "snapshots");
  const [lookupInstrumentId, setLookupInstrumentId] = useState<string>(stateRef.current.lookupInstrumentId ?? "");
  const [lookupSeq, setLookupSeq] = useState(0);
  const [narrow, setNarrow] = useState(false);

  const [dashboard, setDashboard] = useState<Dashboard | null>(null);
  const dashboardLoadedRef = useRef(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<{ code: string; message: string; traceId?: string; permission: boolean } | null>(null);
  const [refreshError, setRefreshError] = useState<{ code: string; message: string; atMs: number } | null>(null);
  const lastOkAtRef = useRef<number>(0);
  const lastRefreshAtRef = useRef<number>(0);
  const [actionError, setActionError] = useState<{ code: string; message: string; traceId?: string } | null>(null);
  const [targetState, dispatchTarget] = useReducer(recipeTargetReducer, initialRecipeTargetState);
  const targetSeqRef = useRef(0);
  const [targetRefreshTick, setTargetRefreshTick] = useState(0);
  const [actionBusy, setActionBusy] = useState(false);

  const snapshotCache = useRef<Map<string, Snapshot>>(new Map());
  const [activeSnapshot, setActiveSnapshot] = useState<Snapshot | null>(null);
  const [snapshotLoading, setSnapshotLoading] = useState(false);
  const [snapshotError, setSnapshotError] = useState<{ code: string; message: string; traceId?: string } | null>(null);

  const hasBusyJobs = useRef(false);

  // Sync panel state for captureState()
  useEffect(() => {
    stateRef.current = { tab, recipeId, channel, snapshotId: selectedSnapshotId, splitWidth, historySubView, lookupInstrumentId };
    ctx.panel?.stateChanged({ derived: true });
  }, [ctx, stateRef, tab, recipeId, channel, selectedSnapshotId, splitWidth, historySubView, lookupInstrumentId]);

  // Responsive container-width detection for single-column mobile / narrow pane mode
  useEffect(() => {
    const el = rootRef.current;
    if (!el) return;
    const measure = () => {
      const width = el.getBoundingClientRect().width;
      if (width > 0) setNarrow(width < 760);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const refreshDashboard = useCallback(async (quiet = false) => {
    if (!quiet && !dashboardLoadedRef.current) setLoading(true);
    try {
      const next = await api.dashboard();
      dashboardLoadedRef.current = true;
      setDashboard(next);
      // Every successful dashboard refresh (poll, visibility resume, manual refresh) also refreshes the run target.
      setTargetRefreshTick(tick => tick + 1);
      setLoadError(null);
      setRefreshError(null);
      lastOkAtRef.current = Date.now();
      lastRefreshAtRef.current = Date.now();
      hasBusyJobs.current = next.jobs.some(isBusy);
      setRecipeId(prev => (prev && next.recipes.some(r => r.recipeId === prev)) ? prev : (next.recipes[0]?.recipeId ?? ""));
    } catch (error) {
      const info = errorInfo(error);
      if (dashboardLoadedRef.current) {
        setRefreshError({ code: info.code, message: info.message, atMs: lastOkAtRef.current });
      } else {
        setLoadError(info);
      }
    } finally {
      setLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void refreshDashboard();
    let hidden = !ctx.visible.get();
    const IDLE_POLL_MS = 30000;
    const stopPoll = ctx.setInterval(() => {
      if (hidden) return;
      const idle = !hasBusyJobs.current;
      if (idle && Date.now() - lastRefreshAtRef.current < IDLE_POLL_MS) return;
      void refreshDashboard(true);
    }, 2500);
    const stopVisible = ctx.visible.watch(visible => {
      if (visible && hidden) void refreshDashboard(true);
      hidden = !visible;
    });
    return () => {
      stopPoll();
      stopVisible();
    };
  }, [ctx]);

  useEffect(() => {
    if (!dashboard || !recipeId) {
      targetSeqRef.current += 1;
      dispatchTarget({ type: "reset" });
      return;
    }
    const seq = ++targetSeqRef.current;
    dispatchTarget({ type: "start", seq, recipeId });
    let cancelled = false;
    api.recipeTarget(recipeId).then(target => {
      if (cancelled) return;
      dispatchTarget({ type: "success", seq, recipeId, target });
    }).catch(error => {
      if (cancelled) return;
      dispatchTarget({ type: "failure", seq, recipeId, message: errorInfo(error).message });
    });
    return () => { cancelled = true; };
  }, [api, dashboard?.today, recipeId, targetRefreshTick]);

  const loadSnapshotCached = useCallback(async (snapshotId: string): Promise<Snapshot> => {
    const cached = snapshotCache.current.get(snapshotId);
    if (cached) return cached;
    const loaded = await api.snapshot(snapshotId);
    snapshotCache.current.set(snapshotId, loaded);
    return loaded;
  }, [api]);

  // Resolve which snapshot ID the Today view should display
  const resolvedTodaySummary: Summary | undefined = useMemo(() => {
    if (!dashboard) return undefined;
    const activeRecipe = dashboard.recipes.find(r => r.recipeId === recipeId) ?? dashboard.recipes[0];
    const bindingId = channelBindingId(activeRecipe, channel, dashboard.bindings, dashboard.history);
    const rows = channelHistory(dashboard.history, bindingId, channel);
    return resolveDisplayedSummary(dashboard.history, rows, channel, bindingId, selectedSnapshotId);
  }, [dashboard, recipeId, channel, selectedSnapshotId]);

  const loadTodaySnapshot = useCallback(async (snapshotId: string) => {
    setSnapshotLoading(true);
    setSnapshotError(null);
    try {
      const snap = await loadSnapshotCached(snapshotId);
      setActiveSnapshot(snap);
    } catch (error) {
      setActiveSnapshot(null);
      setSnapshotError(errorInfo(error));
    } finally {
      setSnapshotLoading(false);
    }
  }, [loadSnapshotCached]);

  useEffect(() => {
    if (!resolvedTodaySummary) {
      setActiveSnapshot(null);
      setSnapshotError(null);
      setSnapshotLoading(false);
      return;
    }
    void loadTodaySnapshot(resolvedTodaySummary.snapshotId);
  }, [resolvedTodaySummary?.snapshotId, loadTodaySnapshot]);

  useEffect(() => {
    if (!dashboard || channel === "watch") return;
    const active = dashboard.recipes.find(r => r.recipeId === recipeId) ?? dashboard.recipes[0];
    if (!recipeHasHistoryBinding(active, dashboard.bindings)) setChannel("watch");
  }, [dashboard, recipeId, channel]);

  const handleSelectRecipe = (nextRecipeId: string) => {
    setRecipeId(nextRecipeId);
    setSelectedSnapshotId(null);
    const nextRecipe = dashboard?.recipes.find(r => r.recipeId === nextRecipeId);
    if (channel !== "watch" && dashboard && !recipeHasHistoryBinding(nextRecipe, dashboard.bindings)) {
      setChannel("watch");
    }
  };

  const handleSelectChannel = (nextChannel: Channel) => {
    setChannel(nextChannel);
    setSelectedSnapshotId(null);
  };

  const handleStartRun = async (recipe: Recipe, mode: "replay" | "forward", sessionDate: string) => {
    setActionBusy(true);
    setActionError(null);
    try {
      const binding = dashboard?.bindings.find(b => b.bindingId === recipe.bindingId);
      const body = runRequest(recipe, binding, mode, sessionDate, createRequestId());
      const job = await api.startRun(body);
      hasBusyJobs.current = hasBusyJobs.current || isBusy(job);
      await refreshDashboard(true);
      if (job.result?.snapshotId) {
        snapshotCache.current.delete(job.result.snapshotId);
        setSelectedSnapshotId(job.result.snapshotId);
      }
    } catch (error) {
      setActionError(errorInfo(error));
    } finally {
      setActionBusy(false);
    }
  };

  const handleCancelJob = async (jobId: string) => {
    setActionBusy(true);
    setActionError(null);
    try {
      await api.cancelRun(jobId);
      await refreshDashboard(true);
    } catch (error) {
      setActionError(errorInfo(error));
    } finally {
      setActionBusy(false);
    }
  };

  const handleToggleBinding = async (binding: Binding, enable: boolean) => {
    setActionBusy(true);
    setActionError(null);
    try {
      if (enable) {
        await api.enableBinding(binding.bindingId, binding.currentRevision);
      } else {
        await api.pauseBinding(binding.bindingId, binding.currentRevision);
      }
      await refreshDashboard(true);
    } catch (error) {
      setActionError(errorInfo(error));
    } finally {
      setActionBusy(false);
    }
  };

  const handleSetNotifications = async (enabled: boolean) => {
    setActionError(null);
    try {
      const res = await api.setNotifications(enabled);
      setDashboard(prev => prev ? { ...prev, notifications: res.notifications } : prev);
    } catch (error) {
      setActionError(errorInfo(error));
    }
  };

  const handleOpenSummaryInToday = (summary: Summary) => {
    const matchedRecipe = dashboard?.recipes.find(
      r => r.bindingId === summary.bindingId || r.historyBindingId === summary.bindingId,
    );
    if (matchedRecipe) setRecipeId(matchedRecipe.recipeId);
    setChannel(summary.channel);
    setSelectedSnapshotId(summary.snapshotId);
    setTab("today");
  };

  const handleOpenSnapshotId = (snapshotId: string) => {
    const matched = dashboard?.history.find(row => row.snapshotId === snapshotId);
    if (matched) {
      handleOpenSummaryInToday(matched);
      return;
    }
    setSelectedSnapshotId(snapshotId);
    setTab("today");
  };

  const handleLookupInstrument = (instrumentId: string) => {
    setLookupInstrumentId(instrumentId);
    setLookupSeq(seq => seq + 1);
    setHistorySubView("instrument");
    setTab("history");
  };

  const busyCount = dashboard?.jobs.filter(isBusy).length ?? 0;
  const blockedCount = dashboard?.unresolvedCount ?? dashboard?.jobs.filter(j => j.state === "blocked" || j.state === "failed").length ?? 0;

  return (
    <div ref={rootRef} className="rec-root">
      <div className="rec-nav">
        <TxTabs<PanelTab>
          value={tab}
          onChange={setTab}
          label={t("Daily picks")}
          options={[
            { value: "today", label: t("Picks") },
            {
              value: "manage",
              label: t("My strategies"),
              marked: blockedCount > 0 ? t("{count} items need attention", { count: blockedCount }) : undefined,
            },
            { value: "history", label: t("History") },
          ]}
        />
        <div className="rec-nav-end">
          {busyCount > 0 && <TxStatus tone="busy" label={t("{count} running", { count: busyCount })} />}
          {blockedCount > 0 && tab !== "manage" && (
            <TxButton size="sm" variant="quiet" onClick={() => setTab("manage")}>
              <TxIcon name="alert" />
              {t("{count} items need attention", { count: blockedCount })}
            </TxButton>
          )}
          <TxIconButton
            size="sm"
            variant="tool"
            icon="refresh"
            label={t("Refresh dashboard")}
            onClick={() => void refreshDashboard(true)}
          />
        </div>
      </div>

      {refreshError && (
        <div className="rec-banner">
          <TxAlert
            tone="failed"
            title={t("Refresh failed — showing data from {time}", { time: refreshError.atMs ? stamp(refreshError.atMs) : "—" })}
            actions={<TxButton size="sm" variant="quiet" onClick={() => void refreshDashboard(true)}>{t("Retry")}</TxButton>}
          >
            {refreshError.message} ({refreshError.code})
          </TxAlert>
        </div>
      )}
      {actionError && (
        <div className="rec-banner">
          <TxAlert
            tone="failed"
            title={t("Action failed")}
            actions={
              <TxButton size="sm" variant="quiet" onClick={() => setActionError(null)}>
                {t("Dismiss")}
              </TxButton>
            }
          >
            {actionError.message}
            {actionError.traceId ? ` (${actionError.code} · ${actionError.traceId})` : ` (${actionError.code})`}
          </TxAlert>
        </div>
      )}

      {loading && !dashboard ? (
        <div className="rec-skeleton-wrap" aria-busy="true" aria-label={t("Loading daily picks")}>
          <TxSkeleton width="36%" />
          <TxSkeleton width="100%" />
          <TxSkeleton width="100%" />
          <TxSkeleton width="90%" />
          <TxSkeleton width="78%" />
        </div>
      ) : loadError && !dashboard ? (
        <div className="rec-center">
          {loadError.permission ? (
            <TxEmpty
              title={t("No permission to view daily picks")}
              text={t("This workspace session is not authorized to access recommendation data ({code}).", { code: loadError.code })}
              action={
                <TxButton size="sm" onClick={() => void refreshDashboard()}>
                  <TxIcon name="refresh" />
                  {t("Retry")}
                </TxButton>
              }
            />
          ) : (
            <div className="rec-pad">
              <TxAlert
                tone="failed"
                title={t("Could not load daily picks dashboard")}
                actions={<TxButton size="sm" onClick={() => void refreshDashboard()}>{t("Retry")}</TxButton>}
              >
                {loadError.message}
              </TxAlert>
              <TxDetails>
                {`code=${loadError.code}${loadError.traceId ? `\ntraceId=${loadError.traceId}` : ""}` /* i18n-ignore */}
              </TxDetails>
            </div>
          )}
        </div>
      ) : dashboard ? (
        <>
          {tab === "today" && (
            <TodayView
              dashboard={dashboard}
              recipeId={recipeId}
              onSelectRecipe={handleSelectRecipe}
              channel={channel}
              onSelectChannel={handleSelectChannel}
              selectedSnapshotId={selectedSnapshotId}
              onSelectSnapshot={setSelectedSnapshotId}
              snapshot={activeSnapshot}
              snapshotLoading={snapshotLoading}
              snapshotError={snapshotError}
              onRetrySnapshot={() => {
                if (resolvedTodaySummary) {
                  snapshotCache.current.delete(resolvedTodaySummary.snapshotId);
                  void loadTodaySnapshot(resolvedTodaySummary.snapshotId);
                }
              }}
              onStartRun={handleStartRun}
              onCancelJob={handleCancelJob}
              onToggleBinding={handleToggleBinding}
              actionBusy={actionBusy}
              splitWidth={splitWidth}
              onSplitWidth={setSplitWidth}
              narrow={narrow}
              onLookupInstrument={handleLookupInstrument}
              onOpenManage={() => setTab("manage")}
              targetInfo={targetState.recipeId === recipeId ? targetState.target : null}
              targetLoading={targetState.loading || (Boolean(recipeId) && targetState.recipeId !== recipeId)}
              targetError={targetState.recipeId === recipeId ? targetState.error : null}
            />
          )}
          {tab === "history" && (
            <HistoryView
              ctx={ctx}
              dashboard={dashboard}
              subView={historySubView}
              onSubView={setHistorySubView}
              lookupInstrumentId={lookupInstrumentId}
              lookupSeq={lookupSeq}
              onLookupInstrumentId={setLookupInstrumentId}
              loadSnapshot={loadSnapshotCached}
              onOpenInToday={handleOpenSummaryInToday}
              splitWidth={splitWidth}
              onSplitWidth={setSplitWidth}
              narrow={narrow}
            />
          )}
          {tab === "manage" && (
            <ManageView
              ctx={ctx}
              dashboard={dashboard}
              actionBusy={actionBusy}
              onToggleBinding={handleToggleBinding}
              onStartRun={handleStartRun}
              onCancelJob={handleCancelJob}
              onSetNotifications={handleSetNotifications}
              onRefreshDashboard={() => refreshDashboard(true)}
              onOpenSnapshotId={handleOpenSnapshotId}
            />
          )}
        </>
      ) : null}
    </div>
  );
}
