import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  TxAlert, TxButton, TxDialog, TxDisclosure, TxField, TxIcon, TxInput, TxRow, TxSelect,
  TxSettingsGroup, TxSettingsNote, TxSettingsPage, TxSkeleton, TxStatus, TxSwitch, TxTable, TxTd, TxTh,
  type ModuleContext,
} from "@talyx/sdk";
import { errorInfo, recommendationApi } from "./api";
import { t } from "./i18n";
import {
  activationLabel, blockingCodeLabel, blockingNextStep, channelLabel, jobPhaseLabel, jobStateLabel, modeLabel,
  noticeKindLabel, poolLabel, quantModeLabel, quantSourceLabel, shortStrategyName, strategyRationaleText, templateLabel,
} from "./labels";
import {
  actualMetrics, buildDraftRecipe, createRequestId, isBusy, isIsoDate, matchScoreLabel, normalizeContinuousReasons,
  selectionReason, stamp, suggestedReplayDate,
  type Binding, type Dashboard, type Job, type MissingStock, type Payload, type QuantSignal, type Recipe, type Source,
  type Template,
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

type PreviewState = {
  status: string;
  sessionDate?: string | null;
  payload?: Payload | null;
  message?: string;
  blockingCodes?: string[];
  missingStocks?: MissingStock[];
  tentative?: boolean;
  completeCount?: number;
};

export function QuantSignalChoices({
  signals, selectedId, onSelect, loading = false, emptyText, error, onRetry,
}: {
  signals: QuantSignal[];
  selectedId?: string;
  onSelect?: (signal: QuantSignal) => void;
  loading?: boolean;
  emptyText?: string;
  error?: string | null;
  onRetry?: () => void;
}) {
  if (loading) return <div className="rec-pad" aria-busy="true"><TxSkeleton width="50%" /><TxSkeleton width="90%" /></div>;
  if (error) {
    return (
      <div className="rec-pad">
        <TxAlert tone="failed" title={t("Failed to load Quant signals")}
          actions={onRetry ? <TxButton size="sm" onClick={onRetry}>{t("Retry")}</TxButton> : undefined}>
          {error}
        </TxAlert>
      </div>
    );
  }
  if (signals.length === 0) {
    return <TxSettingsNote>{emptyText ?? t("No Quant signals in this workspace yet. Create a signal in Quant first.")}</TxSettingsNote>;
  }
  return (
    <div className="rec-quant-list" role="listbox" aria-label={t("Quant signals")}>
      {signals.map(signal => (
        <div
          key={signal.objectId}
          role="option"
          tabIndex={0}
          aria-selected={selectedId === signal.objectId}
          className="rec-binding-row rec-quant-choice"
          data-selected={selectedId === signal.objectId ? "true" : "false"}
          onClick={() => onSelect?.(signal)}
          onKeyDown={event => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              onSelect?.(signal);
            }
          }}
        >
          <span className="rec-binding-copy">
            <span className="rec-binding-name">{signal.name}</span>
            <span className="rec-binding-detail">
              <span className="rec-badge" data-tone="select">{quantModeLabel(signal.mode)}</span>
              {" · "}
              {typeof signal.universe === "string"
                ? poolLabel(signal.universe)
                : signal.universe.join(", ")}
              {" · "}
              {t("Version {version}", { version: signal.version })}
            </span>
          </span>
        </div>
      ))}
    </div>
  );
}

