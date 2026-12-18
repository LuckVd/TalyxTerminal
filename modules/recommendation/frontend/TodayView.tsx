import { useEffect, useMemo } from "react";
import {
  TxButton, TxEmpty, TxIcon, TxIconButton, TxSegmented, TxSelect, TxSkeleton, TxStatus, TxSwitch, TxAlert,
} from "@talyx/sdk";
import { t } from "./i18n";
import {
  activationLabel, blockingCodeLabel, blockingNextStep, channelLabel, jobPhaseLabel, modeLabel,
  outcomeLabel, shortStrategyName, strategyRationaleText,
} from "./labels";
import {
  bestSnapshot, channelBindingId, channelHistory, isBusy, isLiveSnapshot, latestGap,
  recipeHasHistoryBinding, resolveDisplayedSummary, sortSummariesNewest, stamp, todayPrimaryAction,
  type Binding, type Channel, type Dashboard, type Job, type Recipe, type Snapshot, type Summary,
} from "./model";
import { SnapshotBoard } from "./SnapshotBoard";

interface TodayViewProps {
  dashboard: Dashboard;
  recipeId: string;
  onSelectRecipe: (recipeId: string) => void;
  channel: Channel;
  onSelectChannel: (channel: Channel) => void;
  selectedSnapshotId: string | null;
  onSelectSnapshot: (snapshotId: string | null) => void;
  snapshot: Snapshot | null;
  snapshotLoading: boolean;
  snapshotError: { code: string; message: string; traceId?: string } | null;
  onRetrySnapshot: () => void;
  onStartRun: (recipe: Recipe, mode: "replay" | "forward", sessionDate: string) => Promise<void>;
  onCancelJob: (jobId: string) => Promise<void>;
  onToggleBinding: (binding: Binding, enable: boolean) => Promise<void>;
  actionBusy: boolean;
  splitWidth: number;
  onSplitWidth: (width: number) => void;
  narrow: boolean;
  onLookupInstrument: (instrumentId: string) => void;
  onOpenManage: () => void;
  targetInfo?: { recipeId?: string; sessionDate?: string | null; status?: string; realtime?: boolean } | null;
  targetLoading?: boolean;
  targetError?: string | null;
}

function jobProgressText(job: Job): string {
  const progress = job.progress ?? {};
  const phase = jobPhaseLabel(progress.phase || job.stage);
  if (job.state === "queued") {
    return job.queuePosition
      ? `${t("Queued (position {position})", { position: job.queuePosition })}`
      : t("Waiting in queue");
  }
  if (progress.done != null && progress.total != null) {
    return `${phase} ${progress.done}/${progress.total}`;
  }
  return progress.message || phase;
}

function isFutureMs(ms?: number | null, nowIso?: string): boolean {
  if (ms == null || !Number.isFinite(ms)) return false;
  const now = nowIso ? Date.parse(nowIso) : Date.now();
  return Number.isFinite(now) ? ms > now : ms > Date.now();
}

