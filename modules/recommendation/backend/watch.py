"""M3-A independent daily watch service: readiness gating, computation, idempotent storage, and user-readable output.

Strictly separated from ``decision`` (original monthly strategy) and ``simulation`` (native orders/fills):
* Runs solely on ``channel="watch"`` slots — never touches existing ``decision`` or ``simulation`` snapshots.
* Defaults to isolated historical ``mode="replay"`` (``validity="historical"``, ``notify=False``).
* Blocks publication on any unexplained data gap (e.g. 499/500 missing bar without trusted suspension evidence),
  recording a ``blocked`` attempt without writing a snapshot and without reporting false exits.
* Distinguishes ``first_observation``, normal ``empty`` watch list, ``selected`` watch list, and ``blocked`` failure.
"""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import suppress
from datetime import UTC, date, datetime
from typing import Any

from .domain import (
    SUSPENSION_EVIDENCE_SOURCES,
    Channel,
    DomainError,
    JobState,
    Mode,
    Outcome,
    Validity,
    request_key,
    slot_identity,
    utc_ms_to_iso,
)
from .history import stored_revision_config
from .providers.market_watch import WatchMarketSource
from .recipes import RECIPES, DailyWatchRecipe, get_recipe
from .store import Lease, Store
from .watch_engine import (
    ReadinessVerdict,
    WatchComputation,
    WatchInputBundle,
    build_watch_payload,
    compare_same_day_revisions,
    compare_watch_snapshots,
    compute_daily_watch,
    evaluate_watch_readiness,
    sealed_watch_input_fingerprint,
)

DEFAULT_WATCH_ACTOR = "daily-watch"
_LEASE_TTL_MS = 600_000


def _now_iso() -> str:
    return utc_ms_to_iso(int(datetime.now(UTC).timestamp() * 1000))


def _gap_days_from_calendar(bundle: WatchInputBundle, prev_day: str, current_day: str) -> list[str]:
    return sorted(
        str(s["date"])
        for s in bundle.calendar_sessions
        if prev_day < str(s.get("date") or "") < current_day
    )


def _end_failed_attempt(store: Store, workspace_id: str, attempt_id: str | None, exc: Exception) -> None:
    # The snapshot transaction marks the attempt succeeded atomically. Never overwrite an acknowledged commit,
    # or infer a rollback from a lost connection. Recovery can reconcile the latter once the store is readable.
    if not attempt_id:
        return
    with suppress(DomainError, sqlite3.Error):
        attempt = store.get_attempt(workspace_id, attempt_id)
        if attempt["job_state"] in {"queued", "checking", "running", "validating"}:
            store.update_attempt(workspace_id, attempt_id, job_state=JobState.FAILED,
                                 error={"code": getattr(exc, "code", type(exc).__name__), "stage": attempt["stage"]})


