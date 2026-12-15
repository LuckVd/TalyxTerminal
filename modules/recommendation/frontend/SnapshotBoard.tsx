import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import {
  TxButton, TxDetails, TxDisclosure, TxEmpty, TxIcon, TxIconButton, TxInspector, TxSearch,
  TxSection, TxSegmented, TxSplit, TxTable, TxTd, TxTh,
} from "@talyx/sdk";
import { t } from "./i18n";
import {
  channelLabel, coverageClassLabel, directionLabel, exitReasonLabel, matchScoreNote, missingFieldLabel, modeLabel,
  outcomeLabel, scoreMeaning, strategyRationaleText, watchStatusLabel,
} from "./labels";
import {
  actualMetrics, classifyRankChange, fixed, formatMarketCap, formatRankDeltaNumber, isComparableDiff, isLiveSnapshot,
  lists, matchScoreLabel, percent, searchRank, selectionReason, stamp,
  type Channel, type Order, type Payload, type Recipe, type Snapshot, type SnapshotEvent, type SortKey, type Stock, type Summary,
} from "./model";

interface SnapshotBoardProps {
  snapshot: Snapshot;
  summary?: Summary;
  recipe?: Recipe;
  channel: Channel;
  splitWidth: number;
  onSplitWidth: (width: number) => void;
  narrow: boolean;
  onLookupInstrument?: (instrumentId: string) => void;
  today?: string;
}

type WatchViewFilter = "selected" | "entered" | "retained" | "ranking";
type DecisionViewFilter = "targets" | "ranking";
type SimViewTab = "orders" | "unfilled" | "weights" | "events";

function badgeToneForWatchStatus(status?: string): "select" | "warn" | "muted" | undefined {
  if (status === "entered") return "select";
  if (status === "exited") return "warn";
  if (status === "first_observation" || !status) return "muted";
  return undefined;
}

function renderDeltaCell(row: Stock, first: boolean) {
  if (first) return <span className="rec-delta" data-kind="first">{t("First")}</span>;
  const kind = classifyRankChange(row.rankChange, false);
  if (kind === "unknown") {
    return <span className="rec-delta" data-kind="unknown">{row.previousRank == null ? t("New") : "—"}</span>;
  }
  return <span className="rec-delta" data-kind={kind}>{formatRankDeltaNumber(row.rankChange)}</span>;
}