export function ManageView({
  ctx, dashboard, actionBusy, onToggleBinding, onStartRun, onCancelJob, onSetNotifications,
  onRefreshDashboard, onOpenSnapshotId,
}: ManageViewProps) {
  const api = useMemo(() => recommendationApi(ctx), [ctx]);

  const [sources, setSources] = useState<Source[]>([]);
  const [sourcesLoading, setSourcesLoading] = useState(false);
  const [sourcesError, setSourcesError] = useState<{ code: string; message: string; traceId?: string; permission: boolean } | null>(null);
  const [inspectingKey, setInspectingKey] = useState<string | null>(null);
  const [confirmImport, setConfirmImport] = useState<Source | null>(null);
  const [importing, setImporting] = useState(false);
  const [sourceActionError, setSourceActionError] = useState<string | null>(null);
  const [notifyBusy, setNotifyBusy] = useState(false);
  const [sourcesLoaded, setSourcesLoaded] = useState(false);

  const [editorOpen, setEditorOpen] = useState(false);
  const [editingRecipe, setEditingRecipe] = useState<Recipe | null>(null);
  const [templateId, setTemplateId] = useState("");
  const [recipeName, setRecipeName] = useState("");
  const [pool, setPool] = useState("000905.SH");
  const [lookback, setLookback] = useState(250);
  const [topN, setTopN] = useState(20);
  const [turnoverWindow, setTurnoverWindow] = useState(20);
  const [preview, setPreview] = useState<PreviewState | null>(null);
  const [previewDate, setPreviewDate] = useState("");
  const [editorBusy, setEditorBusy] = useState(false);
  const [editorError, setEditorError] = useState<string | null>(null);
  const previewSeqRef = useRef(0);
  const [manualDateRecipe, setManualDateRecipe] = useState<Recipe | null>(null);
  const [manualDate, setManualDate] = useState("");
  const [quantOpen, setQuantOpen] = useState(false);
  const [quantList, setQuantList] = useState<QuantSignal[] | null>(null);
  const [quantLoading, setQuantLoading] = useState(false);
  const [quantLoadError, setQuantLoadError] = useState<string | null>(null);
  const [quantError, setQuantError] = useState<string | null>(null);
  const [quantObjectId, setQuantObjectId] = useState("");
  const [quantName, setQuantName] = useState("");
  const [quantTopN, setQuantTopN] = useState(20);
  const [quantDirection, setQuantDirection] = useState<"desc" | "asc">("desc");
  const [quantPreviewDate, setQuantPreviewDate] = useState("");
  const [quantPreview, setQuantPreview] = useState<PreviewState | null>(null);
  const [quantBusy, setQuantBusy] = useState(false);
  const [syncBusyId, setSyncBusyId] = useState<string | null>(null);

  const templates: Template[] = useMemo(() => {
    if (dashboard.templates && dashboard.templates.length > 0) return dashboard.templates;
    return dashboard.recipes.map(recipe => ({ ...recipe, templateId: recipe.templateId || recipe.recipeId, name: recipe.strategyName }));
  }, [dashboard.templates, dashboard.recipes]);

  const recipeById = useMemo(
    () => new Map(dashboard.recipes.map(r => [r.recipeId, r])),
    [dashboard.recipes],
  );
  const bindingById = useMemo(
    () => new Map(dashboard.bindings.map(b => [b.bindingId, b])),
    [dashboard.bindings],
  );
  const recipeForBinding = (bindingId: string): Recipe | undefined => {
    const direct = dashboard.recipes.find(r => r.bindingId === bindingId);
    if (direct) return direct;
    const binding = bindingById.get(bindingId);
    return binding?.recipeId ? recipeById.get(binding.recipeId) : undefined;
  };
  const bindingLabel = useCallback((bindingId: string): string => {
    const recipe = recipeForBinding(bindingId);
    if (recipe) return shortStrategyName(recipe);
    const binding = bindingById.get(bindingId);
    if (binding?.recipeId) {
      const matched = recipeById.get(binding.recipeId);
      if (matched) return shortStrategyName(matched);
    }
    return binding?.name || t("Imported history binding");
  }, [dashboard.recipes, bindingById, recipeById]);

  const quantSignals: QuantSignal[] = useMemo(
    () => quantList ?? dashboard.quantSignals ?? [],
    [quantList, dashboard.quantSignals],
  );

  const chooseQuantSignal = (signal: QuantSignal) => {
    setQuantObjectId(signal.objectId);
    setQuantName(signal.name);
    setQuantPreview(null);
    setQuantError(null);
  };

  const loadQuantSignals = useCallback(async (selectFirst = false) => {
    setQuantLoading(true);
    setQuantLoadError(null);
    try {
      const response = await api.quantSignals();
      const items = response.items ?? [];
      setQuantList(items);
      if (selectFirst && items.length > 0) {
        setQuantObjectId(items[0].objectId);
        setQuantName(items[0].name);
      }
    } catch (error) {
      setQuantLoadError(errorInfo(error).message);
    } finally {
      setQuantLoading(false);
    }
  }, [api]);

  const openQuantDialog = () => {
    const existing = dashboard.quantSignals ?? [];
    setQuantError(null);
    setQuantLoadError(null);
    setQuantPreview(null);
    setQuantPreviewDate(suggestedReplayDate(dashboard));
    setQuantOpen(true);
    if (existing.length > 0) {
      setQuantList(existing);
      setQuantObjectId(existing[0].objectId);
      setQuantName(existing[0].name);
    } else {
      setQuantList(null);
      setQuantObjectId("");
      setQuantName("");
      void loadQuantSignals(true);
    }
  };

  const handleQuantPreview = async () => {
    const chosen = quantSignals.find(item => item.objectId === quantObjectId);
    if (!quantObjectId || !chosen) return;
    setQuantError(null);
    setQuantBusy(true);
    try {
      const result = await api.previewQuant({
        quantObjectId,
        name: quantName.trim() || chosen.name,
        topN: Number(quantTopN),
        direction: quantDirection,
        ...(isIsoDate(quantPreviewDate) ? { sessionDate: quantPreviewDate } : {}),
      });
      setQuantPreview(result as PreviewState);
    } catch (error) {
      setQuantError(errorInfo(error).message);
    } finally {
      setQuantBusy(false);
    }
  };

  const handleQuantSave = async () => {
    const name = quantName.trim();
    if (!quantObjectId) {
      setQuantError(t("Choose a Quant signal first."));
      return;
    }
    if (!name) {
      setQuantError(t("Please enter a strategy name."));
      return;
    }
    setQuantError(null);
    setQuantBusy(true);
    try {
      await api.createFromQuant({ quantObjectId, name, topN: Number(quantTopN), direction: quantDirection });
      setQuantOpen(false);
      setQuantPreview(null);
      await onRefreshDashboard();
    } catch (error) {
      setQuantError(errorInfo(error).message);
    } finally {
      setQuantBusy(false);
    }
  };

  const handleQuantSync = async (recipe: Recipe) => {
    setEditorError(null);
    setSyncBusyId(recipe.recipeId);
    try {
      await api.syncQuant(recipe.recipeId);
      await onRefreshDashboard();
    } catch (error) {
      setEditorError(errorInfo(error).message);
    } finally {
      setSyncBusyId(null);
    }
  };

  const loadSources = useCallback(async () => {
    setSourcesLoading(true);
    setSourcesError(null);
    try {
      const response = await api.sources();
      setSources(response.items ?? []);
      setSourcesLoaded(true);
    } catch (error) {
      setSourcesError(errorInfo(error));
    } finally {
      setSourcesLoading(false);
    }
  }, [api]);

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

  const chosenTemplate = useMemo(
    () => templates.find(item => item.templateId === templateId) ?? templates[0],
    [templates, templateId],
  );

  // Any draft change invalidates the old preview and ignores a preview response that is still in flight.
  useEffect(() => {
    previewSeqRef.current += 1;
    setPreview(null);
    setEditorError(null);
    setEditorBusy(false);
  }, [editorOpen, templateId, pool, lookback, topN, turnoverWindow, previewDate, recipeName, editingRecipe?.recipeId]);

  const resetEditorFrom = (source: Recipe | Template | undefined) => {
    const template = source ?? templates[0];
    setTemplateId(template?.templateId ?? template?.recipeId ?? "");
    setPool(template?.universe.indexSymbol ?? "000905.SH");
    setLookback(template?.factor.lookbackWindow ?? 250);
    setTopN(template?.ranking.topN ?? 20);
    setTurnoverWindow(template?.factor.turnoverWindow ?? 20);
  };

  const openNew = () => {
    setEditingRecipe(null);
    const base = templates[0];
    resetEditorFrom(base);
    setRecipeName("");
    setPreview(null);
    setPreviewDate(suggestedReplayDate(dashboard));
    setEditorError(null);
    setEditorOpen(true);
  };

  const openEdit = (recipe: Recipe) => {
    setEditingRecipe(recipe);
    resetEditorFrom(recipe);
    setRecipeName(recipe.strategyName);
    setPreview(null);
    setPreviewDate(suggestedReplayDate(dashboard));
    setEditorError(null);
    setEditorOpen(true);
  };

  const overridesForEditor = () => {
    const overrides: Record<string, unknown> = {
      indexSymbol: pool,
      lookbackWindow: Number(lookback),
      topN: Number(topN),
    };
    const kind = (editingRecipe ?? chosenTemplate)?.factor.kind;
    if (kind === "mean_turnover" || kind === "lowvol_lowturn_composite") {
      overrides.turnoverWindow = Number(turnoverWindow);
    }
    if (kind === "momentum_skip") {
      const baseSkip = (editingRecipe ?? chosenTemplate)?.factor.skipBars ?? 20;
      if (Number(lookback) <= baseSkip) {
        setEditorError(t("Lookback window must be larger than the momentum skip window."));
        return null;
      }
      overrides.skipBars = baseSkip;
    }
    return overrides;
  };

  const handlePreview = async () => {
    setEditorError(null);
    const overrides = overridesForEditor();
    if (!overrides) return;
    const seq = ++previewSeqRef.current;
    setEditorBusy(true);
    try {
      const result = await api.previewRecipe({
        ...(editingRecipe ? { recipeId: editingRecipe.recipeId } : { templateId: chosenTemplate?.templateId }),
        name: recipeName || editingRecipe?.strategyName || chosenTemplate?.name || "Strategy",
        overrides,
        ...(isIsoDate(previewDate) ? { sessionDate: previewDate } : {}),
      });
      if (seq !== previewSeqRef.current) return;
      setPreview(result as PreviewState);
    } catch (error) {
      if (seq === previewSeqRef.current) setEditorError(errorInfo(error).message);
    } finally {
      if (seq === previewSeqRef.current) setEditorBusy(false);
    }
  };

  const handleSave = async () => {
    setEditorError(null);
    const overrides = overridesForEditor();
    if (!overrides) return;
    const name = recipeName.trim();
    if (!name) {
      setEditorError(t("Please enter a strategy name."));
      return;
    }
    setEditorBusy(true);
    try {
      if (editingRecipe) {
        await api.updateRecipe(editingRecipe.recipeId, { name, overrides });
      } else {
        await api.createRecipe({ templateId: chosenTemplate?.templateId || "", name, overrides });
      }
      setEditorOpen(false);
      setPreview(null);
      await onRefreshDashboard();
    } catch (error) {
      setEditorError(errorInfo(error).message);
    } finally {
      setEditorBusy(false);
    }
  };

  const handleCopy = async (recipe: Recipe) => {
    setEditorError(null);
    try {
      await api.copyRecipe(recipe.recipeId, {});
      await onRefreshDashboard();
    } catch (error) {
      setEditorError(errorInfo(error).message);
    }
  };

  const continuousReasons = useMemo(
    () => normalizeContinuousReasons(dashboard.continuous?.reasons),
    [dashboard.continuous?.reasons],
  );
  const replayDateDefault = suggestedReplayDate(dashboard);
  const bindingRows = useMemo(() => {
    const seen = new Set<string>();
    const rows: { id: string; title: string; recipe?: Recipe; binding?: Binding }[] = [];
    for (const recipe of dashboard.recipes) {
      seen.add(recipe.bindingId);
      rows.push({ id: recipe.bindingId, title: recipe.displayName || recipe.strategyName, recipe, binding: bindingById.get(recipe.bindingId) });
    }
    for (const binding of dashboard.bindings) {
      if (seen.has(binding.bindingId)) continue;
      rows.push({ id: binding.bindingId, title: binding.name ?? binding.recipeId ?? t("Imported history binding"),
        recipe: binding.recipeId ? recipeById.get(binding.recipeId) : undefined, binding });
    }
    return rows;
  }, [dashboard.recipes, dashboard.bindings, bindingById, recipeById]);

  const previewRows = preview?.payload?.targets ?? preview?.payload?.ranking?.slice(0, preview?.payload?.targets?.length ? preview.payload.targets.length : 10) ?? [];
  const quantPreviewRows = quantPreview?.payload?.targets ?? quantPreview?.payload?.ranking?.slice(0, 10) ?? [];
  const previewBase = editingRecipe ?? chosenTemplate as Recipe | undefined;
  const previewRecipe = buildDraftRecipe(previewBase, {
    name: recipeName,
    indexSymbol: pool,
    lookbackWindow: Number(lookback),
    topN: Number(topN),
    turnoverWindow: Number(turnoverWindow),
    skipBars: previewBase?.factor.skipBars,
  });

  return (
    <div className="rec-scroll">
      <div className="rec-manage-wrap">
        <TxSettingsPage lede={t("Manage your daily strategies. Run a trial, then use manual runs or turn on automatic post-close updates.")}>
          <TxSettingsGroup
            title={t("My strategies")}
            detail={t("Create from a template, copy, tune the stock pool, window and top count. Built-in strategies stay unchanged.")}
            action={
              <>
                <TxButton size="sm" onClick={openQuantDialog}>
                  <TxIcon name="plus" />
                  {t("Add strategy from Quant")}
                </TxButton>
                <TxButton size="sm" variant="primary" onClick={openNew}>
                  <TxIcon name="plus" />
                  {t("New strategy")}
                </TxButton>
              </>
            }
          >
            {dashboard.recipes.length === 0 ? (
              <TxSettingsNote>{t("No strategies yet.")}</TxSettingsNote>
            ) : dashboard.recipes.map(recipe => {
              const binding = bindingById.get(recipe.bindingId);
              const busy = dashboard.jobs.some(job => job.bindingId === recipe.bindingId && isBusy(job));
              const enabled = binding?.activation === "enabled";
              const verified = Boolean(binding?.verified);
              const isQuant = recipe.sourceKind === "quant_signal" || recipe.factor.kind === "quant_signal";
              const matchedQuantSignal = quantSignals.find(signal => signal.objectId === recipe.quant?.objectId);
              const quantUpdate = Boolean(recipe.hasUpdate ?? (matchedQuantSignal
                ? (matchedQuantSignal.version !== recipe.quant?.version
                  || matchedQuantSignal.projectDigest !== recipe.quant?.projectDigest)
                : false));
              const quantUniverse = typeof matchedQuantSignal?.universe === "string"
                ? String(matchedQuantSignal.universe)
                : (recipe.quant?.symbols?.join(", ") || recipe.universe.indexSymbol || "—");
              return (
                <div className="rec-strategy-row" key={recipe.recipeId}>
                  <div className="rec-binding-copy">
                    <div className="rec-binding-name">
                      {recipe.strategyName || shortStrategyName(recipe)}
                      <span className="rec-badge" data-tone={recipe.custom || isQuant ? "select" : "muted"}>
                        {isQuant ? t("Quant") : (recipe.custom ? t("Custom") : t("Built-in"))}
                      </span>
                      {recipe.custom && !isQuant && <span className="rec-sub"> {recipe.customVersion ?? recipe.recipeVersion}</span>}
                      {isQuant && <span className="rec-sub"> {recipe.quant?.version != null ? `v${recipe.quant.version}` : recipe.recipeVersion}</span>}
                    </div>
                    <div className="rec-binding-detail">{strategyRationaleText(recipe)}</div>
                    <div className="rec-binding-detail">
                      {isQuant ? (
                        <>
                          {quantSourceLabel(recipe)} · {t("Universe")}: {quantUniverse} · {t("Top N")}: {recipe.ranking.topN} · {t("Direction")}: {recipe.ranking.direction === "asc" ? t("Lower score first") : t("Higher score first")}
                        </>
                      ) : (
                        <>
                          {t("Pool")}: {poolLabel(recipe.universe.indexSymbol)} · {t("Window")}: {recipe.factor.lookbackWindow} {t("days")} · {t("Top N")}: {recipe.ranking.topN}
                        </>
                      )}
                      {binding ? ` · ${verified ? t("Verified") : t("Not verified")} · ${activationLabel(binding.activation)}` : ` · ${t("Not started")}`}
                    </div>
                    {isQuant && quantUpdate && (
                      <div className="rec-binding-detail rec-quant-update">
                        <span className="rec-badge" data-tone="warn">{t("A newer Quant version is available")}</span>
                      </div>
                    )}
                  </div>
                  <div className="rec-action-row">
                    {isQuant && quantUpdate && (
                      <TxButton size="sm" loading={syncBusyId === recipe.recipeId} disabled={actionBusy || syncBusyId === recipe.recipeId} onClick={() => void handleQuantSync(recipe)}>
                        {t("Sync latest version")}
                      </TxButton>
                    )}
                    <label className="rec-auto-switch">
                      <span className="rec-meta-label">{t("Auto after close")}</span>
                      <TxSwitch
                        label={t("Auto after close")}
                        hideLabel
                        checked={enabled}
                        disabled={actionBusy || !binding || !verified}
                        onCheckedChange={next => { if (binding) void onToggleBinding(binding, next); }}
                      />
                    </label>
                    <TxButton
                      size="sm"
                      disabled={actionBusy || busy}
                      title={t("Trial on the most recent complete trading day")}
                      onClick={() => void onStartRun(recipe, "replay", "")}
                    >
                      <TxIcon name="history" />
                      {t("Trial run")}
                    </TxButton>
                    <TxButton
                      size="sm"
                      variant="primary"
                      disabled={actionBusy || busy || !verified}
                      title={verified ? t("Run once now; the auto switch stays unchanged") : t("Run a trial first")}
                      onClick={() => void onStartRun(recipe, "forward", "")}
                    >
                      <TxIcon name="play" />
                      {t("Run once")}
                    </TxButton>
                    {verified && (
                      <TxButton
                        size="sm"
                        variant="quiet"
                        disabled={actionBusy || busy}
                        title={t("Manually backfill a specific trading date")}
                        onClick={() => { setManualDateRecipe(recipe); setManualDate(replayDateDefault); }}
                      >
                        {t("Backfill date")}
                      </TxButton>
                    )}
                    {recipe.custom && (
                      <>
                        <TxButton size="sm" variant="quiet" disabled={actionBusy} onClick={() => openEdit(recipe)}>
                          {t("Edit")}
                        </TxButton>
                      </>
                    )}
                    <TxButton size="sm" variant="quiet" disabled={actionBusy} onClick={() => void handleCopy(recipe)}>
                      {t("Copy")}
                    </TxButton>
                  </div>
                </div>
              );
            })}
            {editorError && !editorOpen && (
              <div className="rec-pad"><TxAlert tone="failed" title={t("Action failed")}>{editorError}</TxAlert></div>
            )}
          </TxSettingsGroup>

          <TxSettingsGroup
            title={t("Advanced / system diagnostics")}
            detail={t("Engineering diagnostics for support and audits. Normal daily use does not require these details.")}
          >
            <TxDisclosure label={t("Quant history imports (review only)")} defaultOpen={false}>
              <TxSettingsNote>
                {t("Quant imports add historical decisions and simulated records for review only; they are not daily strategies.")}
              </TxSettingsNote>
              <div className="rec-pad">
                <TxButton size="sm" loading={sourcesLoading} onClick={() => void loadSources()}>
                  <TxIcon name="refresh" />
                  {t("Refresh sources")}
                </TxButton>
              </div>
              {!sourcesLoaded && !sourcesLoading && !sourcesError && (
                <TxSettingsNote>{t("Inspect completed Quant strategy runs before importing their verified decision and simulation history as replay snapshots.")}</TxSettingsNote>
              )}
              {sourceActionError && (
                <div className="rec-pad"><TxAlert tone="failed" title={t("Source action failed")}>{sourceActionError}</TxAlert></div>
              )}
              {sourcesError ? (
                <div className="rec-pad">
                  <TxAlert tone="failed" title={sourcesError.permission ? t("Permission denied reading sources") : t("Failed to load sources")}
                    actions={<TxButton size="sm" onClick={() => void loadSources()}>{t("Retry")}</TxButton>}>
                    {sourcesError.message}
                  </TxAlert>
                </div>
              ) : sourcesLoading ? (
                <div className="rec-pad" aria-busy="true"><TxSkeleton width="50%" /><TxSkeleton width="90%" /></div>
              ) : sourcesLoaded && sources.length === 0 ? (
                <TxSettingsNote>{t("No completed Quant strategy runs were found in this workspace.")}</TxSettingsNote>
              ) : sources.map(source => {
                const key = `${source.objectId}:${source.runId}`;
                const busyThis = inspectingKey === key;
                const alreadyImported = bindingById.has(source.bindingId);
                const totalsText = source.totals
                  ? Object.entries(source.totals).map(([k, v]) => `${k}=${String(v)}`).join(" · ") : "";
                return (
                  <div className="rec-binding-row" key={key}>
                    <div className="rec-binding-copy">
                      <div className="rec-binding-name">{source.name || source.runId}</div>
                      <div className="rec-binding-detail">
                        {t("Profile {profile} · Run {run}", { profile: source.profile, run: source.runId.slice(0, 16) })}
                        {source.channels.length > 0 ? ` · ${source.channels.map(channelLabel).join(", ")}` : ""}
                        {totalsText ? ` · ${totalsText}` : ""}
                      </div>
                    </div>
                    <div className="rec-action-row">
                      <TxButton size="sm" loading={busyThis} disabled={actionBusy || importing} onClick={() => void handleInspect(source)}>
                        <TxIcon name="file-search" />{t("Inspect")}
                      </TxButton>
                      <TxButton size="sm" variant="primary" disabled={actionBusy || importing || busyThis || alreadyImported}
                        onClick={() => setConfirmImport(source)}>
                        <TxIcon name="download-box" />{alreadyImported ? t("Imported") : t("Import")}
                      </TxButton>
                    </div>
                  </div>
                );
              })}
            </TxDisclosure>

            <TxDisclosure label={t("Jobs queue ({count})", { count: dashboard.jobs.length })} defaultOpen={false}>
              {dashboard.jobs.length === 0 ? (
                <TxSettingsNote>{t("No runs or imports recorded yet.")}</TxSettingsNote>
              ) : (
                <div className="rec-table-wrap">
                  <TxTable density="compact">
                    <thead>
                      <tr>
                        <TxTh>{t("Strategy")}</TxTh><TxTh>{t("Mode")}</TxTh><TxTh>{t("Session")}</TxTh>
                        <TxTh>{t("State")}</TxTh><TxTh>{t("Stage")}</TxTh><TxTh>{t("Created")}</TxTh>
                        <TxTh>{t("Outcome / Details")}</TxTh><TxTh align="right">{t("Action")}</TxTh>
                      </tr>
                    </thead>
                    <tbody>
                      {dashboard.jobs.map(job => {
                        const codes = job.result?.blockingCodes ?? [];
                        const missing = job.result?.missingSymbols ?? [];
                        const nextStep = job.state === "blocked"
                          ? blockingNextStep(codes, job.sessionDate, replayDateDefault) : null;
                        return (
                          <tr key={job.id}>
                            <TxTd>{bindingLabel(job.bindingId)}</TxTd>
                            <TxTd>{modeLabel(job.mode)}</TxTd>
                            <TxTd className="tx-num">{job.sessionDate || "—"}</TxTd>
                            <TxTd><TxStatus tone={jobStatusTone(job.state)} label={jobStateLabel(job.state)} /></TxTd>
                            <TxTd className="rec-sub">
                              {jobPhaseLabel(job.progress?.phase || job.stage)}
                              {job.progress?.done != null && job.progress?.total != null ? ` ${job.progress.done}/${job.progress.total}` : ""}
                            </TxTd>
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
                                        count: job.result?.missingCount ?? missing.length,
                                        symbols: missing.slice(0, 6).join(", "),
                                      })}
                                    </span>
                                  )}
                                  {job.result?.message ? (
                                    <span className="rec-sub">{job.result.message}</span>
                                  ) : (!codes.length && !missing.length && <span className="rec-sub">{t("Blocked by data gate")}</span>)}
                                  {nextStep && <span className="rec-sub">{nextStep}</span>}
                                </div>
                              )}
                              {job.state === "failed" && (
                                <span className="tx-error">{job.result?.message ?? job.result?.error ?? job.result?.errorCode ?? job.result?.code ?? t("Run failed")}</span>
                              )}
                              {job.state === "succeeded" && (
                                <span className="rec-sub">
                                  {job.result?.reused ? t("Reused existing snapshot") : ""}
                                  {job.result?.tentative ? `${job.result?.reused ? " · " : ""}${t("Tentative")}` : ""}
                                  {job.result?.snapshotId ? `${(job.result?.reused || job.result?.tentative) ? " · " : ""}${job.result.snapshotId.slice(0, 12)}` : t("Completed")}
                                </span>
                              )}
                            </TxTd>
                            <TxTd align="right">
                              {job.cancellable && isBusy(job) ? (
                                <TxButton size="sm" disabled={actionBusy} onClick={() => void onCancelJob(job.id)}>
                                  <TxIcon name="stop" />{t("Cancel")}
                                </TxButton>
                              ) : job.state === "succeeded" && job.result?.snapshotId ? (
                                <TxButton size="sm" variant="quiet" onClick={() => onOpenSnapshotId(job.result!.snapshotId!)}>{t("View")}</TxButton>
                              ) : null}
                            </TxTd>
                          </tr>
                        );
                      })}
                    </tbody>
                  </TxTable>
                </div>
              )}
            </TxDisclosure>

            <TxDisclosure label={t("Notifications")} defaultOpen={false}>
              <TxRow
                title={t("Post-close forward notifications")}
                detail={t("Applies only to live forward runs. Historical replay and imports never emit live alerts.")}
              >
                <TxSwitch label={t("Post-close forward notifications")} hideLabel checked={dashboard.notifications}
                  disabled={notifyBusy} onCheckedChange={enabled => void handleNotifyToggle(enabled)} />
              </TxRow>
              {(dashboard.notices?.length ?? 0) > 0 && dashboard.notices!.map(notice => (
                <TxRow key={`${notice.id}-${notice.kind}`}
                  title={<span className="rec-action-row">
                    <span className="rec-badge" data-tone={notice.kind === "blocked" ? "warn" : "select"}>{noticeKindLabel(notice.kind)}</span>
                    <span className="tx-num">{notice.sessionDate}</span>
                  </span>}
                  detail={notice.blockingCodes?.length ? `${stamp(notice.createdAtMs)} · ${notice.blockingCodes.join(", ")}` : stamp(notice.createdAtMs)}>
                  {notice.snapshotId && <TxButton size="sm" variant="quiet" onClick={() => onOpenSnapshotId(notice.snapshotId!)}>{t("View")}</TxButton>}
                </TxRow>
              ))}
            </TxDisclosure>

            <TxDisclosure label={t("Strategy revision details")} defaultOpen={false}>
              {bindingRows.map(({ id, title, binding }) => (
                <div className="rec-binding-row" key={`diag-${id}`}>
                  <div className="rec-binding-copy">
                    <div className="rec-binding-name">{title}</div>
                    <div className="rec-binding-detail">
                      {binding ? t("Revision r{current} · Active {active} · Baseline {run}", {
                        current: binding.currentRevision,
                        active: binding.activeRevision != null ? `r${binding.activeRevision}` : "—",
                        run: binding.baselineRunId.slice(0, 14),
                      }) : t("Not registered yet — run a historical replay to register and verify")}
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
                      <span key={code} className="rec-chip" data-tone="warn">{blockingCodeLabel(code)} ({code})</span>
                    ))}
                  </div>
                )}
              </div>
              {continuousReasons.length === 0 ? (
                <TxSettingsNote>{t("All preflight requirements are clear.")}</TxSettingsNote>
              ) : continuousReasons.map((reason, idx) => (
                <div key={`${reason.code}-${idx}`} className="rec-reason-item">
                  <div className="rec-reason-head">
                    <span className="rec-badge" data-tone="warn">{reason.code}</span>
                    {reason.requirement && <span className="rec-code">{reason.requirement}</span>}
                  </div>
                  <div className="rec-reason-msg">{reason.message}</div>
                  {reason.nextStep && <div className="rec-reason-next">{t("Next step: {step}", { step: reason.nextStep })}</div>}
                  {reason.evidence && <div className="rec-reason-ev">{t("Evidence: {evidence}", { evidence: reason.evidence })}</div>}
                </div>
              ))}
            </TxDisclosure>
          </TxSettingsGroup>
        </TxSettingsPage>
      </div>

      <TxDialog
        open={editorOpen}
        onOpenChange={open => { if (!editorBusy) setEditorOpen(open); }}
        size="wide"
        title={editingRecipe ? t("Edit strategy (new version)") : t("New strategy from template")}
        footer={
          <>
            <TxButton size="sm" variant="quiet" disabled={editorBusy} onClick={() => setEditorOpen(false)}>{t("Cancel")}</TxButton>
            <TxButton size="sm" disabled={editorBusy} loading={editorBusy && preview === null} onClick={() => void handlePreview()}>
              {t("Trial preview")}
            </TxButton>
            <TxButton size="sm" variant="primary" disabled={editorBusy} loading={editorBusy} onClick={() => void handleSave()}>
              {t("Save strategy")}
            </TxButton>
          </>
        }
      >
        <div className="rec-editor">
          {!editingRecipe && (
            <TxField label={t("Template")}>
              <TxSelect value={templateId} onChange={event => {
                setTemplateId(event.target.value);
                const next = templates.find(item => item.templateId === event.target.value);
                resetEditorFrom(next);
              }}>
                {templates.map(template => (
                  <option key={template.templateId} value={template.templateId}>
                    {template.name} · {templateLabel(template.templateId)}
                  </option>
                ))}
              </TxSelect>
            </TxField>
          )}
          <TxField label={t("Strategy name")}>
            <TxInput value={recipeName} maxLength={80} onChange={event => setRecipeName(event.target.value)} />
          </TxField>
          <TxField label={t("Preview trading day (optional)")} error={previewDate === "" || isIsoDate(previewDate) ? undefined : t("Enter a valid YYYY-MM-DD date.")}>
            <TxInput type="date" value={previewDate} onChange={event => setPreviewDate(event.target.value)} />
          </TxField>
          <div className="rec-editor-grid">
            <TxField label={t("Stock pool")}>
              <TxSelect value={pool} onChange={event => setPool(event.target.value)}>
                <option value="000905.SH">{t("CSI 500")}</option>
                <option value="000300.SH">{t("CSI 300")}</option>
                <option value="000906.SH">{t("CSI 800")}</option>
              </TxSelect>
            </TxField>
            <TxField label={t("Lookback window (trading days)")}>
              <TxInput type="number" min={5} max={500} value={lookback}
                onChange={event => setLookback(Number(event.target.value) || 0)} />
            </TxField>
            <TxField label={t("Top N")}>
              <TxInput type="number" min={1} max={100} value={topN}
                onChange={event => setTopN(Number(event.target.value) || 0)} />
            </TxField>
            {(chosenTemplate?.factor.kind === "mean_turnover" || chosenTemplate?.factor.kind === "lowvol_lowturn_composite"
              || editingRecipe?.factor.kind === "mean_turnover" || editingRecipe?.factor.kind === "lowvol_lowturn_composite") && (
              <TxField label={t("Turnover window (trading days)")}>
                <TxInput type="number" min={2} max={500} value={turnoverWindow}
                  onChange={event => setTurnoverWindow(Number(event.target.value) || 0)} />
              </TxField>
            )}
          </div>
          <p className="rec-sub">{strategyRationaleText(previewRecipe)}</p>
          {editorError && <TxAlert tone="failed" title={t("Cannot save strategy")}>{editorError}</TxAlert>}
          {preview && preview.status !== "ready" && (
            <TxAlert tone="watch" title={t("Preview unavailable")}>
              {preview.message || (preview.blockingCodes ?? []).join(", ")}
            </TxAlert>
          )}
          {preview && preview.status === "ready" && preview.payload && (
            <div className="rec-preview">
              <div className="rec-meta-strip">
                <span className="rec-meta-item">
                  <span className="rec-meta-label">{t("Trading day")}</span>
                  <span className="rec-meta-value tx-num">{preview.sessionDate ?? preview.payload.sessionDate ?? "—"}</span>
                </span>
                {preview.tentative && <span className="rec-badge" data-tone="warn">{t("Tentative preview")}</span>}
              </div>
              <div className="rec-table-wrap">
                <TxTable density="compact">
                  <thead>
                    <tr>
                      <TxTh numeric>{t("Rank")}</TxTh><TxTh>{t("Stock")}</TxTh><TxTh numeric>{t("Match score")}</TxTh>
                      <TxTh>{t("Why selected")}</TxTh>
                    </tr>
                  </thead>
                  <tbody>
                    {previewRows.slice(0, 10).map(row => (
                      <tr key={row.instrumentId}>
                        <TxTd numeric>{row.rank ?? "—"}</TxTd>
                        <TxTd className="rec-preview-stock"><span className="rec-code">{row.symbol ?? row.instrumentId}</span> <span className="rec-name">{row.name ?? ""}</span></TxTd>
                        <TxTd numeric>{matchScoreLabel(row, preview.payload!)}</TxTd>
                        <TxTd className="rec-sub rec-preview-reason">{selectionReason(previewRecipe, row)}
                          {previewRecipe && actualMetrics(previewRecipe, row).length > 0
                            ? ` · ${actualMetrics(previewRecipe, row).map(item => `${item.label} ${item.value}`).join(" · ")}` : ""}
                        </TxTd>
                      </tr>
                    ))}
                  </tbody>
                </TxTable>
              </div>
            </div>
          )}
        </div>
      </TxDialog>

      <TxDialog
        open={quantOpen}
        onOpenChange={open => { if (!quantBusy) setQuantOpen(open); }}
        size="wide"
        title={t("Add strategy from Quant")}
        footer={
          <>
            <TxButton size="sm" variant="quiet" disabled={quantBusy} onClick={() => setQuantOpen(false)}>{t("Cancel")}</TxButton>
            <TxButton size="sm" disabled={quantBusy || !quantObjectId} loading={quantBusy && quantPreview === null} onClick={() => void handleQuantPreview()}>
              {t("Trial preview")}
            </TxButton>
            <TxButton size="sm" variant="primary" disabled={quantBusy || !quantObjectId} loading={quantBusy} onClick={() => void handleQuantSave()}>
              {t("Save strategy")}
            </TxButton>
          </>
        }
      >
        <div className="rec-editor">
          <QuantSignalChoices
            signals={quantSignals}
            selectedId={quantObjectId}
            onSelect={chooseQuantSignal}
            loading={quantLoading}
            error={quantLoadError}
            onRetry={() => void loadQuantSignals(true)}
          />
          {quantSignals.length === 0 && !quantLoading && !quantLoadError && (
            <p className="rec-sub">{t("Go to Quant to create a formula, Python, multi-factor or ML signal, then return here.")}</p>
          )}
          {quantObjectId && (
            <>
              <TxField label={t("Strategy name")}>
                <TxInput value={quantName} maxLength={80} onChange={event => setQuantName(event.target.value)} />
              </TxField>
              <TxField label={t("Preview trading day (optional)")} error={quantPreviewDate === "" || isIsoDate(quantPreviewDate) ? undefined : t("Enter a valid YYYY-MM-DD date.")}>
                <TxInput type="date" value={quantPreviewDate} onChange={event => setQuantPreviewDate(event.target.value)} />
              </TxField>
              <div className="rec-editor-grid">
                <TxField label={t("Top N")}>
                  <TxInput type="number" min={1} max={100} value={quantTopN}
                    onChange={event => setQuantTopN(Number(event.target.value) || 0)} />
                </TxField>
                <TxField label={t("Direction")}>
                  <TxSelect value={quantDirection} onChange={event => setQuantDirection(event.target.value === "asc" ? "asc" : "desc")}>
                    <option value="desc">{t("Higher score first")}</option>
                    <option value="asc">{t("Lower score first")}</option>
                  </TxSelect>
                </TxField>
              </div>
              {quantError && <TxAlert tone="failed" title={t("Cannot save strategy")}>{quantError}</TxAlert>}
              {quantPreview && quantPreview.status !== "ready" && (
                <TxAlert tone="watch" title={t("Preview unavailable")}>
                  {quantPreview.message || (quantPreview.blockingCodes ?? []).join(", ")}
                </TxAlert>
              )}
              {quantPreview && quantPreview.status === "ready" && quantPreview.payload && (
                <div className="rec-preview">
                  <div className="rec-meta-strip">
                    <span className="rec-meta-item">
                      <span className="rec-meta-label">{t("Trading day")}</span>
                      <span className="rec-meta-value tx-num">{quantPreview.sessionDate ?? quantPreview.payload.sessionDate ?? "—"}</span>
                    </span>
                    {quantPreview.tentative && <span className="rec-badge" data-tone="warn">{t("Tentative preview")}</span>}
                  </div>
                  <div className="rec-table-wrap">
                    <TxTable density="compact">
                      <thead>
                        <tr>
                          <TxTh numeric>{t("Rank")}</TxTh><TxTh>{t("Stock")}</TxTh><TxTh numeric>{t("Match score")}</TxTh>
                          <TxTh>{t("Why selected")}</TxTh>
                        </tr>
                      </thead>
                      <tbody>
                        {quantPreviewRows.slice(0, 10).map(row => (
                          <tr key={row.instrumentId}>
                            <TxTd numeric>{row.rank ?? "—"}</TxTd>
                            <TxTd className="rec-preview-stock"><span className="rec-code">{row.symbol ?? row.instrumentId}</span> <span className="rec-name">{row.name ?? ""}</span></TxTd>
                            <TxTd numeric>{matchScoreLabel(row, quantPreview.payload!)}</TxTd>
                            <TxTd className="rec-sub rec-preview-reason">
                              {row.matchReason ?? selectionReason(undefined, row)}
                              {row.rawValue != null ? ` · ${t("Raw score")} ${Number(row.rawValue).toFixed(4)}` : ""}
                            </TxTd>
                          </tr>
                        ))}
                      </tbody>
                    </TxTable>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </TxDialog>

      <TxDialog
        open={manualDateRecipe !== null}
        onOpenChange={open => { if (!open) setManualDateRecipe(null); }}
        title={t("Backfill a specific trading date")}
        footer={
          <>
            <TxButton size="sm" variant="quiet" onClick={() => setManualDateRecipe(null)}>{t("Cancel")}</TxButton>
            <TxButton
              size="sm"
              variant="primary"
              disabled={actionBusy || !isIsoDate(manualDate)}
              onClick={() => {
                const recipe = manualDateRecipe;
                const picked = manualDate;
                setManualDateRecipe(null);
                if (recipe) void onStartRun(recipe, "forward", picked);
              }}
            >
              {t("Run once")}
            </TxButton>
          </>
        }
      >
        {manualDateRecipe && (
          <div className="rec-editor">
            <p className="rec-sub">
              {t("For dates beyond the automatic 5-trading-day backfill window, run one explicit trading day manually. The auto switch stays unchanged.")}
            </p>
            <TxField label={t("Trading day")} error={isIsoDate(manualDate) ? undefined : t("Enter a valid YYYY-MM-DD date.")}>
              <TxInput type="date" value={manualDate} onChange={event => setManualDate(event.target.value)} />
            </TxField>
          </div>
        )}
      </TxDialog>

      <TxDialog
        open={confirmImport !== null}
        onOpenChange={open => { if (!open && !importing) setConfirmImport(null); }}
        title={t("Confirm history import")}
        footer={
          <>
            <TxButton size="sm" variant="quiet" disabled={importing} onClick={() => setConfirmImport(null)}>{t("Cancel")}</TxButton>
            <TxButton size="sm" variant="primary" loading={importing} onClick={() => void handleConfirmImport()}>{t("Confirm import")}</TxButton>
          </>
        }
      >
        {confirmImport && (
          <div className="tx-col">
            <p>{t("Import verified historical replay snapshots from Quant run {name}?", { name: confirmImport.name || confirmImport.runId })}</p>
            <p className="rec-sub">{t("Imported snapshots are marked historical replay only. They never trigger live notifications, alter daily watch lists or start automatic schedules.")}</p>
          </div>
        )}
      </TxDialog>
    </div>
  );
}