def _record_blocked_attempt(
    store: Store, *, workspace_id: str, binding_id: str, revision: int, market: str, session_date: date,
    mode: Mode, recipe: DailyWatchRecipe, verdict: ReadinessVerdict, actor: str, lease_ttl_ms: int,
    explicit_validation: bool, members_revision: Any = None, held_lease: Lease | None = None,
) -> dict[str, Any]:
    """Record one blocked readiness attempt on the watch day slot; write NO snapshot and NO false exits."""
    slot_id = store.ensure_slot(workspace_id, binding_id, revision, market, session_date, Channel.WATCH, mode)
    lease = held_lease or store.acquire_lease(workspace_id, slot_id, actor, lease_ttl_ms,
                                              explicit_validation=explicit_validation)
    attempt_id = None
    try:
        key = request_key(
            {"workspaceId": workspace_id, "bindingId": binding_id, "revision": revision, "market": market,
             "sessionDate": session_date.isoformat(), "channel": Channel.WATCH.value, "mode": mode.value},
            recipe.identity(),
            {"blocked": True, "blockingCodes": list(verdict.blocking_codes),
             "dataCutoffAt": verdict.data_cutoff_at, "dataQuality": verdict.data_quality},
        )
        attempt = store.record_attempt(workspace_id, slot_id, key, correlation_key=key)
        attempt_id = attempt["attemptId"]
        store.update_attempt(workspace_id, attempt_id, job_state=JobState.CHECKING, stage="readiness")
        error_payload = {
            "blockingCodes": list(verdict.blocking_codes),
            "blockingReasons": list(verdict.blocking_reasons),
            "dataQuality": verdict.data_quality,
            "membersRevision": members_revision,
            "missingSample": [
                {"instrumentId": r.instrument_id, "symbol": r.symbol, "name": r.name,
                 "coverageClass": r.coverage_class.value, "exclusionCode": r.exclusion_code,
                 "reason": r.reason, "evidence": r.evidence}
                for r in verdict.records
                if r.coverage_class.value in {"unknown_missing", "invalid"}
            ][:50],
        }
        store.update_attempt(workspace_id, attempt_id, job_state=JobState.BLOCKED, stage="readiness",
                             error=error_payload)
    except Exception as exc:
        _end_failed_attempt(store, workspace_id, attempt_id, exc)
        raise
    finally:
        if held_lease is None:
            store.release_lease(workspace_id, slot_id, lease.token)

    previous = store.latest_watch_snapshot_before(
        workspace_id, binding_id=binding_id, revision=revision, market=market,
        channel=Channel.WATCH, mode=mode, before_date=session_date,
        recipe_id=recipe.recipe_id, recipe_digest=recipe.digest(),
    )
    last_valid = (
        {"snapshotId": previous["snapshotId"], "sessionDate": previous["sessionDate"],
         "outcome": previous["payload"].get("outcome"),
         "selectedCount": previous["payload"].get("selectedCount"),
         "readOnly": True, "note": "上日有效榜仅作只读参考，不冒充当日结果，不报退出"}
        if previous is not None else None
    )
    return {
        "status": "blocked",
        "published": False,
        "reused": False,
        "jobState": JobState.BLOCKED.value,
        "evidenceStatus": verdict.evidence_status,
        "workspaceId": workspace_id,
        "bindingId": binding_id,
        "bindingRevision": revision,
        "market": market,
        "channel": Channel.WATCH.value,
        "mode": mode.value,
        "validity": Validity.CURRENT.value if mode is Mode.FORWARD else Validity.HISTORICAL.value,
        "sessionDate": session_date.isoformat(),
        "dataCutoffAt": verdict.data_cutoff_at,
        "dataThrough": verdict.data_through,
        "strategyName": recipe.strategy_name,
        "recipeId": recipe.recipe_id,
        "recipeVersion": recipe.recipe_version,
        "recipeDigest": recipe.digest(),
        "slotId": slot_id,
        "attemptId": attempt_id,
        "snapshotId": None,
        "manifestId": None,
        "universeCount": verdict.universe_count,
        "rankedCount": 0,
        "selectedCount": 0,
        "excludedCount": verdict.excluded_explainable_count + verdict.unknown_missing_count + verdict.invalid_count,
        "blockingCodes": list(verdict.blocking_codes),
        "blockingReasons": list(verdict.blocking_reasons),
        "dataQuality": verdict.data_quality,
        "tentative": bool(verdict.tentative),
        "missingStocks": list(verdict.missing_stocks),
        "missingLimit": verdict.missing_limit,
        "exclusions": [
            {"instrumentId": r.instrument_id, "symbol": r.symbol, "name": r.name,
             "coverageClass": r.coverage_class.value, "exclusionCode": r.exclusion_code,
             "reason": r.reason, "evidence": r.evidence}
            for r in verdict.records
            if r.coverage_class.value != "valid"
        ],
        "lastValidSnapshot": last_valid,
        "falseExitsReported": False,
        "payload": None,
    }