export function SnapshotBoard({
  snapshot, summary, recipe, channel, splitWidth, onSplitWidth, narrow, onLookupInstrument, today,
}: SnapshotBoardProps) {
  const payload: Payload = snapshot.payload ?? {};
  const effectiveChannel: Channel = payload.channel ?? summary?.channel ?? channel;
  const effectiveMode = payload.mode ?? summary?.mode ?? "replay";
  const effectiveValidity = payload.validity ?? snapshot.validity ?? summary?.validity ?? "historical";
  const effectiveOutcome = payload.outcome ?? summary?.outcome ?? "";
  const sessionDate = payload.sessionDate ?? summary?.sessionDate ?? "—";
  const live = isLiveSnapshot({
    mode: effectiveMode, validity: effectiveValidity, realtime: payload.realtime,
    tentative: Boolean(payload.tentative), sessionDate,
  }, today);

  const grouped = useMemo(() => lists(payload), [payload]);
  const diff = payload.diff;
  const first = Boolean(diff?.first);
  const comparable = isComparableDiff(diff);
  const tentative = Boolean(payload.tentative || payload.dataQuality?.status === "tentative");
  const missingStocks = payload.missingStocks ?? [];
  const metricText = (row: Stock) => {
    const metrics = actualMetrics(recipe, row);
    return metrics.length ? metrics.map(item => `${item.label} ${item.value}`).join(" · ") : "—";
  };

  const [watchFilter, setWatchFilter] = useState<WatchViewFilter>("selected");
  const [decisionFilter, setDecisionFilter] = useState<DecisionViewFilter>("targets");
  const [simTab, setSimTab] = useState<SimViewTab>("orders");
  const [query, setQuery] = useState("");
  const [sortBy, setSortBy] = useState<SortKey>("rank");
  const [descending, setDescending] = useState(false);
  const [pickedId, setPickedId] = useState<string | null>(null);
  const [pickedSimIdx, setPickedSimIdx] = useState<number>(0);
  const tableBoxRef = useRef<HTMLDivElement>(null);

  const watchRows = useMemo(() => {
    const base = watchFilter === "selected" ? grouped.selected
      : watchFilter === "entered" ? grouped.entered
      : watchFilter === "retained" ? grouped.retained
      : grouped.ranking;
    return searchRank(base, query, sortBy, descending);
  }, [grouped, watchFilter, query, sortBy, descending]);

  const decisionRows = useMemo(() => {
    const base = decisionFilter === "targets" ? grouped.selected : grouped.ranking;
    return searchRank(base, query, sortBy, descending);
  }, [grouped, decisionFilter, query, sortBy, descending]);

  const allWatchInspectable = useMemo(() => {
    const map = new Map<string, Stock>();
    const merge = (row: Stock) => {
      const prev = map.get(row.instrumentId);
      map.set(row.instrumentId, prev ? { ...prev, ...row, previousRank: row.previousRank ?? prev.previousRank, exitReason: row.exitReason ?? prev.exitReason } : row);
    };
    for (const row of grouped.ranking) merge(row);
    for (const row of grouped.excluded) merge(row);
    for (const row of grouped.selected) merge(row);
    for (const row of grouped.exited) merge(row);
    return map;
  }, [grouped]);

  const activeRows = effectiveChannel === "watch" ? watchRows : effectiveChannel === "decision" ? decisionRows : [];

  useEffect(() => {
    setQuery("");
    setSortBy("rank");
    setDescending(false);
    setPickedSimIdx(0);
    if (effectiveChannel === "watch") {
      setWatchFilter("selected");
      setPickedId(grouped.selected[0]?.instrumentId ?? grouped.ranking[0]?.instrumentId ?? null);
    } else if (effectiveChannel === "decision") {
      setDecisionFilter("targets");
      setPickedId(grouped.selected[0]?.instrumentId ?? grouped.ranking[0]?.instrumentId ?? null);
    } else {
      setPickedId(null);
      const hasOrders = (payload.simulation?.orders?.length ?? 0) > 0;
      const hasEvents = (payload.events?.length ?? 0) > 0;
      setSimTab(hasOrders ? "orders" : hasEvents ? "events" : "weights");
    }
  }, [snapshot.snapshotId, effectiveChannel]);

  const pickedStock: Stock | null = useMemo(() => {
    if (pickedId && allWatchInspectable.has(pickedId)) return allWatchInspectable.get(pickedId) ?? null;
    return activeRows[0] ?? null;
  }, [pickedId, allWatchInspectable, activeRows]);

  useEffect(() => {
    if (pickedId) {
      tableBoxRef.current?.querySelector('tr[data-picked="true"]')?.scrollIntoView({ block: "nearest" });
    }
  }, [pickedId]);

  const toggleSort = (key: SortKey) => {
    if (sortBy === key) {
      setDescending(prev => !prev);
    } else {
      setSortBy(key);
      setDescending(key === "rankChange" || key === "weight");
    }
  };

  const sortDir = (key: SortKey): "ascending" | "descending" | "none" =>
    sortBy !== key ? "none" : descending ? "descending" : "ascending";

  const stepSelection = (delta: number) => {
    if (!activeRows.length) return;
    const currentIdx = activeRows.findIndex(row => row.instrumentId === pickedStock?.instrumentId);
    const nextIdx = currentIdx < 0 ? 0 : Math.max(0, Math.min(activeRows.length - 1, currentIdx + delta));
    const next = activeRows[nextIdx];
    if (next) setPickedId(next.instrumentId);
  };

  const onTableKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!activeRows.length) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      stepSelection(1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      stepSelection(-1);
    } else if (event.key === "Home") {
      event.preventDefault();
      setPickedId(activeRows[0]!.instrumentId);
    } else if (event.key === "End") {
      event.preventDefault();
      setPickedId(activeRows[activeRows.length - 1]!.instrumentId);
    }
  };

  const orders: Order[] = payload.simulation?.orders ?? [];
  const unfilled = payload.simulation?.unfilled ?? [];
  const actualWeights = useMemo(
    () => Object.entries(payload.simulation?.actualWeights ?? {}).sort((a, b) => b[1] - a[1]),
    [payload.simulation?.actualWeights],
  );
  const events: SnapshotEvent[] = payload.events ?? [];

  const filteredOrders = useMemo(() => {
    const term = query.trim().toLowerCase();
    if (!term) return orders;
    return orders.filter(order => [order.name, order.side, order.status, order.reason].some(v => v?.toLowerCase().includes(term)));
  }, [orders, query]);

  const filteredEvents = useMemo(() => {
    const term = query.trim().toLowerCase();
    if (!term) return events;
    return events.filter(ev => JSON.stringify(ev).toLowerCase().includes(term));
  }, [events, query]);

  const filteredWeights = useMemo(() => {
    const term = query.trim().toLowerCase();
    if (!term) return actualWeights;
    return actualWeights.filter(([name]) => name.toLowerCase().includes(term));
  }, [actualWeights, query]);

  const metaStrip = (
    <div className="rec-meta-strip">
      <span className="rec-meta-item">
        <span className="rec-meta-label">{t("Session")}</span>
        <span className="rec-meta-value tx-num">{sessionDate}</span>
      </span>
      <span className="rec-meta-item">
        <span className="rec-meta-label">{t("Channel")}</span>
        <span className="rec-meta-value">{channelLabel(effectiveChannel)}</span>
      </span>
      <span className="rec-meta-item">
        <span className="rec-meta-label">{t("Outcome")}</span>
        <span className="rec-meta-value">{outcomeLabel(effectiveOutcome)}</span>
      </span>
      {effectiveChannel === "watch" && (
        <>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Data cutoff")}</span>
            <span className="rec-meta-value tx-num">{stamp(payload.dataCutoffAt)}</span>
          </span>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Coverage")}</span>
            <span className="rec-meta-value tx-num">
              {payload.rankedCount ?? grouped.ranking.length}/{payload.universeCount ?? "—"}
              {" · "}
              {t("Top {count}", { count: payload.selectedCount ?? grouped.selected.length })}
              {(payload.excludedCount ?? grouped.excluded.length) > 0
                ? ` · ${t("Excluded {count}", { count: payload.excludedCount ?? grouped.excluded.length })}`
                : ""}
            </span>
          </span>
          {payload.dataThrough && (
            <span className="rec-meta-item">
              <span className="rec-meta-label">{t("Market through")}</span>
              <span className="rec-meta-value tx-num">{payload.dataThrough}</span>
            </span>
          )}
          {first ? (
            <span className="rec-meta-item">
              <span className="rec-meta-label">{t("Comparison")}</span>
              <span className="rec-meta-value">{t("First observation")}</span>
            </span>
          ) : comparable ? (
            <span className="rec-meta-item">
              <span className="rec-meta-label">{t("vs {date}", { date: diff?.previousSessionDate ?? "—" })}</span>
              <span className={diff?.historyGap ? "rec-meta-warn tx-num" : "rec-meta-value tx-num"}>
                {t("+{entered} / -{exited} / ={retained}", {
                  entered: diff?.enteredCount ?? grouped.entered.length,
                  exited: diff?.exitedCount ?? grouped.exited.length,
                  retained: diff?.retainedCount ?? grouped.retained.length,
                })}
                {diff?.historyGap && diff.gapTradingDays?.length
                  ? ` (${t("gap {count}d", { count: diff.gapTradingDays.length })})`
                  : ""}
              </span>
            </span>
          ) : null}
        </>
      )}
      {effectiveChannel === "decision" && (
        <>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Decision time")}</span>
            <span className="rec-meta-value tx-num">{stamp(payload.decisionAt)}</span>
          </span>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Targets")}</span>
            <span className="rec-meta-value tx-num">{grouped.selected.length}</span>
          </span>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Cash weight")}</span>
            <span className="rec-meta-value tx-num">{percent(payload.targetCashWeight)}</span>
          </span>
        </>
      )}
      {effectiveChannel === "simulation" && (
        <>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Decision time")}</span>
            <span className="rec-meta-value tx-num">{stamp(payload.decisionAt)}</span>
          </span>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Orders")}</span>
            <span className="rec-meta-value tx-num">{payload.simulation?.ordersCount ?? orders.length}</span>
          </span>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Unfilled")}</span>
            <span className={unfilled.length > 0 ? "rec-meta-warn tx-num" : "rec-meta-value tx-num"}>{unfilled.length}</span>
          </span>
          <span className="rec-meta-item">
            <span className="rec-meta-label">{t("Events")}</span>
            <span className="rec-meta-value tx-num">{events.length}</span>
          </span>
        </>
      )}
      {(!live || effectiveChannel !== "watch") && (
        <span className="rec-meta-item">
          <span
            className="rec-badge"
            data-tone={effectiveChannel === "watch"
              ? (tentative ? "warn" : payload.realtime === false ? "replay" : live ? "live" : "replay")
              : undefined}
            title={
              effectiveChannel === "watch"
                ? t("This list is a historical replay for {date} and does not represent today's live publication.", { date: sessionDate })
                : effectiveChannel === "decision"
                  ? t("Shows the original strategy's recorded rebalance targets and weights. Independent daily watch lists never fabricate weights.")
                  : t("Shows backtest order and fill records from the verified ledger. No real trading account or live order exists.")
            }
          >
            <TxIcon name={effectiveChannel === "watch" ? "history" : "info"} />
            {effectiveChannel === "watch"
              ? (tentative
                ? t("Tentative list")
                : payload.realtime === false && effectiveMode === "forward"
                  ? t("Historical revision")
                  : effectiveMode === "forward" && effectiveValidity === "current"
                    ? t("Live forward list")
                    : t("Historical replay snapshot ({mode})", { mode: modeLabel(effectiveMode, effectiveValidity) }))
              : effectiveChannel === "decision"
                ? t("Original strategy decision channel (separate from daily watch)")
                : t("Simulated execution ledger (separate from daily watch and strategy decision)")}
          </span>
        </span>
      )}
      {effectiveChannel === "watch" && tentative && (
        <span className="rec-meta-item">
          <span className="rec-badge" data-tone="warn">{t("Tentative")}</span>
        </span>
      )}
      {effectiveChannel === "watch" && payload.revisionKind === "data_revision" && (
        <span className="rec-meta-item">
          <span className="rec-badge" data-tone="replay">{t("Data revision")}</span>
        </span>
      )}
      {effectiveChannel === "watch" && payload.realtime === false && !tentative && (
        <span className="rec-meta-item">
          <span className="rec-badge" data-tone="muted">{t("Historical revision")}</span>
        </span>
      )}
      <span className="rec-meta-note">{t("Research only; no live broker or order routing")}</span>
    </div>
  );

  const revisionKind = payload.revisionKind;

  const watchMain = (
    <div className="rec-main-pane">
      <div className="rec-subbar">
        <TxSegmented<WatchViewFilter>
          size="sm"
          label={t("Watch list filter")}
          value={watchFilter}
          onChange={setWatchFilter}
          options={[
            { value: "selected", label: t("Top list ({count})", { count: grouped.selected.length }) },
            { value: "entered", label: t("Entered ({count})", { count: grouped.entered.length }), disabled: first },
            { value: "retained", label: t("Retained ({count})", { count: grouped.retained.length }), disabled: first },
            { value: "ranking", label: t("Full ranking ({count})", { count: grouped.ranking.length }) },
          ]}
        />
        <TxSearch
          className="rec-query-input"
          value={query}
          onValueChange={setQuery}
          placeholder={t("Filter code, name or industry")}
          aria-label={t("Filter stocks")}
        />
      </div>

      {tentative && (
        <div className="rec-tentative" role="status">
          <div className="rec-tentative-head">
            <span className="rec-badge" data-tone="warn">{t("Tentative")}</span>
            <span className="rec-tentative-text">
              {t("Tentative · {complete}/{total} data complete · missing {missing} · next backfill {time}", {
                complete: payload.completeCount ?? (payload.universeCount ?? 0) - missingStocks.length,
                total: payload.universeCount ?? 0,
                missing: missingStocks.length,
                time: payload.nextBackfillAt ? stamp(payload.nextBackfillAt) : "—",
              })}
            </span>
          </div>
          {missingStocks.length > 0 && (
            <div className="rec-missing-list">
              {missingStocks.slice(0, 12).map(item => (
                <span key={item.instrumentId ?? item.symbol ?? "missing"} className="rec-chip" data-tone="warn">
                  {item.symbol ?? item.instrumentId ?? "—"}{(item.fields ?? []).length > 0 ? ` · ${(item.fields ?? []).map(missingFieldLabel).join("/")}` : ""}
                </span>
              ))}
              {missingStocks.length > 12 && <span className="rec-sub">… +{missingStocks.length - 12}</span>}
            </div>
          )}
        </div>
      )}
      {revisionKind === "data_revision" && (
        <div className="rec-revision-note">
          <span className="rec-badge" data-tone="replay">{t("Data revision")}</span>
          <span className="rec-sub">
            {t("Same-day data changed; the previous version is kept in history and this revision is now latest.")}
          </span>
        </div>
      )}

      <div
        ref={tableBoxRef}
        className="rec-table-scroll"
        tabIndex={0}
        aria-label={t("Daily watch ranking table")}
        onKeyDown={onTableKeyDown}
      >
        {effectiveOutcome === "empty" && watchFilter !== "ranking" ? (
          <TxEmpty
            title={t("Verified empty watch list")}
            text={t("All universe constituents were excluded for explainable reasons on {date}. This is a verified empty result, not a data failure.", { date: sessionDate })}
          />
        ) : watchRows.length === 0 ? (
          <TxEmpty
            title={t("No matching stocks")}
            text={query ? t("No stock matches the current filter.") : t("No stocks in this category for {date}.", { date: sessionDate })}
            action={query ? <TxButton size="sm" onClick={() => setQuery("")}>{t("Clear filter")}</TxButton> : undefined}
          />
        ) : (
          <div className="rec-table-wrap">
            <TxTable density="compact" stickyHead>
              <thead>
                <tr>
                  {!narrow && <TxTh numeric sort={sortDir("rank")} onClick={() => toggleSort("rank")}>{t("Rank")}</TxTh>}
                  <TxTh sort={sortDir("symbol")} onClick={() => toggleSort("symbol")}>{t("Stock")}</TxTh>
                  <TxTh numeric sort={sortDir("score")} onClick={() => toggleSort("score")} title={matchScoreNote()}>{t("Match score")}</TxTh>
                  {!narrow && <TxTh>{t("Actual metric")}</TxTh>}
                  <TxTh>{t("Why selected")}</TxTh>
                  {!narrow && <TxTh numeric sort={sortDir("rankChange")} onClick={() => toggleSort("rankChange")}>{t("vs previous")}</TxTh>}
                </tr>
              </thead>
              <tbody>
                {watchRows.map(row => {
                  const picked = pickedStock?.instrumentId === row.instrumentId;
                  return (
                    <tr
                      key={row.instrumentId}
                      className="rec-row"
                      data-picked={picked ? "true" : undefined}
                      aria-selected={picked}
                      onClick={() => setPickedId(row.instrumentId)}
                    >
                      {!narrow && <TxTd numeric>{row.rank ?? "—"}</TxTd>}
                      <TxTd>
                        <span className="rec-code">{row.symbol ?? row.instrumentId}</span>
                        {!narrow && row.name ? <span className="rec-name rec-stock-name"> {row.name}</span> : null}
                        {narrow && <div className="rec-sub">{row.name ?? "—"}</div>}
                        {narrow && row.rank != null && <div className="rec-sub">#{row.rank}</div>}
                      </TxTd>
                      <TxTd numeric><span className="rec-match-score">{matchScoreLabel(row, payload)}</span></TxTd>
                      {!narrow && <TxTd className="rec-sub">{metricText(row)}</TxTd>}
                      <TxTd className="rec-reason">{selectionReason(recipe, row)}</TxTd>
                      {!narrow && (
                        <TxTd numeric>
                          {first ? <span className="rec-delta" data-kind="first">{t("First")}</span> : renderDeltaCell(row, first)}
                        </TxTd>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </TxTable>
          </div>
        )}

        {/* Separate Exited List Section */}
        <section className="rec-subblock" aria-label={t("Exited stocks")}>
          <div className="rec-subblock-head">
            <h3 className="rec-subblock-title">
              {t("Exited from top list ({count})", { count: grouped.exited.length })}
            </h3>
            {diff?.historyGap && diff.gapTradingDays && diff.gapTradingDays.length > 0 && (
              <span className="rec-badge" data-tone="warn">
                <TxIcon name="alert" />
                {t("Across {count} missing trading days", { count: diff.gapTradingDays.length })}
              </span>
            )}
          </div>
          {first ? (
            <p className="rec-empty-inline">{t("First observation has no previous valid baseline; no exits are reported.")}</p>
          ) : tentative ? (
            <p className="rec-empty-inline">{t("Tentative list: missing stocks are not reported as exits.")}</p>
          ) : !comparable ? (
            <p className="rec-empty-inline">{t("No comparable previous snapshot for exit analysis.")}</p>
          ) : grouped.exited.length === 0 ? (
            <p className="rec-empty-inline">{t("No stocks exited the top list compared with {date}.", { date: diff?.previousSessionDate ?? "—" })}</p>
          ) : (
            <div className="rec-table-wrap">
              <TxTable density="compact">
                <thead>
                  <tr>
                    <TxTh>{t("Code")}</TxTh>
                    <TxTh>{t("Name")}</TxTh>
                    <TxTh numeric>{t("Prev rank")}</TxTh>
                    <TxTh numeric>{t("Current rank")}</TxTh>
                    <TxTh numeric>{t("Delta")}</TxTh>
                    <TxTh>{t("Exit reason")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {grouped.exited.map(row => {
                    const picked = pickedStock?.instrumentId === row.instrumentId;
                    return (
                      <tr
                        key={row.instrumentId}
                        className="rec-row"
                        data-picked={picked ? "true" : undefined}
                        aria-selected={picked}
                        onClick={() => setPickedId(row.instrumentId)}
                      >
                        <TxTd className="rec-code">{row.symbol ?? row.instrumentId}</TxTd>
                        <TxTd className="rec-name">{row.name ?? "—"}</TxTd>
                        <TxTd numeric>{row.previousRank ?? "—"}</TxTd>
                        <TxTd numeric>{row.rank ?? t("Off list")}</TxTd>
                        <TxTd numeric>{row.rank == null ? "—" : formatRankDeltaNumber(row.rankChange)}</TxTd>
                        <TxTd className="rec-sub">{exitReasonLabel(row.exitReason)}</TxTd>
                      </tr>
                    );
                  })}
                </tbody>
              </TxTable>
            </div>
          )}
        </section>

        {/* Collapsible Exclusions & Missing Data Details */}
        <section className="rec-subblock" aria-label={t("Exclusions and missing data")}>
          <TxDisclosure
            label={t("Exclusions and missing data ({count})", { count: grouped.excluded.length })}
            defaultOpen={false}
          >
            {grouped.excluded.length === 0 ? (
              <p className="rec-empty-inline">{t("No excluded or missing constituents on {date}.", { date: sessionDate })}</p>
            ) : (
              <div className="rec-table-wrap">
                <TxTable density="compact">
                  <thead>
                    <tr>
                      <TxTh>{t("Code")}</TxTh>
                      <TxTh>{t("Name")}</TxTh>
                      <TxTh>{t("Coverage class")}</TxTh>
                      <TxTh>{t("Exclusion code")}</TxTh>
                      <TxTh>{t("Reason")}</TxTh>
                    </tr>
                  </thead>
                  <tbody>
                    {grouped.excluded.map(ex => {
                      const severe = ex.coverageClass === "unknown_missing" || ex.coverageClass === "invalid";
                      return (
                        <tr
                          key={ex.instrumentId}
                          className="rec-row"
                          data-picked={pickedStock?.instrumentId === ex.instrumentId ? "true" : undefined}
                          onClick={() => setPickedId(ex.instrumentId)}
                        >
                          <TxTd className="rec-code">{ex.symbol ?? ex.instrumentId}</TxTd>
                          <TxTd className="rec-name">{ex.name ?? "—"}</TxTd>
                          <TxTd>
                            <span className="rec-badge" data-tone={severe ? "warn" : "muted"}>
                              {coverageClassLabel(ex.coverageClass)}
                            </span>
                          </TxTd>
                          <TxTd className="rec-code">{ex.exclusionCode ?? "—"}</TxTd>
                          <TxTd className="tx-cell-wrap rec-sub">{ex.reason ?? "—"}</TxTd>
                        </tr>
                      );
                    })}
                  </tbody>
                </TxTable>
              </div>
            )}
          </TxDisclosure>
        </section>
      </div>
    </div>
  );

  const decisionMain = (
    <div className="rec-main-pane">
      <div className="rec-subbar">
        <TxSegmented<DecisionViewFilter>
          size="sm"
          label={t("Decision view")}
          value={decisionFilter}
          onChange={setDecisionFilter}
          options={[
            { value: "targets", label: t("Target portfolio ({count})", { count: grouped.selected.length }) },
            { value: "ranking", label: t("Full ranking ({count})", { count: grouped.ranking.length }) },
          ]}
        />
        <TxSearch
          className="rec-query-input"
          value={query}
          onValueChange={setQuery}
          placeholder={t("Filter code or name")}
          aria-label={t("Filter decision targets")}
        />
      </div>
      <div className="rec-table-scroll" tabIndex={0} aria-label={t("Strategy decision table")} onKeyDown={onTableKeyDown}>
        {decisionRows.length === 0 ? (
          <TxEmpty
            title={t("No target rows")}
            text={t("This decision snapshot has no matching target rows (outcome: {outcome}).", { outcome: outcomeLabel(effectiveOutcome) })}
          />
        ) : (
          <div className="rec-table-wrap">
            <TxTable density="compact" stickyHead>
              <thead>
                <tr>
                  <TxTh numeric sort={sortDir("rank")} onClick={() => toggleSort("rank")}>{t("Rank")}</TxTh>
                  <TxTh sort={sortDir("symbol")} onClick={() => toggleSort("symbol")}>{t("Code")}</TxTh>
                  <TxTh>{t("Name")}</TxTh>
                  <TxTh numeric sort={sortDir("weight")} onClick={() => toggleSort("weight")}>{t("Weight")}</TxTh>
                  <TxTh numeric sort={sortDir("score")} onClick={() => toggleSort("score")}>{t("Score")}</TxTh>
                  <TxTh>{t("Direction")}</TxTh>
                </tr>
              </thead>
              <tbody>
                {decisionRows.map(row => {
                  const picked = pickedStock?.instrumentId === row.instrumentId;
                  return (
                    <tr
                      key={row.instrumentId}
                      className="rec-row"
                      data-picked={picked ? "true" : undefined}
                      aria-selected={picked}
                      onClick={() => setPickedId(row.instrumentId)}
                    >
                      <TxTd numeric>{row.rank ?? "—"}</TxTd>
                      <TxTd className="rec-code">{row.symbol ?? row.instrumentId}</TxTd>
                      <TxTd className="rec-name">{row.name ?? row.nativeInstrument ?? "—"}</TxTd>
                      <TxTd numeric>{percent(row.weight)}</TxTd>
                      <TxTd numeric>{fixed(row.score, 4)}</TxTd>
                      <TxTd className="rec-sub">{directionLabel(row.direction ?? (row.selected ? "long" : null))}</TxTd>
                    </tr>
                  );
                })}
              </tbody>
            </TxTable>
          </div>
        )}

        {(payload.explicitZeroTargetSymbols?.length ?? 0) > 0 && (
          <section className="rec-subblock">
            <TxDisclosure label={t("Explicit zero-weight symbols ({count})", { count: payload.explicitZeroTargetSymbols!.length })}>
              <div className="rec-chips">
                {payload.explicitZeroTargetSymbols!.map(sym => (
                  <span key={sym} className="rec-chip">{sym}</span>
                ))}
              </div>
            </TxDisclosure>
          </section>
        )}

        {events.length > 0 && (
          <section className="rec-subblock">
            <TxDisclosure label={t("Decision events ({count})", { count: events.length })}>
              <div className="rec-table-wrap">
                <TxTable density="compact">
                  <thead>
                    <tr>
                      <TxTh>{t("Time")}</TxTh>
                      <TxTh>{t("Kind")}</TxTh>
                      <TxTh>{t("Details")}</TxTh>
                    </tr>
                  </thead>
                  <tbody>
                    {events.map((ev, idx) => (
                      <tr key={ev.eventKey ?? idx}>
                        <TxTd className="tx-num">{stamp(ev.tsMs)}</TxTd>
                        <TxTd>{ev.kind}</TxTd>
                        <TxTd className="tx-cell-wrap rec-sub">{ev.payload ? JSON.stringify(ev.payload) : "—"}</TxTd>
                      </tr>
                    ))}
                  </tbody>
                </TxTable>
              </div>
            </TxDisclosure>
          </section>
        )}
      </div>
    </div>
  );

  const simulationMain = (
    <div className="rec-main-pane">
      <div className="rec-subbar">
        <TxSegmented<SimViewTab>
          size="sm"
          label={t("Simulation section")}
          value={simTab}
          onChange={next => { setSimTab(next); setPickedSimIdx(0); }}
          options={[
            { value: "orders", label: t("Orders ({count})", { count: orders.length }) },
            { value: "unfilled", label: t("Unfilled ({count})", { count: unfilled.length }) },
            { value: "weights", label: t("Actual weights ({count})", { count: actualWeights.length }) },
            { value: "events", label: t("Events ({count})", { count: events.length }) },
          ]}
        />
        <TxSearch
          className="rec-query-input"
          value={query}
          onValueChange={setQuery}
          placeholder={t("Filter orders or events")}
          aria-label={t("Filter simulation records")}
        />
      </div>
      <div className="rec-table-scroll">
        {simTab === "orders" && (
          filteredOrders.length === 0 ? (
            <TxEmpty title={t("No simulated orders")} text={t("No order records match the current filter.")} />
          ) : (
            <div className="rec-table-wrap">
              <TxTable density="compact" stickyHead>
                <thead>
                  <tr>
                    <TxTh>{t("Instrument")}</TxTh>
                    <TxTh>{t("Side")}</TxTh>
                    <TxTh numeric>{t("Qty")}</TxTh>
                    <TxTh numeric>{t("Filled")}</TxTh>
                    <TxTh numeric>{t("Price")}</TxTh>
                    <TxTh>{t("Status")}</TxTh>
                    <TxTh>{t("Reason")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {filteredOrders.map((order, idx) => (
                    <tr
                      key={`${order.name}-${idx}`}
                      className="rec-row"
                      data-picked={pickedSimIdx === idx ? "true" : undefined}
                      onClick={() => setPickedSimIdx(idx)}
                    >
                      <TxTd className="rec-code">{order.name}</TxTd>
                      <TxTd>{order.side}</TxTd>
                      <TxTd numeric>{order.qty ?? "—"}</TxTd>
                      <TxTd numeric>{order.filled ?? "—"}</TxTd>
                      <TxTd numeric>{fixed(order.price, 3)}</TxTd>
                      <TxTd>
                        <span className="rec-badge" data-tone={order.status === "filled" ? undefined : "warn"}>
                          {order.status}
                        </span>
                      </TxTd>
                      <TxTd className="tx-cell-wrap rec-sub">{order.reason ?? "—"}</TxTd>
                    </tr>
                  ))}
                </tbody>
              </TxTable>
            </div>
          )
        )}

        {simTab === "unfilled" && (
          unfilled.length === 0 ? (
            <TxEmpty title={t("No unfilled orders")} text={t("Every simulated order in this section filled.")} />
          ) : (
            <div className="rec-table-wrap">
              <TxTable density="compact">
                <thead>
                  <tr>
                    <TxTh>{t("Instrument")}</TxTh>
                    <TxTh>{t("Reason")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {unfilled.map((item, idx) => (
                    <tr key={`${item.name ?? item.symbol ?? idx}-${idx}`}>
                      <TxTd className="rec-code">{item.name ?? item.symbol ?? "—"}</TxTd>
                      <TxTd className="tx-cell-wrap rec-sub">{item.reason ?? "—"}</TxTd>
                    </tr>
                  ))}
                </tbody>
              </TxTable>
            </div>
          )
        )}

        {simTab === "weights" && (
          filteredWeights.length === 0 ? (
            <TxEmpty title={t("No actual weights recorded")} text={t("No post-execution weight entries were recorded for this snapshot.")} />
          ) : (
            <div className="rec-table-wrap">
              <TxTable density="compact" stickyHead>
                <thead>
                  <tr>
                    <TxTh>{t("Instrument")}</TxTh>
                    <TxTh numeric>{t("Actual weight")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {filteredWeights.map(([name, weight]) => (
                    <tr key={name}>
                      <TxTd className="rec-code">{name}</TxTd>
                      <TxTd numeric>{percent(weight)}</TxTd>
                    </tr>
                  ))}
                </tbody>
              </TxTable>
            </div>
          )
        )}

        {simTab === "events" && (
          filteredEvents.length === 0 ? (
            <TxEmpty title={t("No execution events")} text={t("No execution events were recorded for this snapshot.")} />
          ) : (
            <div className="rec-table-wrap">
              <TxTable density="compact" stickyHead>
                <thead>
                  <tr>
                    <TxTh>{t("Time")}</TxTh>
                    <TxTh>{t("Kind")}</TxTh>
                    <TxTh>{t("Event key")}</TxTh>
                    <TxTh>{t("Payload")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {filteredEvents.map((ev, idx) => (
                    <tr
                      key={ev.eventKey ?? idx}
                      className="rec-row"
                      data-picked={pickedSimIdx === idx ? "true" : undefined}
                      onClick={() => setPickedSimIdx(idx)}
                    >
                      <TxTd className="tx-num">{stamp(ev.tsMs)}</TxTd>
                      <TxTd>{ev.kind}</TxTd>
                      <TxTd className="rec-code">{ev.eventKey ?? "—"}</TxTd>
                      <TxTd className="tx-cell-wrap rec-sub">{ev.payload ? JSON.stringify(ev.payload) : "—"}</TxTd>
                    </tr>
                  ))}
                </tbody>
              </TxTable>
            </div>
          )
        )}
      </div>
    </div>
  );

  let inspector: ReactNode;
  if (effectiveChannel === "simulation") {
    const selectedOrder = simTab === "orders" ? filteredOrders[pickedSimIdx] : undefined;
    const selectedEvent = simTab === "events" ? filteredEvents[pickedSimIdx] : undefined;
    inspector = (
      <TxInspector
        header={
          <span className="rec-inspector-title">
            <span className="rec-inspector-name">
              {selectedOrder?.name ?? selectedEvent?.eventKey ?? t("Execution evidence")}
            </span>
          </span>
        }
      >
        {selectedOrder && (
          <TxSection title={t("Selected simulated order")}>
            <dl className="rec-kv">
              <dt>{t("Instrument")}</dt><dd className="tx-num">{selectedOrder.name}</dd>
              <dt>{t("Side")}</dt><dd>{selectedOrder.side}</dd>
              <dt>{t("Qty")}</dt><dd className="tx-num">{selectedOrder.qty ?? "—"}</dd>
              <dt>{t("Filled")}</dt><dd className="tx-num">{selectedOrder.filled ?? "—"}</dd>
              <dt>{t("Price")}</dt><dd className="tx-num">{fixed(selectedOrder.price, 4)}</dd>
              <dt>{t("Status")}</dt><dd>{selectedOrder.status}</dd>
              {selectedOrder.reason && <><dt>{t("Reason")}</dt><dd data-align="left">{selectedOrder.reason}</dd></>}
            </dl>
          </TxSection>
        )}
        {selectedEvent && (
          <TxSection title={t("Selected event")}>
            <dl className="rec-kv">
              <dt>{t("Kind")}</dt><dd>{selectedEvent.kind}</dd>
              <dt>{t("Time")}</dt><dd className="tx-num">{stamp(selectedEvent.tsMs)}</dd>
              <dt>{t("Event key")}</dt><dd className="tx-num">{selectedEvent.eventKey ?? "—"}</dd>
            </dl>
            {selectedEvent.payload && (
              <pre className="rec-json">{JSON.stringify(selectedEvent.payload, null, 2)}</pre>
            )}
          </TxSection>
        )}
        <TxSection title={t("Execution provenance")}>
          <dl className="rec-kv">
            <dt>{t("Session")}</dt><dd className="tx-num">{sessionDate}</dd>
            <dt>{t("Decision time")}</dt><dd className="tx-num">{stamp(payload.decisionAt)}</dd>
            <dt>{t("Orders")}</dt><dd className="tx-num">{payload.simulation?.ordersCount ?? orders.length}</dd>
            <dt>{t("Unfilled")}</dt><dd className="tx-num">{unfilled.length}</dd>
            <dt>{t("Source run")}</dt><dd className="tx-num">{payload.sourceRunId ?? summary?.sourceRunId ?? "—"}</dd>
            {payload.simulation?.executionTimes?.evidence && (
              <><dt>{t("Timing note")}</dt><dd className="tx-num">{payload.simulation.executionTimes.evidence}</dd></>
            )}
          </dl>
          {payload.simulation?.orderStatusCounts && (
            <div className="rec-chips">
              {Object.entries(payload.simulation.orderStatusCounts).map(([status, count]) => (
                <span key={status} className="rec-chip">{status}: {count}</span>
              ))}
            </div>
          )}
        </TxSection>
      </TxInspector>
    );
  } else {
    inspector = (
      <TxInspector
        header={
          <>
            <span className="rec-inspector-title">
              <span className="rec-code">{pickedStock?.symbol ?? pickedStock?.instrumentId ?? t("Snapshot evidence")}</span>
              {pickedStock?.name && <span className="rec-inspector-name">{pickedStock.name}</span>}
            </span>
            <span className="tx-spacer" />
            {activeRows.length > 1 && (
              <>
                <TxIconButton size="sm" icon="arrow-up" label={t("Previous stock")} onClick={() => stepSelection(-1)} />
                <TxIconButton size="sm" icon="arrow-down" label={t("Next stock")} onClick={() => stepSelection(1)} />
              </>
            )}
          </>
        }
        footer={
          pickedStock && onLookupInstrument ? (
            <TxButton size="sm" variant="quiet" onClick={() => onLookupInstrument(pickedStock.instrumentId)}>
              <TxIcon name="history" />
              {t("Lookup stock history")}
            </TxButton>
          ) : undefined
        }
      >
        {pickedStock ? (
          <TxSection
            title={effectiveChannel === "watch" ? t("Ranking and delta evidence") : t("Decision target evidence")}
            actions={
              pickedStock.watchStatus ? (
                <span className="rec-badge" data-tone={badgeToneForWatchStatus(pickedStock.watchStatus)}>
                  {watchStatusLabel(pickedStock.watchStatus)}
                </span>
              ) : undefined
            }
          >
            <dl className="rec-kv">
              <dt>{t("Current rank")}</dt>
              <dd className="tx-num">
                {pickedStock.rank != null
                  ? `${pickedStock.rank} / ${payload.rankedCount ?? grouped.ranking.length}`
                  : t("Off list")}
              </dd>
              {effectiveChannel === "watch" && (
                <>
                  <dt>{t("Prev rank")}</dt>
                  <dd className="tx-num">
                    {first
                      ? t("First observation")
                      : pickedStock.previousRank != null
                        ? `${pickedStock.previousRank}${diff?.previousSessionDate ? ` (${diff.previousSessionDate})` : ""}`
                        : t("Not in previous list")}
                  </dd>
                  <dt>{t("Rank change")}</dt>
                  <dd>{renderDeltaCell(pickedStock, first)}</dd>
                </>
              )}
              {effectiveChannel === "watch" && (
                <>
                  <dt>{t("Match score")}</dt>
                  <dd className="tx-num">{matchScoreLabel(pickedStock, payload)} / 100</dd>
                  <dt>{t("Raw factor score")}</dt>
                  <dd className="tx-num">{fixed(pickedStock.score, 6)}</dd>
                </>
              )}
              {effectiveChannel !== "watch" && (
                <>
                  <dt>{t("Factor score")}</dt>
                  <dd className="tx-num">{fixed(pickedStock.score, 6)}</dd>
                </>
              )}
              {effectiveChannel === "watch" && recipe && (
                <>
                  <dt>{t("Raw metrics")}</dt>
                  <dd data-align="left">
                    {actualMetrics(recipe, pickedStock).map(item =>
                      `${item.label} ${item.value}${item.raw != null ? ` (${fixed(item.raw, 6)})` : ""}`).join(" · ") || "—"}
                  </dd>
                  <dt>{t("Formula")}</dt>
                  <dd data-align="left" className="tx-num">{recipe.factor.formula}</dd>
                </>
              )}
              {pickedStock.previousScore != null && (
                <>
                  <dt>{t("Prev score")}</dt>
                  <dd className="tx-num">{fixed(pickedStock.previousScore, 6)}</dd>
                </>
              )}
              {effectiveChannel === "decision" && (
                <>
                  <dt>{t("Target weight")}</dt>
                  <dd className="tx-num">{percent(pickedStock.weight)}</dd>
                </>
              )}
              {pickedStock.rawVolatility != null && (
                <>
                  <dt>{t("Raw volatility")}</dt>
                  <dd className="tx-num">
                    {percent(pickedStock.rawVolatility)} ({fixed(pickedStock.rawVolatility, 6)})
                  </dd>
                </>
              )}
              {pickedStock.rawValue != null && (
                <>
                  <dt>{t("Raw factor value")}</dt>
                  <dd className="tx-num">{fixed(pickedStock.rawValue, 6)}</dd>
                </>
              )}
              <dt>{t("Industry")}</dt>
              <dd>{pickedStock.industry ?? "—"}</dd>
              {pickedStock.rawClose != null && (
                <>
                  <dt>{t("Close")}</dt>
                  <dd className="tx-num">{fixed(pickedStock.rawClose, 2)}</dd>
                </>
              )}
              {pickedStock.adjustedClose != null && (
                <>
                  <dt>{t("Adjusted close")}</dt>
                  <dd className="tx-num">{fixed(pickedStock.adjustedClose, 2)}</dd>
                </>
              )}
              {pickedStock.marketCap != null && (
                <>
                  <dt>{t("Market cap")}</dt>
                  <dd className="tx-num">{formatMarketCap(pickedStock.marketCap)}</dd>
                </>
              )}
              {pickedStock.exitReason && (
                <>
                  <dt>{t("Exit reason")}</dt>
                  <dd>{exitReasonLabel(pickedStock.exitReason)}</dd>
                </>
              )}
              {pickedStock.coverageClass && (
                <>
                  <dt>{t("Coverage class")}</dt>
                  <dd>{coverageClassLabel(pickedStock.coverageClass)}</dd>
                </>
              )}
              {pickedStock.exclusionCode && (
                <>
                  <dt>{t("Exclusion code")}</dt>
                  <dd className="tx-num">{pickedStock.exclusionCode}</dd>
                </>
              )}
              {pickedStock.reason && (
                <>
                  <dt>{t("Detail")}</dt>
                  <dd data-align="left">{pickedStock.reason}</dd>
                </>
              )}
            </dl>
            {effectiveChannel === "watch" && (
              <div className="rec-meaning">
                <div>{strategyRationaleText(recipe)}</div>
                <div>{scoreMeaning(recipe)}</div>
                <div>{matchScoreNote()}</div>
              </div>
            )}
          </TxSection>
        ) : (
          <TxSection title={t("Selection")}>
            <p>{t("Select a stock row to inspect its ranking basis, prior rank and data quality.")}</p>
          </TxSection>
        )}

        {tentative && missingStocks.length > 0 && (
          <TxSection title={t("Missing stocks and fields")}>
            <div className="rec-missing-list">
              {missingStocks.map(item => (
                <span key={item.instrumentId ?? item.symbol ?? "missing"} className="rec-chip" data-tone="warn">
                  {item.symbol ?? item.instrumentId ?? "—"} · {(item.fields ?? []).map(missingFieldLabel).join("/") || "—"}
                </span>
              ))}
            </div>
          </TxSection>
        )}

        <TxSection title={t("Data quality and coverage")}>
          <dl className="rec-kv">
            <dt>{t("Data quality")}</dt>
            <dd>
              <span className="rec-badge" data-tone={payload.dataQuality?.status && payload.dataQuality.status !== "passed" ? "warn" : undefined}>
                {payload.dataQuality?.status ?? "—"}
              </span>
            </dd>
            <dt>{t("Evidence")}</dt>
            <dd>{payload.evidenceStatus ?? "—"}</dd>
            <dt>{t("Universe")}</dt>
            <dd className="tx-num">
              {payload.dataQuality?.validInputCount ?? payload.rankedCount ?? grouped.ranking.length}
              {" / "}
              {payload.universeCount ?? payload.dataQuality?.universeCount ?? "—"}
            </dd>
            {payload.dataQuality?.barCoveredCount != null && (
              <>
                <dt>{t("Bar covered")}</dt>
                <dd className="tx-num">{payload.dataQuality.barCoveredCount}</dd>
              </>
            )}
            <dt>{t("Data cutoff")}</dt>
            <dd className="tx-num">{stamp(payload.dataCutoffAt ?? payload.decisionAt)}</dd>
            {payload.dataThrough && (
              <>
                <dt>{t("Market through")}</dt>
                <dd className="tx-num">{payload.dataThrough}</dd>
              </>
            )}
            <dt>{t("Observed at")}</dt>
            <dd className="tx-num">{stamp(payload.observedAt ?? snapshot.publishedAtMs)}</dd>
            <dt>{t("Revision")}</dt>
            <dd className="tx-num">r{snapshot.revisionNo}</dd>
          </dl>
          {diff?.historyGap && diff.gapTradingDays && diff.gapTradingDays.length > 0 && (
            <div className="rec-meaning">
              {t("Comparison spans missing trading days: {days}.", { days: diff.gapTradingDays.join(", ") })}
            </div>
          )}
        </TxSection>

        {recipe && effectiveChannel === "watch" && (
          <TxSection title={t("Recipe provenance")} collapsible defaultOpen={false}>
            <dl className="rec-kv">
              <dt>{t("Recipe")}</dt>
              <dd className="tx-num">{recipe.recipeId} v{recipe.recipeVersion}</dd>
              <dt>{t("Digest")}</dt>
              <dd className="tx-num">{recipe.recipeDigest.slice(0, 12)}</dd>
              <dt>{t("Universe")}</dt>
              <dd className="tx-num">{recipe.universe.indexSymbol ?? recipe.market}</dd>
              <dt>{t("Adjustment")}</dt>
              <dd className="tx-num">{recipe.factor.adjustment}</dd>
              <dt>{t("Top N")}</dt>
              <dd className="tx-num">{recipe.ranking.topN}</dd>
            </dl>
            {recipe.derivedChanges.length > 0 && (
              <ul className="rec-note-list">
                {recipe.derivedChanges.map((item, idx) => (
                  <li key={item.item ?? idx}>{item.detail ?? Object.values(item).join(": ")}</li>
                ))}
              </ul>
            )}
          </TxSection>
        )}

        <TxSection title={t("Technical metadata")} collapsible defaultOpen={false}>
          <TxDetails label={t("Snapshot identifiers")}>
            {`snapshotId=${snapshot.snapshotId}\nrevisionNo=${snapshot.revisionNo}${snapshot.manifestId ? `\nmanifestId=${snapshot.manifestId}` : ""}${snapshot.contentDigest ? `\ncontentDigest=${snapshot.contentDigest}` : ""}` /* i18n-ignore */}
          </TxDetails>
        </TxSection>
      </TxInspector>
    );
  }

  const mainPane = effectiveChannel === "watch" ? watchMain : effectiveChannel === "decision" ? decisionMain : simulationMain;

  return (
    <div className="rec-split-host">
      {metaStrip}
      {narrow ? (
        <div className="rec-stacked">
          <div>{mainPane}</div>
          <div className="rec-stacked-evidence">{inspector}</div>
        </div>
      ) : (
        <TxSplit
          sidePosition="end"
          sideLabel={t("Stock evidence")}
          width={splitWidth}
          onWidth={onSplitWidth}
          min={280}
          max={540}
          mainMin={420}
          side={inspector}
        >
          {mainPane}
        </TxSplit>
      )}
    </div>
  );
}
