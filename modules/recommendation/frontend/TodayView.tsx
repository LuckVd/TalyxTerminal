import { useEffect, useMemo } from "react";
import {
  TxAlert, TxButton, TxEmpty, TxIcon, TxIconButton, TxSegmented, TxSelect, TxSkeleton, TxStatus, TxSwitch,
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
  const unresolvedCount = dashboard.unresolvedCount ?? dashboard.jobs.filter(job => job.state === "blocked" || job.state === "failed").length;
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
    return { recipe, binding, best, busy, gap };
  }), [recipes, bindingMap, dashboard.history, dashboard.jobs]);

  const live = shownSummary ? isLiveSnapshot(shownSummary, dashboard.today) : false;
  const verified = Boolean(watchBinding?.verified);
  const autoEnabled = watchBinding?.activation === "enabled";
  const workState = activeRecipe ? dashboard.workStates?.[activeRecipe.bindingId] : undefined;

  const statusPill = useMemo((): { tone: string; text: string } => {
    if (activeBusyJob) {
      return { tone: "busy", text: `${jobProgressText(activeBusyJob)} · ${jobPhaseLabel(activeBusyJob.progress?.phase || activeBusyJob.stage)}` };
    }
    if (gapJob && (gapJob.state === "blocked" || gapJob.state === "failed")) {
      return { tone: "warn", text: t("Needs attention") };
    }
    if (!verified) return { tone: "muted", text: t("Trial run required") };
    if (shownSummary?.tentative) return { tone: "warn", text: t("Tentative list") };
    if (shownSummary && (shownSummary.revisionKind === "data_revision" || shownSummary.realtime === false)) {
      return { tone: "replay", text: t("Historical revision") };
    }
    if (!autoEnabled) {
      const session = workState?.session;
      if (session === "closed") return { tone: "muted", text: t("Market closed · auto paused") };
      if (session === "waiting_market") return { tone: "muted", text: t("Waiting for close · auto paused") };
      return { tone: "muted", text: t("Auto paused · manual run available") };
    }
    const session = workState?.session;
    if (session === "waiting_market") return { tone: "muted", text: t("Waiting for market close") };
    if (session === "closed") return { tone: "muted", text: t("Market closed") };
    if (session === "calendar_unknown") return { tone: "warn", text: t("Trading calendar unavailable") };
    if (shownSummary && live) return { tone: "live", text: t("Generated") };
    if (shownSummary) {
      return { tone: "replay", text: shownSummary.mode === "forward" && shownSummary.validity === "current"
        ? t("Previous period") : t("Trial list") };
    }
    return { tone: "muted", text: t("Not generated") };
  }, [activeBusyJob, gapJob, verified, autoEnabled, workState, shownSummary, live]);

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
  const nextCheck = workState?.nextCheckAt || dashboard.nextCheckAt;
  const lastUpdated = shownSummary ? stamp(shownSummary.publishedAtMs) : (snapshot ? stamp(snapshot.publishedAtMs) : "—");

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

  return (
    <div className="rec-body">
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

      {activeRecipe && (
        <section className="rec-hero" aria-label={t("Today's picks summary")}>
          <div className="rec-hero-main">
            <div className="rec-hero-title-row">
              <h2 className="rec-hero-title">{activeRecipe.strategyName || shortStrategyName(activeRecipe)}</h2>
              <span className="rec-badge" data-tone={statusPill.tone}>{statusPill.text}</span>
            </div>
            <p className="rec-hero-rationale">{strategyRationaleText(activeRecipe)}</p>
            <div className="rec-hero-meta">
              <span className="rec-meta-item">
                <span className="rec-meta-label">{t("Trading day")}</span>
                <span className="rec-meta-value tx-num">{shownSummary?.sessionDate ?? workState?.today ?? dashboard.today}</span>
              </span>
              <span className="rec-meta-item">
                <span className="rec-meta-label">{t("Updated at")}</span>
                <span className="rec-meta-value tx-num">{lastUpdated}</span>
              </span>
              {shownSummary && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("List status")}</span>
                  <span className="rec-meta-value">
                    {shownSummary.tentative
                      ? t("Tentative")
                      : shownSummary.revisionKind === "data_revision" || shownSummary.realtime === false
                        ? t("Historical revision")
                        : shownSummary.mode === "replay" ? t("Trial list") : live ? t("Complete") : t("Previous period")}
                  </span>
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
              {verified && targetInfo && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Run target")}</span>
                  <span className="rec-meta-value tx-num">
                    {targetInfo.sessionDate ?? "—"}
                    {targetInfo.sessionDate && shownSummary && targetInfo.sessionDate !== shownSummary.sessionDate
                      ? ` (${t("differs from shown {date}", { date: shownSummary.sessionDate })})` : ""}
                  </span>
                </span>
              )}
              {!activeBusyJob && nextCheck && (
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Next check")}</span>
                  <span className="rec-meta-value tx-num">{stamp(nextCheck)}</span>
                </span>
              )}
            </div>
          </div>
          <div className="rec-hero-actions">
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
        </section>
      )}

      {activeBackfill && (activeBackfill.lastError || (activeBackfill.missingStocks?.length ?? 0) > 0) && (
        <div className="rec-banner">
          <TxAlert tone="watch" title={t("Backfill pending for {date}", { date: activeBackfill.sessionDate })}>
            {t("Missing stocks are still being collected in the background. Next attempt: {time}.", {
              time: activeBackfill.nextAtMs ? stamp(activeBackfill.nextAtMs) : "—",
            })}
            {activeBackfill.lastError ? <> · {activeBackfill.lastError}</> : null}
          </TxAlert>
        </div>
      )}

      {!verified && activeRecipe && (
        <div className="rec-banner">
          <span className="rec-empty-inline">
            {t("Run a historical replay on {date} to verify this strategy, then enable automatic post-close updates.", { date: dashboard.suggestedReplayDate || dashboard.today })}
            {" · "}
            {t("First use: run a trial on the most recent complete trading day. After it passes, use manual runs or turn on auto.")}
          </span>
        </div>
      )}

      {activeBusyJob && (
        <div className="rec-banner rec-progress-banner" role="status">
          <div className="rec-control-group">
            <TxStatus tone="busy" label={jobProgressText(activeBusyJob)} />
            <span className="rec-sub">
              {jobProgressText(activeBusyJob)}
              {activeBusyJob.progress?.updatedAtMs ? ` · ${t("Last progress")} ${stamp(activeBusyJob.progress.updatedAtMs)}` : ""}
              {activeBusyJob.queuePosition ? ` · ${t("Queue position {position}", { position: activeBusyJob.queuePosition })}` : ""}
            </span>
          </div>
          {activeBusyJob.cancellable && (
            <TxButton size="sm" disabled={actionBusy} onClick={() => void onCancelJob(activeBusyJob.id)}>
              <TxIcon name="stop" />
              {t("Cancel")}
            </TxButton>
          )}
        </div>
      )}

      <div className="rec-controls" role="toolbar" aria-label={t("Daily picks controls")}>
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

        {shownSummary && (
          <span className="rec-badge" data-tone={shownSummary.tentative ? "warn" : live ? "live" : "replay"}>
            <TxIcon name={live ? "check-circle" : "history"} />
            {shownSummary.tentative
              ? t("Tentative")
              : shownSummary.revisionKind === "data_revision" || shownSummary.realtime === false
                ? t("Historical revision")
                : live ? t("Live today") : t("Historical replay")}
            {shownSummary.validity === "expired" ? ` · ${t("Expired")}` : ""}
          </span>
        )}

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

        <span className="tx-spacer" />
        {unresolvedCount > 0 && (
          <TxButton size="sm" variant="quiet" onClick={onOpenManage}>
            <TxIcon name="alert" />
            {t("{count} items need attention", { count: unresolvedCount })}
          </TxButton>
        )}
      </div>

      {newerAvailable && defaultSummary && (
        <div className="rec-banner">
          <TxAlert
            tone="watch"
            title={t("A new list is available for {date}", { date: defaultSummary.sessionDate })}
            actions={
              <TxButton size="sm" variant="primary" onClick={() => onSelectSnapshot(null)}>
                {t("View new list")}
              </TxButton>
            }
          >
            {t("You are viewing a fixed historical date ({date}); nothing jumps automatically.", { date: shownSummary?.sessionDate ?? "—" })}
          </TxAlert>
        </div>
      )}

      {gapJob && !activeBusyJob && (
        <div className="rec-banner">
          <TxAlert
            tone={gapJob.state === "blocked" ? "watch" : "failed"}
            title={
              gapJob.state === "blocked"
                ? t("Data gate blocked on {date} — no snapshot published, no exits reported", { date: gapJob.sessionDate })
                : t("Run failed on {date}", { date: gapJob.sessionDate })
            }
            actions={
              <>
                <TxButton size="sm" disabled={actionBusy} onClick={primaryAction}>
                  {verified ? t("Run once again") : t("Run historical replay")}
                </TxButton>
                <TxButton size="sm" variant="quiet" onClick={onOpenManage}>
                  {t("Inspect jobs")}
                </TxButton>
              </>
            }
          >
            {gapJob.result?.blockingCodes && gapJob.result.blockingCodes.length > 0 && (
              <>
                {gapJob.result.blockingCodes.map(code => `${blockingCodeLabel(code)} (${code})`).join(" · ")}
              </>
            )}
            {gapJob.result?.missingSymbols && gapJob.result.missingSymbols.length > 0 && (
              <>
                {gapJob.result?.blockingCodes?.length ? " — " : ""}
                {t("Missing symbols ({count}): {symbols}", {
                  count: gapJob.result.missingSymbols.length,
                  symbols: gapJob.result.missingSymbols.slice(0, 12).join(", "),
                })}
              </>
            )}
            {gapJob.result?.message && (
              <>
                {(gapJob.result?.blockingCodes?.length || gapJob.result?.missingSymbols?.length) ? " — " : ""}
                {gapJob.result.message}
              </>
            )}
            {shownSummary && (
              <>
                {" · "}
                {shownSummary.tentative
                  ? t("Showing tentative list ({date}) read-only below.", { date: shownSummary.sessionDate })
                  : t("Showing prior valid snapshot ({date}) read-only below.", { date: shownSummary.sessionDate })}
              </>
            )}
            {(() => {
              const nextStep = blockingNextStep(
                gapJob.result?.blockingCodes ?? [],
                gapJob.sessionDate,
                dashboard.suggestedReplayDate || dashboard.today,
              );
              return nextStep ? <>{` · ${nextStep}`}</> : null;
            })()}
          </TxAlert>
        </div>
      )}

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