def _persist_watch_bundle(
    store: Store, *, workspace_id: str, binding_id: str, revision: int, session_date: date,
    recipe: DailyWatchRecipe, bundle: WatchInputBundle, mode: Mode, actor: str, lease_ttl_ms: int,
    explicit_validation: bool, trusted_suspension_sources: frozenset[str],
    strict_fact_coverage: bool, gap_days_override: list[str] | None = None,
    observed_at: str | None = None, held_lease: Lease | None = None, prepared: WatchComputation | None = None,
    forward_evidence: dict[str, Any] | None = None, valid_until_ms: int | None = None,
    allow_tentative: bool = False, next_backfill_at: str | None = None, realtime: bool = True,
    readiness: ReadinessVerdict | None = None,
) -> dict[str, Any]:
    if mode is Mode.FORWARD and (held_lease is None or prepared is None or not forward_evidence):
        raise DomainError(code="forward_evidence_required", message="use run_forward_watch for live observations")
    config = stored_revision_config(store, workspace_id, binding_id, revision)
    if Channel.WATCH not in config.channels:
        raise DomainError(code="channel_not_enabled", message="this binding revision does not enable the watch channel",
                          details={"bindingId": binding_id, "revision": revision})
    if config.market != recipe.market:
        raise DomainError(code="market_mismatch", message="recipe market does not match binding market",
                          details={"bindingMarket": config.market, "recipeMarket": recipe.market})
    if bundle.session_date != session_date:
        raise DomainError(code="session_date_mismatch", message="bundle sessionDate does not match requested date",
                          details={"bundle": bundle.session_date.isoformat(), "requested": session_date.isoformat()})

    verdict = prepared.readiness if prepared else (
        readiness if readiness is not None else evaluate_watch_readiness(
            bundle, recipe,
            trusted_suspension_sources=trusted_suspension_sources,
            strict_fact_coverage=strict_fact_coverage,
            allow_tentative=allow_tentative,
        )
    )
    if not verdict.ready:
        return _record_blocked_attempt(
            store, workspace_id=workspace_id, binding_id=binding_id, revision=revision, market=config.market,
            session_date=session_date, mode=mode, recipe=recipe, verdict=verdict, actor=actor,
            lease_ttl_ms=lease_ttl_ms, explicit_validation=explicit_validation,
            members_revision=(bundle.members_meta or {}).get("revision"), held_lease=held_lease,
        )

    computation = prepared or compute_daily_watch(
        bundle, recipe, readiness=verdict,
        trusted_suspension_sources=trusted_suspension_sources,
        strict_fact_coverage=strict_fact_coverage,
        allow_tentative=allow_tentative,
    )
    previous_record = store.latest_watch_snapshot_before(
        workspace_id, binding_id=binding_id, revision=revision, market=config.market,
        channel=Channel.WATCH, mode=mode, before_date=session_date,
        recipe_id=recipe.recipe_id, recipe_digest=recipe.digest(),
    )
    prev_payload = previous_record["payload"] if previous_record is not None else None
    gap_days = (
        list(gap_days_override) if gap_days_override is not None
        else (_gap_days_from_calendar(bundle, prev_payload["sessionDate"], session_date.isoformat())
              if prev_payload is not None else [])
    )
    now_iso = observed_at or _now_iso()
    prelim_stub = {
        "workspaceId": workspace_id,
        "bindingId": binding_id,
        "bindingRevision": revision,
        "market": config.market,
        "channel": Channel.WATCH.value,
        "mode": mode.value,
        "validity": Validity.CURRENT.value if mode is Mode.FORWARD else Validity.HISTORICAL.value,
        "outcome": computation.outcome.value,
        "recipeId": recipe.recipe_id,
        "recipeDigest": recipe.digest(),
        "targets": list(computation.top_list),
        "ranking": list(computation.ranking),
        "exclusions": list(computation.exclusions),
        "tentative": bool(verdict.tentative),
        "missingStocks": list(verdict.missing_stocks) if verdict.tentative else [],
    }
    comparison = compare_watch_snapshots(prev_payload, prelim_stub, gap_trading_days=gap_days)

    full_fp = sealed_watch_input_fingerprint(bundle, recipe, verdict)
    semantic_fp = {k: v for k, v in full_fp.items() if k != "revisionsAudit"}
    # Download receipts are clues, never part of the input version: the point-in-time digests above are the input.
    key = request_key(
        slot_identity(workspace_id, config, revision, session_date, Channel.WATCH, mode),
        recipe.identity(),
        semantic_fp,
        {"previousSnapshotId": previous_record["snapshotId"] if previous_record is not None else None,
         "gapTradingDays": gap_days},
    )
    previous_same_day = None
    if hasattr(store, "latest_watch_snapshot_on_day_any_mode"):
        previous_same_day = store.latest_watch_snapshot_on_day_any_mode(
            workspace_id, binding_id=binding_id, revision=revision, market=config.market,
            session_date=session_date, recipe_id=recipe.recipe_id, recipe_digest=recipe.digest(),
        )
    revision_delta = None
    if previous_same_day is not None:
        if previous_same_day.get("requestKey") == key:
            revision_delta = previous_same_day.get("payload", {}).get("revisionDelta")
        else:
            current_stub = {"targets": list(computation.top_list), "ranking": list(computation.ranking)}
            revision_delta = compare_same_day_revisions(previous_same_day.get("payload"), current_stub)
    manifest_content = {
        "kind": "daily-watch-input-manifest",
        "mode": mode.value,
        "recipe": recipe.identity(),
        "derivedFrom": recipe.derived_from,
        "inputs": semantic_fp,
        "dataQuality": verdict.data_quality,
        "comparisonBase": {
            "previousSnapshotId": previous_record["snapshotId"] if previous_record is not None else None,
            "previousSessionDate": previous_record["sessionDate"] if previous_record is not None else None,
            "gapTradingDays": gap_days,
        },
        "exclusionsCount": computation.excluded_count,
        "tentative": bool(verdict.tentative),
        **({"quant": recipe.quant_public()} if getattr(recipe, "source_kind", "builtin") == "quant_signal" else {}),
    }

    if forward_evidence:
        manifest_content["forwardEvidence"] = forward_evidence
    slot_id = store.ensure_slot(workspace_id, binding_id, revision, config.market, session_date, Channel.WATCH, mode)
    lease = held_lease or store.acquire_lease(workspace_id, slot_id, actor, lease_ttl_ms,
                                              explicit_validation=explicit_validation)
    attempt_id = None
    try:
        attempt = store.record_attempt(workspace_id, slot_id, key, correlation_key=key)
        attempt_id = attempt["attemptId"]
        store.update_attempt(workspace_id, attempt_id, job_state=JobState.CHECKING, stage="readiness")
        store.update_attempt(workspace_id, attempt_id, job_state=JobState.RUNNING, stage="compute")
        manifest_id, manifest_digest = store.save_manifest(workspace_id, slot_id, key, manifest_content)
        payload = build_watch_payload(
            workspace_id=workspace_id, binding_id=binding_id, binding_revision=revision,
            recipe=recipe, computation=computation, comparison=comparison,
            mode=mode, observed_at=now_iso, input_manifest_id=manifest_id,
            next_backfill_at=next_backfill_at if verdict.tentative else None,
            revision_delta=revision_delta if revision_delta and revision_delta.get("changed") else None,
            realtime=realtime,
        )
        store.update_attempt(workspace_id, attempt_id, job_state=JobState.VALIDATING, stage="publish")
        # Check if already published before calling publish_snapshot to accurately report ``reused``.
        existing = store.query_history(
            workspace_id, binding_id=binding_id, date_from=session_date, date_to=session_date,
            channel=Channel.WATCH.value, mode=mode.value, limit=50,
        )
        was_present = any(row["requestKey"] == key for row in existing)
        snapshot_id = store.publish_snapshot(
            workspace_id, slot_id, lease.token, attempt_id, key, payload,
            manifest_id=manifest_id, notify=False, actor=actor, explicit_validation=explicit_validation,
            extra_audit=("watch_revisions_audit", {"revisionsAudit": full_fp["revisionsAudit"]}),
            valid_until_ms=valid_until_ms,
        )
    except Exception as exc:
        _end_failed_attempt(store, workspace_id, attempt_id, exc)
        raise
    finally:
        if held_lease is None:
            store.release_lease(workspace_id, slot_id, lease.token)

    stored = store.get_snapshot(workspace_id, snapshot_id)
    if (revision_delta and revision_delta.get("changed") and previous_same_day is not None
            and not stored["payload"].get("tentative")
            and hasattr(store, "downstream_forward_snapshots_for_base")):
        try:
            downstreams = store.downstream_forward_snapshots_for_base(
                workspace_id, binding_id, revision, recipe.recipe_id, recipe.digest(),
                session_date.isoformat(), previous_same_day["snapshotId"])
            for downstream in downstreams:
                try:
                    refreshed = compare_watch_snapshots(
                        stored["payload"], downstream["payload"],
                        gap_trading_days=list((downstream["payload"].get("diff") or {}).get("gapTradingDays") or []),
                    )
                except DomainError:
                    continue
                store.record_revision_comparison(
                    workspace_id, downstream_snapshot_id=downstream["snapshotId"],
                    base_session_date=session_date.isoformat(),
                    old_base_snapshot_id=previous_same_day["snapshotId"],
                    new_base_snapshot_id=snapshot_id, comparison=refreshed)
        except Exception:  # noqa: BLE001 - downstream artifact must not fail the publication
            pass
    return {
        "status": "published",
        "published": True,
        "reused": was_present,
        "jobState": JobState.SUCCEEDED.value,
        "evidenceStatus": verdict.evidence_status,
        "tentative": bool(verdict.tentative),
        "missingStocks": list(verdict.missing_stocks) if verdict.tentative else [],
        "missingLimit": verdict.missing_limit,
        "completeCount": verdict.complete_count if verdict.tentative else verdict.universe_count,
        "nextBackfillAt": next_backfill_at if verdict.tentative else None,
        "revisionKind": (stored["payload"].get("revisionKind") if isinstance(stored["payload"], dict) else None),
        "revisedFromSnapshotId": previous_same_day["snapshotId"] if previous_same_day and revision_delta and revision_delta.get("changed") else None,
        "dataQuality": verdict.data_quality,
        "slotId": slot_id,
        "attemptId": attempt_id,
        "snapshotId": snapshot_id,
        "revisionNo": stored["revisionNo"],
        "manifestId": manifest_id,
        "manifestDigest": manifest_digest,
        "requestKey": key,
        "resultDigest": stored["resultDigest"],
        "revisionsAudit": full_fp["revisionsAudit"],
        "payload": stored["payload"],
    }


