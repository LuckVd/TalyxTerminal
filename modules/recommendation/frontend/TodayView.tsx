import { useEffect, useMemo, useState } from "react";
import {
  TxAlert, TxButton, TxEmpty, TxField, TxIcon, TxIconButton, TxInput, TxPopover, TxSegmented, TxSelect,
  TxSkeleton, TxStatus,
} from "@talyx/sdk";
import { t } from "./i18n";
import {
  activationLabel, blockingCodeLabel, blockingNextStep, channelLabel, jobStageLabel, modeLabel, outcomeLabel,
  shortStrategyName,
} from "./labels";
import {
  bestSnapshot, channelBindingId, channelHistory, isBusy, isIsoDate, isLiveSnapshot, latestGap,
  recipeHasHistoryBinding, suggestedReplayDate,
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
}

export function TodayView({
  dashboard, recipeId, onSelectRecipe, channel, onSelectChannel,
  selectedSnapshotId, onSelectSnapshot, snapshot, snapshotLoading, snapshotError, onRetrySnapshot,
  onStartRun, onCancelJob, onToggleBinding, actionBusy, splitWidth, onSplitWidth, narrow,
  onLookupInstrument, onOpenManage,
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
  const replayDateDefault = suggestedReplayDate(dashboard);
  const activeBindingId = useMemo(
    () => channelBindingId(activeRecipe, channel, dashboard.bindings, dashboard.history),
    [activeRecipe, channel, dashboard.bindings, dashboard.history],
  );

  const channelSummaries = useMemo(
    () => channelHistory(dashboard.history, activeBindingId, channel),
    [dashboard.history, activeBindingId, channel],
  );

  const defaultSummary = useMemo(
    () => bestSnapshot(channelSummaries),
    [channelSummaries],
  );

  const shownSummary: Summary | undefined = useMemo(() => {
    if (selectedSnapshotId) {
      const exact = dashboard.history.find(row => row.snapshotId === selectedSnapshotId);
      if (exact && exact.channel === channel && (!activeBindingId || exact.bindingId === activeBindingId)) {
        return exact;
      }
    }
    return defaultSummary;
  }, [selectedSnapshotId, dashboard.history, channel, activeBindingId, defaultSummary]);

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

  const [runOpen, setRunOpen] = useState(false);
  const [runMode, setRunMode] = useState<"replay" | "forward">("replay");
  const [runDate, setRunDate] = useState(replayDateDefault);

  useEffect(() => {
    if (!runDate) setRunDate(replayDateDefault);
  }, [replayDateDefault, runDate]);

  useEffect(() => {
    if (channel !== "watch" && !hasHistoryBinding) onSelectChannel("watch");
  }, [channel, hasHistoryBinding, onSelectChannel]);

  const canForward = Boolean(watchBinding && watchBinding.verified && watchBinding.activation === "enabled");

  const openRunPopover = (preferredMode?: "replay" | "forward") => {
    const mode = preferredMode ?? (canForward ? "forward" : "replay");
    setRunMode(mode);
    setRunDate(replayDateDefault);
    setRunOpen(true);
  };

  const submitRun = async () => {
    if (!activeRecipe) return;
    if (runMode === "replay" && !isIsoDate(runDate)) return;
    setRunOpen(false);
    await onStartRun(activeRecipe, runMode, runDate);
  };

  // Current index in history list for Prev / Next trading day navigation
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

  const live = shownSummary ? isLiveSnapshot(shownSummary) : false;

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
      {/* Compact strategy switcher: short names, a status dot and the latest snapshot date at a glance */}
      <div className="rec-roster" role="tablist" aria-label={t("Strategy overview")}>
        {rosterRows.map(({ recipe, binding, best, busy, gap }) => {
          const isCurrent = activeRecipe?.recipeId === recipe.recipeId;
          const rowLive = best ? isLiveSnapshot(best) : false;
          const dotTone = gap ? "warn" : busy ? "busy" : best ? (rowLive ? "live" : "replay") : "muted";
          const statusText = best
            ? `${rowLive ? t("Live today") : t("Historical replay")} ${best.sessionDate}`
            : t("No snapshot yet");
          const title = [
            shortStrategyName(recipe),
            statusText,
            activationLabel(binding?.activation),
            binding?.verified ? t("Verified") : t("Unverified"),
            gap ? t("Blocked {date}", { date: gap.sessionDate }) : null,
            busy ? jobStageLabel(busy.stage) : null,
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
              onClick={() => {
                if (!isCurrent) onSelectRecipe(recipe.recipeId);
              }}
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

      {/* Primary operating controls */}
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
                  {`${row.sessionDate} · ${modeLabel(row.mode, row.validity)}`}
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
          <span className="rec-badge" data-tone={live ? "live" : "replay"}>
            <TxIcon name={live ? "check-circle" : "history"} />
            {live ? t("Live today") : t("Historical replay")}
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

        <div className="rec-control-group">
          {watchBinding ? (
            watchBinding.activation === "enabled" ? (
              <TxButton
                size="sm"
                disabled={actionBusy}
                onClick={() => void onToggleBinding(watchBinding, false)}
              >
                <TxIcon name="pause" />
                {t("Pause auto")}
              </TxButton>
            ) : (
              <TxButton
                size="sm"
                disabled={actionBusy || !watchBinding.verified}
                title={watchBinding.verified ? t("Enable automatic post-close forward run") : t("Run a historical replay first to verify this binding")}
                onClick={() => void onToggleBinding(watchBinding, true)}
              >
                <TxIcon name="play" />
                {t("Enable auto")}
              </TxButton>
            )
          ) : null}

          {watchBinding && !watchBinding.verified ? (
            <span className="rec-empty-inline">
              {t("Run a historical replay on {date} to verify this strategy, then enable automatic post-close updates.", { date: replayDateDefault })}
            </span>
          ) : null}

          {activeBusyJob ? (
            <div className="rec-control-group">
              <TxStatus tone="busy" label={`${modeLabel(activeBusyJob.mode)} · ${jobStageLabel(activeBusyJob.stage)}`} />
              {activeBusyJob.cancellable && (
                <TxButton size="sm" disabled={actionBusy} onClick={() => void onCancelJob(activeBusyJob.id)}>
                  <TxIcon name="stop" />
                  {t("Cancel")}
                </TxButton>
              )}
            </div>
          ) : (
            <TxPopover
              open={runOpen}
              onOpenChange={setRunOpen}
              align="end"
              label={t("Run daily watch")}
              trigger={
                <TxButton variant="primary" size="sm" disabled={actionBusy || !activeRecipe} onClick={() => openRunPopover()}>
                  <TxIcon name="play" />
                  {t("Run now")}
                </TxButton>
              }
            >
              <div className="rec-run-pop">
                <TxField label={t("Run mode")}>
                  <TxSegmented<"replay" | "forward">
                    size="sm"
                    label={t("Run mode")}
                    value={runMode}
                    onChange={setRunMode}
                    options={[
                      { value: "replay", label: t("Historical replay") },
                      { value: "forward", label: t("Live today"), disabled: !canForward },
                    ]}
                  />
                </TxField>
                {runMode === "replay" ? (
                  <TxField
                    label={t("Session date")}
                    hint={t("Default is the latest trading day with available data ({date}); you can enter another trading day. Replay does not modify live schedules.", { date: replayDateDefault })}
                    error={isIsoDate(runDate) ? undefined : t("Enter a valid YYYY-MM-DD date.")}
                  >
                    <TxInput
                      type="date"
                      value={runDate}
                      onChange={event => setRunDate(event.target.value)}
                    />
                  </TxField>
                ) : (
                  <p className="rec-empty-inline">
                    {t("Runs today's live forward watch ({date}) after close.", { date: dashboard.today })}
                  </p>
                )}
                {!canForward && (
                  <p className="rec-empty-inline">
                    {t("Live forward runs require a verified, enabled binding. Run a replay first to verify.")}
                  </p>
                )}
                <div className="rec-run-pop-actions">
                  <TxButton size="sm" variant="quiet" onClick={() => setRunOpen(false)}>{t("Cancel")}</TxButton>
                  <TxButton
                    size="sm"
                    variant="primary"
                    disabled={actionBusy || (runMode === "replay" && !isIsoDate(runDate))}
                    onClick={() => void submitRun()}
                  >
                    {runMode === "replay" ? t("Start replay") : t("Start live run")}
                  </TxButton>
                </div>
              </div>
            </TxPopover>
          )}
        </div>
      </div>

      {/* Blocked / Failed gap banner — never disguised as empty or exit */}
      {gapJob && (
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
                <TxButton size="sm" onClick={() => openRunPopover(gapJob.mode === "forward" && canForward ? "forward" : "replay")}>
                  {t("Run again")}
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
                {t("Showing prior valid snapshot ({date}) read-only below.", { date: shownSummary.sessionDate })}
              </>
            )}
            {(() => {
              const nextStep = blockingNextStep(
                gapJob.result?.blockingCodes ?? [],
                gapJob.sessionDate,
                replayDateDefault,
              );
              return nextStep ? <>{` · ${nextStep}`}</> : null;
            })()}
          </TxAlert>
        </div>
      )}

      {/* Main snapshot content / loading / empty / error */}
      {!shownSummary ? (
        <div className="rec-center">
          {channel === "watch" ? (
            <TxEmpty
              title={t("No watch list snapshots yet")}
              text={`${t("Run a historical replay on a trading date to verify inputs and generate the first daily ranking.")} ${t("Suggested date: {date}. After verification, enable automatic post-close updates.", { date: replayDateDefault })}`}
              action={
                <TxButton variant="primary" size="sm" disabled={actionBusy || !activeRecipe} onClick={() => openRunPopover("replay")}>
                  <TxIcon name="play" />
                  {t("Run historical replay")}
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
