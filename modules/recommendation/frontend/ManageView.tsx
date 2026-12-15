import { useCallback, useEffect, useMemo, useState } from "react";
import {
  TxAlert, TxButton, TxDialog, TxDisclosure, TxEmpty, TxField, TxIcon, TxInput, TxPopover, TxRow,
  TxSettingsGroup, TxSettingsNote, TxSettingsPage, TxSkeleton, TxStatus, TxSwitch, TxTable, TxTd, TxTh,
  type ModuleContext,
} from "@talyx/sdk";
import { errorInfo, recommendationApi } from "./api";
import { t } from "./i18n";
import {
  activationLabel, blockingCodeLabel, blockingNextStep, channelLabel, jobStageLabel, jobStateLabel, modeLabel,
  noticeKindLabel, shortStrategyName,
} from "./labels";
import {
  createRequestId, isBusy, isIsoDate, normalizeContinuousReasons, stamp, suggestedReplayDate,
  type Binding, type Dashboard, type Job, type Recipe, type Source,
} from "./model";

interface ManageViewProps {
  ctx: ModuleContext;
  dashboard: Dashboard;
  actionBusy: boolean;
  onToggleBinding: (binding: Binding, enable: boolean) => Promise<void>;
  onStartRun: (recipe: Recipe, mode: "replay" | "forward", sessionDate: string) => Promise<void>;
  onCancelJob: (jobId: string) => Promise<void>;
  onSetNotifications: (enabled: boolean) => Promise<void>;
  onRefreshDashboard: () => Promise<void>;
  onOpenSnapshotId: (snapshotId: string) => void;
}

function jobStatusTone(state: Job["state"]): "off" | "busy" | "done" | "review" | "failed" {
  switch (state) {
    case "queued":
    case "running": return "busy";
    case "succeeded": return "done";
    case "blocked": return "review";
    case "failed": return "failed";
    case "cancelled": return "off";
  }
}