def _resolve_recipe(recipe_id: str | None, recipe: DailyWatchRecipe | None) -> DailyWatchRecipe:
    if recipe is not None:
        if not isinstance(recipe, DailyWatchRecipe):
            raise DomainError(code="invalid_recipe", message="recipe must be a DailyWatchRecipe")
        if recipe_id is not None and recipe.recipe_id != recipe_id:
            raise DomainError(
                code="recipe_mismatch",
                message="explicit recipe does not match recipe_id",
                details={"recipeId": recipe_id, "explicitRecipeId": recipe.recipe_id},
            )
        registered = RECIPES.get(recipe.recipe_id)
        if registered is not None:
            registered_digest = registered.digest()
            explicit_digest = recipe.digest()
            if (
                recipe.recipe_version != registered.recipe_version
                or explicit_digest != registered_digest
                or recipe != registered
            ):
                raise DomainError(
                    code="recipe_mismatch",
                    message="explicit recipe does not match registered recipe version or digest",
                    details={
                        "recipeId": recipe.recipe_id,
                        "registeredVersion": registered.recipe_version,
                        "explicitVersion": recipe.recipe_version,
                        "registeredDigest": registered_digest,
                        "explicitDigest": explicit_digest,
                    },
                )
            return registered
        return recipe
    if not recipe_id:
        raise DomainError(code="invalid_recipe", message="recipe_id or recipe is required")
    return get_recipe(recipe_id)