export function TodayView({
  dashboard, recipeId, onSelectRecipe, channel, onSelectChannel,
  selectedSnapshotId, onSelectSnapshot, snapshot, snapshotLoading, snapshotError, onRetrySnapshot,
  onStartRun, onCancelJob, onToggleBinding, actionBusy, splitWidth, onSplitWidth, narrow,
  onLookupInstrument, onOpenManage, targetInfo, targetLoading, targetError,
}: TodayViewProps) {
  const recipes = dashboard.recipes;
  const activeRecipe = useMemo(
    () => recipes.find(r => r.recipeId === recipeId) ?? recipes[0],
    [recipes, recipeId],
  );
  const bindingMap = useMemo(
    () => new Map(dashboard.bindings.map(b => [b.bindingId, b])),
    [dashboard.bindings],
  );
  const watchBinding = activeRecipe ? bindingMap.get(activeRecipe.bindingId) : undefined;
  const hasHistoryBinding = useMemo(
    () => recipeHasHistoryBinding(activeRecipe, dashboard.bindings),
    [activeRecipe, dashboard.bindings],
  );
  const activeBindingId = useMemo(
    () => channelBindingId(activeRecipe, channel, dashboard.bindings, dashboard.history),
    [activeRecipe, channel, dashboard.bindings, dashboard.history],
  );
  const channelSummaries = useMemo(
    () => channelHistory(dashboard.history, activeBindingId, channel),
    [dashboard.history, activeBindingId, channel],
  );
  const defaultSummary = useMemo(() => bestSnapshot(channelSummaries), [channelSummaries]);
  const shownSummary: Summary | undefined = useMemo(
    () => resolveDisplayedSummary(dashboard.history, channelSummaries, channel, activeBindingId, selectedSnapshotId),
    [dashboard.history, channelSummaries, channel, activeBindingId, selectedSnapshotId],
  );

  const activeBackfill = useMemo(
    () => dashboard.backfills?.find(item => activeRecipe && item.bindingId === activeRecipe.bindingId && item.state === "pending"),
    [dashboard.backfills, activeRecipe],
  );
  const activeBusyJob: Job | undefined = useMemo(
    () => dashboard.jobs.find(job => activeRecipe && job.bindingId === activeRecipe.bindingId && isBusy(job)),
    [dashboard.jobs, activeRecipe],
  );
  const gapJob = useMemo(
    () => activeRecipe && channel === "watch"
      ? latestGap(dashboard.jobs, activeRecipe.bindingId, shownSummary)
      : undefined,
    [dashboard.jobs, activeRecipe, channel, shownSummary],
  );
  const newerAvailable = Boolean(
    selectedSnapshotId && defaultSummary && shownSummary && defaultSummary.snapshotId !== shownSummary.snapshotId
    && defaultSummary.sessionDate >= shownSummary.sessionDate
    && sortSummariesNewest([defaultSummary, shownSummary])[0]?.snapshotId === defaultSummary.snapshotId,
  );

  useEffect(() => {
    if (channel !== "watch" && !hasHistoryBinding) onSelectChannel("watch");
  }, [channel, hasHistoryBinding, onSelectChannel]);

  const currentIdx = shownSummary
    ? channelSummaries.findIndex(item => item.snapshotId === shownSummary.snapshotId)
    : -1;

  const rosterRows = useMemo(() => recipes.map(recipe => {
    const binding = bindingMap.get(recipe.bindingId);
    const watchRows = channelHistory(dashboard.history, recipe.bindingId, "watch");
    const best = bestSnapshot(watchRows);
    const busy = dashboard.jobs.find(job => job.bindingId === recipe.bindingId && isBusy(job));
    const gap = latestGap(dashboard.jobs, recipe.bindingId, best);
    const hardGap = gap && !gap.result?.waitingMarket;
    return { recipe, binding, best, busy, gap: hardGap ? gap : undefined };
  }), [recipes, bindingMap, dashboard.history, dashboard.jobs]);

  const live = shownSummary ? isLiveSnapshot(shownSummary, dashboard.today) : false;
  const verified = Boolean(watchBinding?.verified);
  const autoEnabled = watchBinding?.activation === "enabled";
  const workState = activeRecipe ? dashboard.workStates?.[activeRecipe.bindingId] : undefined;
  const isWaitingGap = Boolean(gapJob && gapJob.state === "blocked" && gapJob.result?.waitingMarket);
  const isHardGap = Boolean(gapJob && !isWaitingGap);

  const statusPill = useMemo((): { tone: string; text: string } => {
    if (activeBusyJob) {
      return { tone: "busy", text: jobProgressText(activeBusyJob) };
    }
    if (isHardGap) return { tone: "warn", text: t("Needs attention") };
    if (!verified) return { tone: "muted", text: t("Trial run required") };
    if (shownSummary?.tentative) return { tone: "warn", text: t("Tentative") };
    if (shownSummary && (shownSummary.revisionKind === "data_revision" || shownSummary.realtime === false)) {
      return { tone: "replay", text: t("Historical revision") };
    }
    if (shownSummary && live) return { tone: "live", text: t("Live today") };
    if (shownSummary) {
      return {
        tone: "replay",
        text: shownSummary.mode === "forward" && shownSummary.validity === "current"
          ? t("Previous period") : t("Historical replay"),
      };
    }
    if (!autoEnabled) return { tone: "muted", text: t("Paused") };
    const session = workState?.session;
    if (session === "waiting_market") return { tone: "muted", text: t("Waiting for market close") };
    if (session === "closed") return { tone: "muted", text: t("Market closed") };
    if (session === "calendar_unknown") return { tone: "warn", text: t("Trading calendar unavailable") };
    return { tone: "muted", text: t("Not generated") };
  }, [activeBusyJob, isHardGap, verified, autoEnabled, workState, shownSummary, live]);

  const action = todayPrimaryAction({
    verified,
    targetInfo,
    targetLoading,
    targetError,
    busy: Boolean(activeBusyJob),
  });
  const primaryAction = () => {
    if (!activeRecipe || !action.enabled) return;
    if (action.kind === "trial") {
      void onStartRun(activeRecipe, "replay", "");
    } else if (action.kind === "generate") {
      // Submit the exact target day shown on the button so the actual run date and label never diverge.
      void onStartRun(activeRecipe, "forward", action.sessionDate);
    }
  };
  const primaryLabel =
    action.kind === "trial" ? t("Trial run")
      : action.kind === "generate"
        ? (action.sessionDate ? t("Generate {date} list", { date: action.sessionDate }) : t("Generate today's list"))
        : action.kind === "loading" ? t("Resolving target trading day…")
          : action.kind === "waiting" ? t("Waiting for market close")
            : action.kind === "closed" ? t("Market closed")
              : action.kind === "unavailable" ? t("Target date unavailable")
                : t("Running");

  const snapPayload = snapshot?.payload;
  const coverageText = snapPayload && channel === "watch"
    ? `${snapPayload.rankedCount ?? (snapPayload.ranking?.length ?? "—")}/${snapPayload.universeCount ?? "—"}`
    : null;
  const lastUpdated = shownSummary ? stamp(shownSummary.publishedAtMs) : (snapshot ? stamp(snapshot.publishedAtMs) : null);
  const matchingBackfill = activeBackfill && (!gapJob || activeBackfill.sessionDate === gapJob.sessionDate)
    ? activeBackfill : undefined;
  const noticeBackfillTime = matchingBackfill && isFutureMs(matchingBackfill.nextAtMs, dashboard.now)
    ? stamp(matchingBackfill.nextAtMs) : null;
  const showBackfillNotice = Boolean(
    activeBackfill && (activeBackfill.lastError || (activeBackfill.missingStocks?.length ?? 0) > 0),
  );

  if (recipes.length === 0) {
    return (
      <div className="rec-center">
        <TxEmpty
          title={t("No recommendation recipes registered")}
          text={t("This workspace has no daily watch recipes configured yet. Check the Manage tab to inspect Quant run sources.")}
          action={<TxButton variant="primary" size="sm" onClick={onOpenManage}>{t("Open Manage")}</TxButton>}
        />
      </div>
    );
  }

  // Unified single-slot notice strip (at most ONE notice ever renders between toolbar and Split)
  const renderNotice = () => {
    if (activeBusyJob) {
      return (
        <div className="rec-notice rec-notice-row" data-tone="info" role="status">
          <TxStatus tone="busy" label={jobProgressText(activeBusyJob)} />
          <span className="rec-sub">
            {activeBusyJob.progress?.updatedAtMs ? `${t("Last progress")} ${stamp(activeBusyJob.progress.updatedAtMs)}` : ""}
            {activeBusyJob.queuePosition ? ` · ${t("Queue position {position}", { position: activeBusyJob.queuePosition })}` : ""}
          </span>
          <span className="tx-spacer" />
          {activeBusyJob.cancellable && (
            <TxButton size="sm" variant="quiet" disabled={actionBusy} onClick={() => void onCancelJob(activeBusyJob.id)}>
              <TxIcon name="stop" />
              {t("Cancel")}
            </TxButton>
          )}
        </div>
      );
    }

    if (newerAvailable && defaultSummary) {
      return (
        <div className="rec-notice rec-notice-row" data-tone="watch" role="status">
          <TxIcon name="info" />
          <span className="rec-notice-title">{t("A new list is available for {date}", { date: defaultSummary.sessionDate })}</span>
          <span className="rec-sub">
            {t("You are viewing a fixed historical date ({date}); nothing jumps automatically.", { date: shownSummary?.sessionDate ?? "—" })}
          </span>
          <span className="tx-spacer" />
          <TxButton size="sm" variant="primary" onClick={() => onSelectSnapshot(null)}>
            {t("View new list")}
          </TxButton>
        </div>
      );
    }

    if (gapJob) {
      const missingList = gapJob.result?.missingSymbols ?? [];
      const totalMissing = gapJob.result?.missingCount ?? missingList.length;
      const nextStep = blockingNextStep(
        gapJob.result?.blockingCodes ?? [],
        gapJob.sessionDate,
        dashboard.suggestedReplayDate || dashboard.today,
      );
      const tone = isWaitingGap ? "info" : (gapJob.state === "blocked" ? "watch" : "failed");
      const headline = isWaitingGap
        ? t("Waiting for post-close market data ({date})", { date: gapJob.sessionDate })
        : gapJob.state === "blocked"
          ? t("Data gate blocked on {date} — no snapshot published, no exits reported", { date: gapJob.sessionDate })
          : t("Run failed on {date}", { date: gapJob.sessionDate });
      return (
        <div className="rec-notice" data-tone={tone}>
          <details className="rec-notice-details">
            <summary className="rec-notice-summary">
              <TxIcon name={isWaitingGap ? "history" : "alert"} />
              <span className="rec-notice-title">{headline}</span>
              {noticeBackfillTime && (
                <span className="rec-sub">
                  {"· "}
                  {t("Next auto backfill {time}", { time: noticeBackfillTime })}
                </span>
              )}
              {shownSummary && (
                <span className="rec-sub">
                  {"· "}
                  {shownSummary.tentative
                    ? t("Showing tentative list ({date}) below", { date: shownSummary.sessionDate })
                    : t("Showing prior snapshot ({date}) below", { date: shownSummary.sessionDate })}
                </span>
              )}
              <span className="tx-spacer" />
              <span className="rec-notice-toggle">{t("Details")}</span>
            </summary>
            <div className="rec-notice-body">
              {gapJob.result?.blockingCodes && gapJob.result.blockingCodes.length > 0 && (
                <div className="rec-chips">
                  {gapJob.result.blockingCodes.map(code => (
                    <span key={code} className="rec-chip" data-tone={isWaitingGap ? undefined : "warn"}>
                      {blockingCodeLabel(code)} ({code})
                    </span>
                  ))}
                </div>
              )}
              {missingList.length > 0 && (
                <div className="rec-notice-line">
                  {t("Missing symbols ({count}): {symbols}", {
                    count: totalMissing,
                    symbols: missingList.slice(0, 12).join(", "),
                  })}
                  {totalMissing > 12 ? ` …` : ""}
                </div>
              )}
              {gapJob.result?.message && (
                <div className="rec-notice-line">{gapJob.result.message}</div>
              )}
              {nextStep && (
                <div className="rec-notice-line rec-sub">{nextStep}</div>
              )}
              <div className="rec-action-row">
                <TxButton size="sm" variant="quiet" onClick={onOpenManage}>
                  {t("Inspect jobs")}
                </TxButton>
              </div>
            </div>
          </details>
        </div>
      );
    }

    if (!verified && activeRecipe) {
      return (
        <div className="rec-notice rec-notice-row" data-tone="info">
          <TxIcon name="info" />
          <span className="rec-sub">
            {t("Run a historical replay on {date} to verify this strategy, then enable automatic post-close updates.", {
              date: dashboard.suggestedReplayDate || dashboard.today,
            })}
          </span>
        </div>
      );
    }

    if (showBackfillNotice && activeBackfill) {
      const nextTime = isFutureMs(activeBackfill.nextAtMs, dashboard.now) ? stamp(activeBackfill.nextAtMs) : null;
      return (
        <div className="rec-notice" data-tone="info">
          <details className="rec-notice-details">
            <summary className="rec-notice-summary">
              <TxIcon name="history" />
              <span className="rec-notice-title">{t("Backfill pending for {date}", { date: activeBackfill.sessionDate })}</span>
              {nextTime && (
                <span className="rec-sub">
                  {"· "}
                  {t("Next auto backfill {time}", { time: nextTime })}
                </span>
              )}
              <span className="tx-spacer" />
              <span className="rec-notice-toggle">{t("Details")}</span>
            </summary>
            <div className="rec-notice-body">
              <div className="rec-notice-line">
                {t("Missing stocks are still being collected in the background. Next attempt: {time}.", {
                  time: activeBackfill.nextAtMs ? stamp(activeBackfill.nextAtMs) : "—",
                })}
                {activeBackfill.lastError ? ` · ${activeBackfill.lastError}` : ""}
              </div>
              <div className="rec-action-row">
                <TxButton size="sm" variant="quiet" onClick={onOpenManage}>
                  {t("Inspect jobs")}
                </TxButton>
              </div>
            </div>
          </details>
        </div>
      );
    }

    return null;
  };

  return (
    <div className="rec-body">
      {recipes.length > 1 && (
        <div className="rec-roster" role="tablist" aria-label={t("Strategy overview")}>
          {rosterRows.map(({ recipe, binding, best, busy, gap }) => {
            const isCurrent = activeRecipe?.recipeId === recipe.recipeId;
            const rowLive = best ? isLiveSnapshot(best, dashboard.today) : false;
            const dotTone = gap ? "warn" : busy ? "busy" : best ? (rowLive ? "live" : "replay") : "muted";
            const title = [
              shortStrategyName(recipe),
              best ? `${rowLive ? t("Live today") : t("Historical replay")} ${best.sessionDate}` : t("No snapshot yet"),
              activationLabel(binding?.activation),
              binding?.verified ? t("Verified") : t("Unverified"),
            ].filter(Boolean).join(" · ");
            return (
              <div
                key={recipe.recipeId}
                role="tab"
                tabIndex={0}
                aria-selected={isCurrent}
                title={title}
                className="rec-roster-row"
                data-active={isCurrent ? "true" : undefined}
                onClick={() => { if (!isCurrent) onSelectRecipe(recipe.recipeId); }}
                onKeyDown={event => {
                  if ((event.key === "Enter" || event.key === " ") && !isCurrent) {
                    event.preventDefault();
                    onSelectRecipe(recipe.recipeId);
                  }
                }}
              >
                <span className="rec-roster-dot" data-tone={dotTone} aria-hidden="true" />
                <span className="rec-roster-name">{shortStrategyName(recipe)}</span>
                <span className="rec-roster-date tx-num">{best?.sessionDate ?? "—"}</span>
              </div>
            );
          })}
        </div>
      )}

      {activeRecipe && (
        <div className="rec-bar" role="toolbar" aria-label={t("Daily picks controls")}>
          <div className="rec-bar-main">
            <h2
              className="rec-bar-title"
              title={[activeRecipe.strategyName, strategyRationaleText(activeRecipe)].filter(Boolean).join(" — ")}
            >
              {shortStrategyName(activeRecipe)}
            </h2>

            <span className="rec-bar-sep" aria-hidden="true" />

            <div className="rec-control-group">
              <TxIconButton
                size="sm"
                variant="outline"
                icon="arrow-left"
                label={t("Older session")}
                disabled={currentIdx < 0 || currentIdx >= channelSummaries.length - 1}
                onClick={() => {
                  const older = channelSummaries[currentIdx + 1];
                  if (older) onSelectSnapshot(older.snapshotId);
                }}
              />
              <TxSelect
                className="rec-select-date"
                aria-label={t("Trading session")}
                value={shownSummary?.snapshotId ?? ""}
                disabled={channelSummaries.length === 0}
                onChange={event => onSelectSnapshot(event.target.value || null)}
              >
                {channelSummaries.length === 0 ? (
                  <option value="">{t("No sessions")}</option>
                ) : (
                  channelSummaries.map(row => (
                    <option key={row.snapshotId} value={row.snapshotId}>
                      {`${row.sessionDate} · ${row.tentative
                        ? t("Tentative")
                        : row.revisionKind === "data_revision" || row.realtime === false
                          ? t("Historical revision")
                          : isLiveSnapshot(row, dashboard.today)
                            ? t("Live today")
                            : row.mode === "forward" && row.validity === "current"
                              ? t("Previous period")
                              : modeLabel(row.mode, row.validity)}`}
                    </option>
                  ))
                )}
              </TxSelect>
              <TxIconButton
                size="sm"
                variant="outline"
                icon="arrow-right"
                label={t("Newer session")}
                disabled={currentIdx <= 0}
                onClick={() => {
                  const newer = channelSummaries[currentIdx - 1];
                  if (newer) onSelectSnapshot(newer.snapshotId);
                }}
              />
            </div>

            <span
              className="rec-badge"
              data-tone={statusPill.tone}
              title={shownSummary?.tentative && snapPayload?.missingStocks?.length
                ? t("Missing {count} stock(s); see details in inspector", { count: snapPayload.missingStocks.length })
                : undefined}
            >
              {statusPill.text}
            </span>

            {hasHistoryBinding ? (
              <TxSegmented<Channel>
                size="sm"
                label={t("Snapshot channel")}
                value={channel}
                onChange={onSelectChannel}
                options={[
                  { value: "watch", label: channelLabel("watch") },
                  { value: "decision", label: channelLabel("decision") },
                  { value: "simulation", label: channelLabel("simulation") },
                ]}
              />
            ) : null}
          </div>

          <div className="rec-bar-actions">
            <div className="rec-bar-meta">
              {coverageText && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Coverage")}</span>
                  <span className="rec-meta-value tx-num">{coverageText}</span>
                </span>
              )}
              {lastUpdated && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Updated at")}</span>
                  <span className="rec-meta-value tx-num">{lastUpdated}</span>
                </span>
              )}
              {verified && targetLoading && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Run target")}</span>
                  <span className="rec-meta-value">{t("Resolving…")}</span>
                </span>
              )}
              {verified && targetError && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Run target")}</span>
                  <span className="rec-meta-warn">{t("Target date unavailable")}</span>
                </span>
              )}
              {verified && targetInfo?.sessionDate && (!shownSummary || targetInfo.sessionDate !== shownSummary.sessionDate) && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Run target")}</span>
                  <span className="rec-meta-value tx-num">{targetInfo.sessionDate}</span>
                </span>
              )}
            </div>

            <label className="rec-auto-switch">
              <span className="rec-meta-label">{t("Auto after close")}</span>
              <TxSwitch
                label={t("Auto after close")}
                hideLabel
                checked={autoEnabled}
                disabled={actionBusy || !verified || !watchBinding}
                onCheckedChange={enabled => {
                  if (watchBinding) void onToggleBinding(watchBinding, enabled);
                }}
              />
            </label>
            <TxButton
              variant="primary"
              size="sm"
              disabled={actionBusy || Boolean(activeBusyJob) || !activeRecipe || !action.enabled}
              loading={actionBusy && Boolean(activeBusyJob)}
              onClick={primaryAction}
            >
              <TxIcon name="play" />
              {primaryLabel}
            </TxButton>
          </div>
        </div>
      )}

      {renderNotice()}

      {!shownSummary ? (
        <div className="rec-center">
          {channel === "watch" ? (
            <TxEmpty
              title={t("Not generated yet")}
              text={!verified
                ? `${t("Run a historical replay on a trading date to verify inputs and generate the first daily ranking.")} ${t("Suggested date: {date}. After verification, enable automatic post-close updates.", { date: dashboard.suggestedReplayDate || dashboard.today })}`
                : t("Click the main button to generate the most recent closed trading day's list. After close it updates automatically.")}
              action={
                <TxButton variant="primary" size="sm" disabled={actionBusy || !activeRecipe || !action.enabled} onClick={primaryAction}>
                  <TxIcon name="play" />
                  {!verified ? t("Run historical replay") : primaryLabel}
                </TxButton>
              }
            />
          ) : (
            <TxEmpty
              title={t("No {channel} snapshots", { channel: channelLabel(channel) })}
              text={t("Import a verified Quant run in the Manage tab to inspect historical strategy decisions and simulated executions.")}
              action={
                <TxButton size="sm" onClick={onOpenManage}>
                  <TxIcon name="download-box" />
                  {t("Go to Manage & import")}
                </TxButton>
              }
            />
          )}
        </div>
      ) : snapshotError ? (
        <div className="rec-pad">
          <TxAlert
            tone="failed"
            title={t("Failed to load snapshot for {date}", { date: shownSummary.sessionDate })}
            actions={<TxButton size="sm" onClick={onRetrySnapshot}>{t("Retry")}</TxButton>}
          >
            {snapshotError.message}
            {snapshotError.traceId ? ` (${snapshotError.code} · ${snapshotError.traceId})` : ` (${snapshotError.code})`}
          </TxAlert>
        </div>
      ) : snapshotLoading && (!snapshot || snapshot.snapshotId !== shownSummary.snapshotId) ? (
        <div className="rec-skeleton-wrap" aria-busy="true" aria-label={t("Loading snapshot")}>
          <TxSkeleton width="42%" />
          <TxSkeleton width="100%" />
          <TxSkeleton width="100%" />
          <TxSkeleton width="88%" />
          <TxSkeleton width="94%" />
        </div>
      ) : snapshot ? (
        <SnapshotBoard
          snapshot={snapshot}
          summary={shownSummary}
          recipe={activeRecipe}
          channel={channel}
          splitWidth={splitWidth}
          onSplitWidth={onSplitWidth}
          narrow={narrow}
          onLookupInstrument={onLookupInstrument}
          today={dashboard.today}
          nowIso={dashboard.now}
        />
      ) : (
        <div className="rec-center">
          <TxEmpty
            title={t("Snapshot unavailable")}
            text={t("Outcome: {outcome}. Select another date or retry.", { outcome: outcomeLabel(shownSummary.outcome) })}
            action={<TxButton size="sm" onClick={onRetrySnapshot}>{t("Retry")}</TxButton>}
          />
        </div>
      )}
    </div>
  );
}