export function ManageView({
  ctx, dashboard, actionBusy, onToggleBinding, onStartRun, onCancelJob, onSetNotifications,
  onRefreshDashboard, onOpenSnapshotId,
}: ManageViewProps) {
  const api = useMemo(() => recommendationApi(ctx), [ctx]);

  const [sources, setSources] = useState<Source[]>([]);
  const [sourcesLoading, setSourcesLoading] = useState(true);
  const [sourcesError, setSourcesError] = useState<{ code: string; message: string; traceId?: string; permission: boolean } | null>(null);
  const [inspectingKey, setInspectingKey] = useState<string | null>(null);
  const [confirmImport, setConfirmImport] = useState<Source | null>(null);
  const [importing, setImporting] = useState(false);
  const [sourceActionError, setSourceActionError] = useState<string | null>(null);
  const [notifyBusy, setNotifyBusy] = useState(false);
  const [replayTarget, setReplayTarget] = useState<string | null>(null);
  const replayDateDefault = suggestedReplayDate(dashboard);
  const [replayDate, setReplayDate] = useState(replayDateDefault);

  const loadSources = useCallback(async () => {
    setSourcesLoading(true);
    setSourcesError(null);
    try {
      const response = await api.sources();
      setSources(response.items ?? []);
    } catch (error) {
      setSourcesError(errorInfo(error));
    } finally {
      setSourcesLoading(false);
    }
  }, [api]);

  useEffect(() => {
    void loadSources();
  }, [loadSources]);

  const handleInspect = async (source: Source) => {
    const key = `${source.objectId}:${source.runId}`;
    setInspectingKey(key);
    setSourceActionError(null);
    try {
      const updated = await api.inspectSource({ objectId: source.objectId, runId: source.runId });
      setSources(prev => prev.map(item =>
        item.objectId === source.objectId && item.runId === source.runId ? { ...item, ...updated } : item,
      ));
    } catch (error) {
      setSourceActionError(errorInfo(error).message);
    } finally {
      setInspectingKey(null);
    }
  };

  const handleConfirmImport = async () => {
    if (!confirmImport) return;
    setImporting(true);
    setSourceActionError(null);
    try {
      await api.importSource({
        objectId: confirmImport.objectId,
        runId: confirmImport.runId,
        requestId: createRequestId(),
      });
      setConfirmImport(null);
      await onRefreshDashboard();
    } catch (error) {
      setSourceActionError(errorInfo(error).message);
    } finally {
      setImporting(false);
    }
  };

  const handleNotifyToggle = async (enabled: boolean) => {
    setNotifyBusy(true);
    try {
      await onSetNotifications(enabled);
    } finally {
      setNotifyBusy(false);
    }
  };

  const recipeById = useMemo(
    () => new Map(dashboard.recipes.map(r => [r.recipeId, r])),
    [dashboard.recipes],
  );
  const bindingById = useMemo(
    () => new Map(dashboard.bindings.map(b => [b.bindingId, b])),
    [dashboard.bindings],
  );
  const continuousReasons = useMemo(
    () => normalizeContinuousReasons(dashboard.continuous?.reasons),
    [dashboard.continuous?.reasons],
  );

  const bindingLabel = useCallback((bindingId: string): string => {
    const recipe = dashboard.recipes.find(r => r.bindingId === bindingId);
    if (recipe) return shortStrategyName(recipe);
    const binding = bindingById.get(bindingId);
    if (binding?.recipeId) {
      const matched = recipeById.get(binding.recipeId);
      if (matched) return shortStrategyName(matched);
    }
    return binding?.name || t("Imported history binding");
  }, [dashboard.recipes, bindingById, recipeById]);

  // Merge registered recipes (even if binding not yet registered) + any extra imported bindings
  const bindingRows = useMemo(() => {
    const seen = new Set<string>();
    const rows: { id: string; title: string; recipe?: Recipe; binding?: Binding }[] = [];
    for (const recipe of dashboard.recipes) {
      seen.add(recipe.bindingId);
      rows.push({
        id: recipe.bindingId,
        title: recipe.displayName || recipe.strategyName,
        recipe,
        binding: bindingById.get(recipe.bindingId),
      });
    }
    for (const binding of dashboard.bindings) {
      if (seen.has(binding.bindingId)) continue;
      rows.push({
        id: binding.bindingId,
        title: binding.name ?? binding.recipeId ?? t("Imported history binding"),
        recipe: binding.recipeId ? recipeById.get(binding.recipeId) : undefined,
        binding,
      });
    }
    return rows;
  }, [dashboard.recipes, dashboard.bindings, bindingById, recipeById]);

  return (
    <div className="rec-scroll">
      <div className="rec-manage-wrap">
        <TxSettingsPage
          lede={t("Control post-close automatic watch runs, inspect and import verified Quant run histories, monitor job status and review original-strategy preflight gates.")}
        >
          {/* 1. Bindings & Verification */}
          <TxSettingsGroup
            title={t("Strategy bindings")}
            detail={t("Enabling a binding allows automatic post-close forward watch runs. A binding must pass historical replay verification first.")}
          >
            {bindingRows.length === 0 ? (
              <TxSettingsNote>{t("No strategy bindings registered in this workspace.")}</TxSettingsNote>
            ) : (
              bindingRows.map(({ id, title, recipe, binding }) => {
                const busy = dashboard.jobs.some(job => job.bindingId === id && isBusy(job));
                const displayTitle = recipe ? shortStrategyName(recipe) : title;
                const guidance = !binding
                  ? t("Not registered yet — run a historical replay to register and verify")
                  : !binding.verified
                    ? t("Run a historical replay on {date} to verify this strategy, then enable automatic post-close updates.", { date: replayDateDefault })
                    : binding.activation === "enabled"
                      ? t("Automatic post-close updates are enabled.")
                      : t("Verified. Enable automatic post-close updates when ready.");
                return (
                  <div className="rec-binding-row" key={id}>
                    <div className="rec-binding-copy">
                      <div className="rec-binding-name">{displayTitle}</div>
                      <div className="rec-binding-detail">{guidance}</div>
                    </div>
                    <div className="rec-action-row">
                      <span
                        className="rec-badge"
                        data-tone={binding?.activation === "enabled" ? "select" : binding?.activation === "paused" ? "warn" : "muted"}
                      >
                        {activationLabel(binding?.activation)}
                      </span>
                      <span className="rec-badge" data-tone={binding?.verified ? undefined : "warn"}>
                        {binding?.verified ? t("Verified") : t("Unverified")}
                      </span>
                      {binding ? (
                        binding.activation === "enabled" ? (
                          <TxButton
                            size="sm"
                            disabled={actionBusy}
                            onClick={() => void onToggleBinding(binding, false)}
                          >
                            <TxIcon name="pause" />
                            {t("Pause")}
                          </TxButton>
                        ) : (
                          <TxButton
                            size="sm"
                            disabled={actionBusy || !binding.verified}
                            title={binding.verified ? t("Enable post-close automatic runs") : t("Run a replay first to verify")}
                            onClick={() => void onToggleBinding(binding, true)}
                          >
                            <TxIcon name="play" />
                            {t("Enable")}
                          </TxButton>
                        )
                      ) : null}
                      {recipe && (
                        <TxPopover
                          open={replayTarget === recipe.recipeId}
                          onOpenChange={open => {
                            setReplayTarget(open ? recipe.recipeId : null);
                            if (open) setReplayDate(replayDateDefault);
                          }}
                          align="end"
                          label={t("Verify replay")}
                          trigger={
                            <TxButton
                              size="sm"
                              variant="quiet"
                              disabled={actionBusy || busy}
                              onClick={() => {
                                setReplayDate(replayDateDefault);
                                setReplayTarget(recipe.recipeId);
                              }}
                            >
                              {t("Verify replay")}
                            </TxButton>
                          }
                        >
                          <div className="rec-run-pop">
                            <TxField
                              label={t("Session date")}
                              hint={t("Default is the latest trading day with available data ({date}); you can enter another trading day.", { date: replayDateDefault })}
                              error={isIsoDate(replayDate) ? undefined : t("Enter a valid YYYY-MM-DD date.")}
                            >
                              <TxInput
                                type="date"
                                value={replayDate}
                                onChange={event => setReplayDate(event.target.value)}
                              />
                            </TxField>
                            <div className="rec-run-pop-actions">
                              <TxButton size="sm" variant="quiet" onClick={() => setReplayTarget(null)}>
                                {t("Cancel")}
                              </TxButton>
                              <TxButton
                                size="sm"
                                variant="primary"
                                disabled={actionBusy || !isIsoDate(replayDate)}
                                onClick={() => {
                                  const picked = replayDate;
                                  setReplayTarget(null);
                                  void onStartRun(recipe, "replay", picked);
                                }}
                              >
                                {t("Start replay")}
                              </TxButton>
                            </div>
                          </div>
                        </TxPopover>
                      )}
                    </div>
                  </div>
                );
              })
            )}
          </TxSettingsGroup>

          {/* 2. Quant Sources: Inspect & Confirmation-gated Import */}
          <TxSettingsGroup
            title={t("Quant history sources")}
            detail={t("Inspect completed Quant strategy runs before importing their verified decision and simulation history as replay snapshots.")}
            action={
              <TxButton size="sm" loading={sourcesLoading} onClick={() => void loadSources()}>
                <TxIcon name="refresh" />
                {t("Refresh sources")}
              </TxButton>
            }
          >
            {sourceActionError && (
              <div className="rec-pad">
                <TxAlert tone="failed" title={t("Source action failed")}>{sourceActionError}</TxAlert>
              </div>
            )}
            {sourcesError ? (
              <div className="rec-pad">
                <TxAlert
                  tone="failed"
                  title={sourcesError.permission ? t("Permission denied reading sources") : t("Failed to load sources")}
                  actions={<TxButton size="sm" onClick={() => void loadSources()}>{t("Retry")}</TxButton>}
                >
                  {sourcesError.message}
                  {sourcesError.traceId ? ` (${sourcesError.code} · ${sourcesError.traceId})` : ""}
                </TxAlert>
              </div>
            ) : sourcesLoading ? (
              <div className="rec-pad" aria-busy="true">
                <TxSkeleton width="50%" />
                <TxSkeleton width="90%" />
              </div>
            ) : sources.length === 0 ? (
              <TxSettingsNote>{t("No completed Quant strategy runs were found in this workspace.")}</TxSettingsNote>
            ) : (
              sources.map(source => {
                const key = `${source.objectId}:${source.runId}`;
                const busyThis = inspectingKey === key;
                const alreadyImported = bindingById.has(source.bindingId);
                const totalsText = source.totals
                  ? Object.entries(source.totals).map(([k, v]) => `${k}=${String(v)}`).join(" · ")
                  : "";
                return (
                  <div className="rec-binding-row" key={key}>
                    <div className="rec-binding-copy">
                      <div className="rec-binding-name">{source.name || source.runId}</div>
                      <div className="rec-binding-detail">
                        {t("Profile {profile} · Run {run}", { profile: source.profile, run: source.runId.slice(0, 16) })}
                        {source.channels.length > 0 ? ` · ${source.channels.map(channelLabel).join(", ")}` : ""}
                        {totalsText ? ` · ${totalsText}` : ""}
                        {source.reason ? ` — ${source.reason}` : ""}
                      </div>
                    </div>
                    <div className="rec-action-row">
                      <span className="rec-badge" data-tone={alreadyImported || source.verified ? "select" : source.reason ? "warn" : "muted"}>
                        {alreadyImported ? t("Imported") : source.verified ? t("Verified") : source.capability}
                      </span>
                      <TxButton
                        size="sm"
                        loading={busyThis}
                        disabled={actionBusy || importing}
                        onClick={() => void handleInspect(source)}
                      >
                        <TxIcon name="file-search" />
                        {t("Inspect")}
                      </TxButton>
                      <TxButton
                        size="sm"
                        variant="primary"
                        disabled={actionBusy || importing || busyThis || alreadyImported}
                        onClick={() => setConfirmImport(source)}
                      >
                        <TxIcon name="download-box" />
                        {alreadyImported ? t("Imported") : t("Import")}
                      </TxButton>
                    </div>
                  </div>
                );
              })
            )}
          </TxSettingsGroup>

          {/* 3. Jobs Queue & Cancel */}
          <TxSettingsGroup
            title={t("Jobs queue ({count})", { count: dashboard.jobs.length })}
            detail={t("Tracks daily watch runs and Quant history imports. Blocked jobs publish no snapshot and never report false exits.")}
            action={
              <TxButton size="sm" variant="quiet" onClick={() => void onRefreshDashboard()}>
                <TxIcon name="refresh" />
                {t("Refresh")}
              </TxButton>
            }
          >
            {dashboard.jobs.length === 0 ? (
              <TxSettingsNote>{t("No runs or imports recorded yet.")}</TxSettingsNote>
            ) : (
              <div className="rec-table-wrap">
                <TxTable density="compact">
                  <thead>
                    <tr>
                      <TxTh>{t("Strategy")}</TxTh>
                      <TxTh>{t("Mode")}</TxTh>
                      <TxTh>{t("Session")}</TxTh>
                      <TxTh>{t("State")}</TxTh>
                      <TxTh>{t("Stage")}</TxTh>
                      <TxTh>{t("Created")}</TxTh>
                      <TxTh>{t("Outcome / Details")}</TxTh>
                      <TxTh align="right">{t("Action")}</TxTh>
                    </tr>
                  </thead>
                  <tbody>
                    {dashboard.jobs.map(job => {
                      const codes = job.result?.blockingCodes ?? [];
                      const missing = job.result?.missingSymbols ?? [];
                      const nextStep = job.state === "blocked"
                        ? blockingNextStep(codes, job.sessionDate, replayDateDefault)
                        : null;
                      return (
                        <tr key={job.id}>
                          <TxTd>{bindingLabel(job.bindingId)}</TxTd>
                          <TxTd>{modeLabel(job.mode)}</TxTd>
                          <TxTd className="tx-num">{job.sessionDate || "—"}</TxTd>
                          <TxTd>
                            <TxStatus tone={jobStatusTone(job.state)} label={jobStateLabel(job.state)} />
                          </TxTd>
                          <TxTd className="rec-sub">{jobStageLabel(job.stage)}</TxTd>
                          <TxTd className="tx-num rec-sub">{stamp(job.createdAtMs)}</TxTd>
                          <TxTd className="tx-cell-wrap">
                            {job.state === "blocked" && (
                              <div className="rec-chips">
                                {codes.map(code => (
                                  <span key={code} className="rec-chip" data-tone="warn">
                                    {blockingCodeLabel(code)} ({code})
                                  </span>
                                ))}
                                {missing.length > 0 && (
                                  <span className="rec-chip" data-tone="warn">
                                    {t("Missing {count}: {symbols}", {
                                      count: missing.length,
                                      symbols: missing.slice(0, 6).join(", "),
                                    })}
                                  </span>
                                )}
                                {job.result?.message ? (
                                  <span className="rec-sub">{job.result.message}</span>
                                ) : (!codes.length && !missing.length && (
                                  <span className="rec-sub">{t("Blocked by data gate")}</span>
                                ))}
                                {nextStep && <span className="rec-sub">{nextStep}</span>}
                              </div>
                            )}
                            {job.state === "failed" && (
                              <span className="tx-error">
                                {job.result?.message ?? job.result?.error ?? job.result?.errorCode ?? job.result?.code ?? t("Run failed")}
                              </span>
                            )}
                            {job.state === "succeeded" && (
                              <span className="rec-sub">
                                {job.result?.reused ? t("Reused existing snapshot") : ""}
                                {job.result?.decisionCount != null
                                  ? t("{decisions} decisions · {simulations} simulations", {
                                    decisions: job.result.decisionCount,
                                    simulations: job.result.simulationCount ?? 0,
                                  })
                                  : job.result?.snapshotId
                                    ? `${job.result.reused ? " · " : ""}${job.result.snapshotId.slice(0, 12)}`
                                    : t("Completed")}
                              </span>
                            )}
                            {(job.state === "queued" || job.state === "running" || job.state === "cancelled") && (
                              <span className="rec-sub">—</span>
                            )}
                          </TxTd>
                          <TxTd align="right">
                            {job.cancellable && isBusy(job) ? (
                              <TxButton size="sm" disabled={actionBusy} onClick={() => void onCancelJob(job.id)}>
                                <TxIcon name="stop" />
                                {t("Cancel")}
                              </TxButton>
                            ) : job.state === "succeeded" && job.result?.snapshotId ? (
                              <TxButton
                                size="sm"
                                variant="quiet"
                                onClick={() => onOpenSnapshotId(job.result!.snapshotId!)}
                              >
                                {t("View")}
                              </TxButton>
                            ) : null}
                          </TxTd>
                        </tr>
                      );
                    })}
                  </tbody>
                </TxTable>
              </div>
            )}
          </TxSettingsGroup>

          {/* 4. Notifications & Recent Alerts */}
          <TxSettingsGroup
            title={t("Notifications")}
            detail={t("Notify when a post-close forward run publishes, is blocked by missing data, or recovers.")}
          >
            <TxRow
              title={t("Post-close forward notifications")}
              detail={t("Applies only to live forward runs. Historical replay and imports never emit live alerts.")}
            >
              <TxSwitch
                label={t("Post-close forward notifications")}
                hideLabel
                checked={dashboard.notifications}
                disabled={notifyBusy}
                onCheckedChange={enabled => void handleNotifyToggle(enabled)}
              />
            </TxRow>
            {(dashboard.notices?.length ?? 0) > 0 && dashboard.notices!.map(notice => (
              <TxRow
                key={`${notice.id}-${notice.kind}`}
                title={
                  <span className="rec-action-row">
                    <span className="rec-badge" data-tone={notice.kind === "blocked" ? "warn" : "select"}>
                      {noticeKindLabel(notice.kind)}
                    </span>
                    <span className="tx-num">{notice.sessionDate}</span>
                  </span>
                }
                detail={
                  notice.blockingCodes?.length
                    ? `${stamp(notice.createdAtMs)} · ${notice.blockingCodes.join(", ")}`
                    : stamp(notice.createdAtMs)
                }
              >
                {notice.snapshotId && (
                  <TxButton size="sm" variant="quiet" onClick={() => onOpenSnapshotId(notice.snapshotId!)}>
                    {t("View")}
                  </TxButton>
                )}
              </TxRow>
            ))}
          </TxSettingsGroup>

          {/* 5. Advanced / System diagnostics: engineering details collapsed for ordinary users */}
          <TxSettingsGroup
            title={t("Advanced / system diagnostics")}
            detail={t("Engineering diagnostics for support and audits. Normal daily use does not require these details.")}
          >
            <TxDisclosure label={t("Strategy revision details")} defaultOpen={false}>
              {bindingRows.map(({ id, title, binding }) => (
                <div className="rec-binding-row" key={`diag-${id}`}>
                  <div className="rec-binding-copy">
                    <div className="rec-binding-name">{title}</div>
                    <div className="rec-binding-detail">
                      {binding
                        ? t("Revision r{current} · Active {active} · Baseline {run}", {
                          current: binding.currentRevision,
                          active: binding.activeRevision != null ? `r${binding.activeRevision}` : "—",
                          run: binding.baselineRunId.slice(0, 14),
                        })
                        : t("Not registered yet — run a historical replay to register and verify")}
                    </div>
                  </div>
                </div>
              ))}
            </TxDisclosure>
            <TxDisclosure label={t("Original strategy continuous execution")} defaultOpen={false}>
              <div className="rec-reason-item">
                <div className="rec-action-row">
                  <span className="rec-sub">
                    {t("Independent daily watch runs are active; automatic forward execution of the original monthly strategy remains gated until native Quant capabilities pass verification.")}
                  </span>
                  <span className="rec-badge" data-tone={dashboard.continuous?.status === "blocked" ? "warn" : "select"}>
                    {dashboard.continuous?.status === "blocked" ? t("Blocked") : (dashboard.continuous?.status ?? "—")}
                  </span>
                </div>
                {(dashboard.continuous?.blockingCodes?.length ?? 0) > 0 && (
                  <div className="rec-chips">
                    {dashboard.continuous.blockingCodes.map(code => (
                      <span key={code} className="rec-chip" data-tone="warn">
                        {blockingCodeLabel(code)} ({code})
                      </span>
                    ))}
                  </div>
                )}
              </div>
              {continuousReasons.length === 0 ? (
                <TxEmpty
                  title={t("No continuous blockers reported")}
                  text={t("All preflight requirements are clear.")}
                />
              ) : (
                continuousReasons.map((reason, idx) => (
                  <div key={`${reason.code}-${idx}`} className="rec-reason-item">
                    <div className="rec-reason-head">
                      <span className="rec-badge" data-tone="warn">{reason.code}</span>
                      {reason.requirement && <span className="rec-code">{reason.requirement}</span>}
                    </div>
                    <div className="rec-reason-msg">{reason.message}</div>
                    {reason.nextStep && (
                      <div className="rec-reason-next">
                        {t("Next step: {step}", { step: reason.nextStep })}
                      </div>
                    )}
                    {reason.evidence && (
                      <div className="rec-reason-ev">
                        {t("Evidence: {evidence}", { evidence: reason.evidence })}
                      </div>
                    )}
                  </div>
                ))
              )}
            </TxDisclosure>
          </TxSettingsGroup>
        </TxSettingsPage>
      </div>

      {/* Confirmation dialog required before invoking POST /import */}
      <TxDialog
        open={confirmImport !== null}
        onOpenChange={open => { if (!open && !importing) setConfirmImport(null); }}
        title={t("Confirm history import")}
        footer={
          <>
            <TxButton size="sm" variant="quiet" disabled={importing} onClick={() => setConfirmImport(null)}>
              {t("Cancel")}
            </TxButton>
            <TxButton size="sm" variant="primary" loading={importing} onClick={() => void handleConfirmImport()}>
              {t("Confirm import")}
            </TxButton>
          </>
        }
      >
        {confirmImport && (
          <div className="tx-col">
            <p>
              {t("Import verified historical replay snapshots from Quant run {name}?", {
                name: confirmImport.name || confirmImport.runId,
              })}
            </p>
            <dl className="rec-kv">
              <dt>{t("Object ID")}</dt><dd className="tx-num">{confirmImport.objectId}</dd>
              <dt>{t("Run ID")}</dt><dd className="tx-num">{confirmImport.runId}</dd>
              <dt>{t("Profile")}</dt><dd>{confirmImport.profile}</dd>
              <dt>{t("Channels")}</dt><dd>{confirmImport.channels.map(channelLabel).join(", ") || "—"}</dd>
            </dl>
            <p className="rec-sub">
              {t("Imported snapshots are marked historical replay only. They never trigger live notifications, alter daily watch lists or start automatic schedules.")}
            </p>
          </div>
        )}
      </TxDialog>
    </div>
  );
}