def run_watch_day(
    store: Store, *, workspace_id: str, binding_id: str, revision: int, session_date: date,
    recipe_id: str | None = None, bundle: WatchInputBundle, mode: Mode = Mode.REPLAY,
    recipe: DailyWatchRecipe | None = None,
    actor: str = DEFAULT_WATCH_ACTOR, lease_ttl_ms: int = _LEASE_TTL_MS,
    explicit_validation: bool | None = None,
    trusted_suspension_sources: frozenset[str] = SUSPENSION_EVIDENCE_SOURCES,
    strict_fact_coverage: bool = True,
    gap_days_override: list[str] | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Synchronous daily watch runner over a pre-collected ``WatchInputBundle`` (tests & offline replay)."""
    resolved = _resolve_recipe(recipe_id, recipe)
    allow_validation = (mode is not Mode.FORWARD) if explicit_validation is None else explicit_validation
    return _persist_watch_bundle(
        store, workspace_id=workspace_id, binding_id=binding_id, revision=revision,
        session_date=session_date, recipe=resolved, bundle=bundle, mode=mode, actor=actor,
        lease_ttl_ms=lease_ttl_ms, explicit_validation=allow_validation,
        trusted_suspension_sources=trusted_suspension_sources,
        strict_fact_coverage=strict_fact_coverage, gap_days_override=gap_days_override,
        observed_at=observed_at,
    )


async def run_watch_day_async(
    store: Store, *, workspace_id: str, binding_id: str, revision: int, session_date: date,
    recipe_id: str | None = None, source: WatchMarketSource, mode: Mode = Mode.REPLAY,
    recipe: DailyWatchRecipe | None = None,
    actor: str = DEFAULT_WATCH_ACTOR, lease_ttl_ms: int = _LEASE_TTL_MS,
    explicit_validation: bool | None = None,
    trusted_suspension_sources: frozenset[str] = SUSPENSION_EVIDENCE_SOURCES,
    strict_fact_coverage: bool = True,
    observed_at: str | None = None,
    progress=None,
    should_cancel=None,
    quant_provider=None,
) -> dict[str, Any]:
    """Async formal daily watch runner over ``MarketWatchSource`` (public ``MarketClient``, ``fill="none"``)."""
    import inspect

    async def emit(update: dict[str, Any]) -> None:
        if progress is None:
            return
        try:
            outcome = progress(update)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:  # noqa: BLE001
            pass

    async def check_cancel() -> None:
        if should_cancel is None:
            return
        try:
            outcome = should_cancel()
            cancelled = bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
        except Exception:  # noqa: BLE001
            cancelled = False
        if cancelled:
            raise DomainError(code="attempt_cancelled", message="the job was cancelled by the user")
        if actor.startswith("desk:"):
            try:
                if store.job(workspace_id, actor[5:]).get("state") == "cancelled":
                    raise DomainError(code="attempt_cancelled", message="the job was cancelled by the user")
            except DomainError:
                raise
            except Exception:  # noqa: BLE001
                pass

    if getattr(source, "workspace", None) != workspace_id:
        raise DomainError(code="workspace_context_mismatch",
                          message="the Market source's trusted workspace does not match this watch run")
    resolved = _resolve_recipe(recipe_id, recipe)
    allow_validation = (mode is not Mode.FORWARD) if explicit_validation is None else explicit_validation
    await check_cancel()
    await emit({"phase": "reading", "done": 0, "total": None, "message": "读取行情数据准备中"})
    if getattr(resolved, "source_kind", "builtin") == "quant_signal":
        from .providers.quant_signal import (
            QuantSignalProvider,
            collect_quant_suspension_evidence,
            quant_evaluate,
        )

        provider = quant_provider
        if provider is None and hasattr(source, "score") and hasattr(source, "workspace"):
            provider = source
        if provider is None:
            source_ctx = getattr(source, "ctx", None) or getattr(getattr(source, "client", None), "ctx", None)
            if source_ctx is not None:
                provider = QuantSignalProvider(source_ctx, workspace_id)
        if provider is None:
            raise DomainError(code="quant_unavailable", message="Quant signal provider is unavailable.")
        score = await provider.score(resolved, session_date)
        await check_cancel()
        suspension_evidence = await collect_quant_suspension_evidence(source, resolved, score, session_date)
        await emit({"phase": "validating", "message": "校验 Quant 评分与数据完整性"})  # i18n: ignore
        bundle, verdict, computation = await asyncio.to_thread(
            quant_evaluate, resolved, score, allow_tentative=False,
            suspension_evidence=suspension_evidence,
        )
        previous = await asyncio.to_thread(
            store.latest_watch_snapshot_before,
            workspace_id, binding_id=binding_id, revision=revision, market=resolved.market,
            channel=Channel.WATCH, mode=mode, before_date=session_date,
            recipe_id=resolved.recipe_id, recipe_digest=resolved.digest(),
        )
        gap_days: list[str] | None = None
        if previous is not None:
            prev_day = date.fromisoformat(previous["sessionDate"])
            try:
                gap_days = await source.trading_days_between(resolved.calendar_id, prev_day, session_date)
            except Exception:  # noqa: BLE001
                gap_days = None
        await emit({"phase": "computing", "message": "计算全榜排名与匹配分"})
        result = await asyncio.to_thread(
            _persist_watch_bundle,
            store, workspace_id=workspace_id, binding_id=binding_id, revision=revision,
            session_date=session_date, recipe=resolved, bundle=bundle, mode=mode, actor=actor,
            lease_ttl_ms=lease_ttl_ms, explicit_validation=allow_validation,
            trusted_suspension_sources=trusted_suspension_sources,
            strict_fact_coverage=strict_fact_coverage, gap_days_override=gap_days,
            observed_at=observed_at,
            prepared=computation if verdict.ready else None,
            readiness=verdict,
        )
        await emit({"phase": "done", "message": "榜单已写入", "snapshotId": result.get("snapshotId")})
        return result
    kwargs: dict[str, Any] = {}
    try:
        names = set(inspect.signature(source.collect).parameters)
        if "progress" in names:
            kwargs["progress"] = progress
        if "should_cancel" in names:
            kwargs["should_cancel"] = should_cancel
    except (TypeError, ValueError):
        pass
    bundle = await source.collect(resolved, session_date, **kwargs)
    await check_cancel()
    await emit({"phase": "validating", "message": "校验股票池与数据完整性"})

    # Check if there is an earlier valid watch snapshot and compute exact trading-day gaps from the exchange calendar.
    previous = await asyncio.to_thread(
        store.latest_watch_snapshot_before,
        workspace_id, binding_id=binding_id, revision=revision, market=resolved.market,
        channel=Channel.WATCH, mode=mode, before_date=session_date,
        recipe_id=resolved.recipe_id, recipe_digest=resolved.digest(),
    )
    gap_days: list[str] | None = None
    if previous is not None:
        prev_day = date.fromisoformat(previous["sessionDate"])
        gap_days = await source.trading_days_between(resolved.calendar_id, prev_day, session_date)

    await emit({"phase": "computing", "message": "计算全榜排名与匹配分"})
    result = await asyncio.to_thread(
        _persist_watch_bundle,
        store, workspace_id=workspace_id, binding_id=binding_id, revision=revision,
        session_date=session_date, recipe=resolved, bundle=bundle, mode=mode, actor=actor,
        lease_ttl_ms=lease_ttl_ms, explicit_validation=allow_validation,
        trusted_suspension_sources=trusted_suspension_sources,
        strict_fact_coverage=strict_fact_coverage, gap_days_override=gap_days,
        observed_at=observed_at,
    )
    await emit({"phase": "done", "message": "榜单已写入", "snapshotId": result.get("snapshotId")})
    return result


def watch_detail(store: Store, workspace_id: str, snapshot_id: str) -> dict[str, Any]:
    """Read one stored watch snapshot in full (payload, full ranking, items, manifest)."""
    snap = store.get_snapshot(workspace_id, snapshot_id)
    if snap["payload"].get("channel") != Channel.WATCH.value:
        raise DomainError(code="invalid_channel", message="snapshot is not a watch snapshot",
                          details={"channel": snap["payload"].get("channel")})
    snap["items"] = store.list_items(workspace_id, snapshot_id)
    snap["manifest"] = store.get_manifest(workspace_id, snap["manifestId"])
    return snap


# ── User-Readable Markdown Formatter ───────────────────────────────────────────────────────────────────────────────

def _fmt_rank_change(change: int | None, *, first: bool) -> str:
    if first:
        return "首次观察"
    if change is None:
        return "未知/新入池"
    if change > 0:
        return f"+{change}"
    return str(change)


def _fmt_watch_status(status: str) -> str:
    return {
        "first_observation": "首次观察",
        "entered": "新进入",
        "retained": "继续留榜",
        "selected": "入选",
    }.get(status, status)


def render_watch_markdown(result: dict[str, Any]) -> str:
    """Render one daily watch run result (published OR blocked) as a clear, self-contained Markdown report."""
    lines: list[str] = []
    if result.get("status") == "blocked":
        lines.append(f"# 独立日频选股观察榜｜{result['sessionDate']}（数据门禁阻断）")
        lines.append("")
        lines.append("> **状态声明**：本次运行因数据就绪门禁未通过而**阻断**，**未发布当日观察榜快照**，"
                     "**不误报整榜退出**，不复制上日或月度信号冒充当日推荐。")
        lines.append("")
        lines.append("## 概览")
        lines.append("")
        lines.append("| 字段 | 值 |")
        lines.append("|---|---|")
        lines.append(f"| 交易日期 | `{result['sessionDate']}` |")
        lines.append(f"| 数据截止时间 | `{result['dataCutoffAt']}` |")
        lines.append(f"| 本地最新行情覆盖至 | `{result.get('dataThrough') or '—'}` |")
        lines.append(f"| 策略名称 | {result['strategyName']} |")
        lines.append(f"| 日频配方版本 | `{result['recipeId']}` v`{result['recipeVersion']}` (`{result['recipeDigest'][:12]}`) |")
        lines.append(f"| 运行模式 / 时效 | `{result['mode']}` / `{result['validity']}` |")
        lines.append(f"| 任务状态 / 证据状态 | `{result['jobState']}` / `{result['evidenceStatus']}` |")
        lines.append(f"| 股票池 / 有效输入 / 未解释缺口 | {result['universeCount']} / "
                     f"{result['dataQuality']['validInputCount']} / {result['dataQuality']['unknownMissingCount']} |")
        lines.append(f"| 阻断原因码 | `{', '.join(result['blockingCodes'])}` |")
        last = result.get("lastValidSnapshot")
        if last:
            lines.append(f"| 上一有效观察日（只读参考） | `{last['sessionDate']}`（快照 `{last['snapshotId'][:12]}`，未改写） |")
        else:
            lines.append("| 上一有效观察日 | 无 |")
        lines.append("")
        lines.append("## 阻断原因明细")
        lines.append("")
        for item in result.get("blockingReasons") or []:
            lines.append(f"- **`{item['code']}`**：{item['message']}")
        exclusions = result.get("exclusions") or []
        if exclusions:
            lines.append("")
            lines.append("## 缺失与异常标的明细")
            lines.append("")
            lines.append("| 股票代码 | 股票名称 | 覆盖分类 | 原因码 | 说明 |")
            lines.append("|---|---|---|---|---|")
            for ex in exclusions[:50]:
                lines.append(
                    f"| `{ex['symbol']}` | {ex.get('name') or '—'} | `{ex['coverageClass']}` | "
                    f"`{ex.get('exclusionCode') or '—'}` | {ex.get('reason') or '—'} |"
                )
        return "\n".join(lines) + "\n"

    payload = result["payload"]
    diff = payload.get("diff") or {}
    first = bool(diff.get("first"))
    outcome = payload["outcome"]
    mode = payload["mode"]
    mode_tag = "历史隔离回放 (replay)" if mode == "replay" else ("事后补算 (backfill)" if mode == "backfill" else "前向观察 (forward)")

    lines.append(f"# 独立日频选股观察榜｜{payload['sessionDate']}｜{payload['recipeId']}")
    lines.append("")
    lines.append("> **边界与语义声明**：本表为独立日频观察榜（`channel=watch`），与原月频策略决策（`decision`）"
                 "及模拟执行（`simulation`）严格分离。**不复制月度信号、不虚构交易仓位或权重、不归属原月频历史收益。**")
    lines.append("")
    lines.append("## 1. 元信息与数据质量")
    lines.append("")
    lines.append("| 字段 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 交易日期 | `{payload['sessionDate']}` |")
    lines.append(f"| 数据截止时间 | `{payload['dataCutoffAt']}` |")
    lines.append(f"| 实际参与行情截止 | `{payload.get('dataThrough') or '—'}` |")
    lines.append(f"| 策略名称 | {payload['strategyName']} |")
    lines.append(f"| 日频配方版本 | `{payload['recipeId']}` v`{payload['recipeVersion']}`（摘要 `{payload['recipeDigest'][:12]}`） |")
    lines.append(f"| 运行模式 / 时效 / 发布性质 | **{mode_tag}** / `{payload['validity']}` / `{payload['publication']}` |")
    lines.append(f"| 榜单结果状态 | `{outcome}`（快照 `{payload.get('snapshotId', '')[:12]}`，修订 `#{result.get('revisionNo', 1)}`） |")
    lines.append(f"| 数据质量 / 证据状态 | `{payload['dataQuality']['status']}` / `{payload['evidenceStatus']}`（清单 `{(payload.get('inputManifestId') or '')[:12]}`） |")
    lines.append(f"| 股票池 / 有效排名 / 排除 / Top20 入选 | {payload['universeCount']} / {payload['rankedCount']} / {payload['excludedCount']} / {payload['selectedCount']} |")
    prev_day = diff.get("previousSessionDate")
    if first:
        lines.append("| 比较基准 | **首次观察**（无更早有效日榜，不记作全新增） |")
    else:
        gap_note = f"（中间跨缺口交易日：{', '.join(diff.get('gapTradingDays') or [])}）" if diff.get("historyGap") else ""
        lines.append(f"| 比较基准（上一有效交易日） | `{prev_day}`（快照 `{(diff.get('previousSnapshotId') or '')[:12]}`）{gap_note} |")
        lines.append(f"| Top20 日间变动 | 新进入 **{diff.get('enteredCount', 0)}** · 退出 **{diff.get('exitedCount', 0)}** · 继续留榜 **{diff.get('retainedCount', 0)}** |")
    lines.append("")

    top_n_label = payload.get("selectedCount") or len(payload.get("targets") or [])
    if outcome == Outcome.EMPTY.value:
        lines.append("## 2. 观察名单")
        lines.append("")
        lines.append("_经数据门禁证实：当日所有成分股均因可解释原因排除，有效排名数为 0，正常空榜（`outcome=empty`），非数据失败。_")
        lines.append("")
    else:
        has_raw_value = any(row.get("rawValue") is not None for row in (payload.get("targets") or []))
        raw_col_label = "原始因子值" if has_raw_value else "原始250日波动率"
        lines.append(f"## 2. 前 {top_n_label} 观察名单（按预处理因子分值排序）")
        lines.append("")
        lines.append(f"| 排名 | 股票代码 | 股票名称 | CSRC 行业 | 因子分值 | {raw_col_label} | 上日排名 | 排名变化 | 留榜状态 |")
        lines.append("|---:|---|---|---|---:|---:|---:|---:|---|")
        for row in payload.get("targets") or []:
            prev_r = "—" if row.get("previousRank") is None else str(row["previousRank"])
            chg = _fmt_rank_change(row.get("rankChange"), first=first)
            st = _fmt_watch_status(str(row.get("watchStatus") or "selected"))
            raw_num = row.get("rawValue") if has_raw_value else row.get("rawVolatility")
            raw_text = f"{raw_num:.6f}" if raw_num is not None else "—"
            lines.append(
                f"| {row['rank']} | `{row['symbol']}` | {row.get('name') or '—'} | {row.get('industry') or '—'} | "
                f"{row['score']:+.6f} | {raw_text} | {prev_r} | {chg} | {st} |"
            )
        lines.append("")

    lines.append("## 3. 较上一有效交易日变动明细")
    lines.append("")
    if first:
        lines.append("- **首次观察**：无上一有效交易日基准，不计算新进入/退出。")
    else:
        entered = [r for r in (diff.get("topListDelta") or []) if r["status"] == "entered"]
        retained = [r for r in (diff.get("topListDelta") or []) if r["status"] == "retained"]
        exited = diff.get("exitedDetails") or []
        lines.append(f"- **新进入（{len(entered)} 只）**：" + (
            "、".join(f"`{r['symbol']}` {r.get('name') or ''}（#{r['previousRank'] if r['previousRank'] is not None else '新入池'} → #{r['currentRank']}）"
                      for r in entered) if entered else "无"
        ))
        lines.append(f"- **退出（{len(exited)} 只）**：" + (
            "、".join(f"`{r['symbol']}` {r.get('name') or ''}（#{r['previousRank']} → #{r['currentRank'] if r['currentRank'] is not None else '离榜/排除'}，{r['exitReason']}）"
                      for r in exited) if exited else "无"
        ))
        lines.append(f"- **继续留榜（{len(retained)} 只）**：" + (
            "、".join(f"`{r['symbol']}`" for r in retained) if retained else "无"
        ))
        if exited:
            lines.append("")
            lines.append("| 退出标的 | 股票名称 | 上日排名 | 当日全榜排名 | 排名变化 | 退出原因 |")
            lines.append("|---|---|---:|---:|---:|---|")
            for ex in exited:
                cur_r = "—" if ex.get("currentRank") is None else str(ex["currentRank"])
                chg = "离榜" if ex.get("currentRank") is None else _fmt_rank_change(ex.get("rankChange"), first=False)
                lines.append(
                    f"| `{ex['symbol']}` | {ex.get('name') or '—'} | {ex['previousRank']} | {cur_r} | {chg} | `{ex['exitReason']}` |"
                )
    lines.append("")

    lines.append("## 4. 缺失数据与排除明细")
    lines.append("")
    exclusions = payload.get("exclusions") or []
    if not exclusions:
        lines.append("- 当日股票池无排除标的（500/500 全部进入有效排名）。")
    else:
        lines.append("| 股票代码 | 股票名称 | 覆盖分类 | 排除代码 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for ex in exclusions:
            lines.append(
                f"| `{ex['symbol']}` | {ex.get('name') or '—'} | `{ex['coverageClass']}` | "
                f"`{ex.get('exclusionCode') or '—'}` | {ex.get('reason') or '—'} |"
            )
    lines.append("")
    return "\n".join(lines)
