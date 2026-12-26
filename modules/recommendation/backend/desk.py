"""Terminal jobs: what the panel starts, what runs after close, and the private routes serving both.

One queue, one runner. A job only reads public providers and commits into this module's own store. The
scheduler polls the exchange calendar and the market's own completion records; it never collects data.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import replace as dataclass_replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, Response
from talyx_sdk.i18n import t

from .backfill import (
    build_fetch_requests,
    due_ms_on_discovery,
    fetch_missing,
    schedule_ms,
)
from .continuous import continuous_preflight
from .desk_store import DeskStore, watch_config
from .domain import Activation, Channel, DomainError, Mode, content_digest
from .insights import instrument_history, resonance
from .providers.quant_signal import (
    QuantSignalProvider,
    build_quant_recipe,
    collect_quant_suspension_evidence,
    quant_evaluate,
    reconfigure_quant_recipe,
    sync_quant_recipe,
)
from .recipes import (
    RECIPES,
    DailyWatchRecipe,
    build_custom_recipe,
    new_custom_recipe_id,
    new_quant_recipe_id,
    next_custom_version,
    pool_index_symbols,
    template_catalog,
)
from .watch import run_watch_day_async
from .watch_engine import (
    ReadinessVerdict,
    build_watch_payload,
    compare_watch_snapshots,
    compute_daily_watch,
    evaluate_watch_readiness,
)

log = logging.getLogger("talyx.recommendation.desk")
POLL_SECONDS = 120
# Automatic forward retry policy: exponential backoff capped at 15 minutes; transient failures repeat at the
# capped interval until they succeed or become an unrecoverable failure. Unrecoverable errors wait for input
# change or an explicit manual run; a user cancel waits for manual action too.
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 900
_RETRY_TRANSIENT_BLOCK_CODES = frozenset({"input_revision_changed", "publication_expired"})
_RETRY_MANUAL_ERROR_CODES = frozenset({
    "revision_unverified", "revision_not_active", "binding_not_enabled", "binding_paused",
    "unknown_recipe", "invalid_recipe", "invalid_input", "session_date_mismatch",
    "workspace_context_mismatch", "calendar_unknown", "unsupported_run", "forbidden",
    "unauthorized", "payment_required", "conflict", "stale_revision",
})
_STATUS = {"conflict": 409, "stale_revision": 409, "job_busy": 409, "not_cancellable": 409,
           "lease_busy": 409, "not_found": 404, "unsupported_run": 409, "job_state_terminal": 409,
           "revision_unverified": 409, "revision_not_active": 409, "no_active_revision": 409,
           "binding_not_enabled": 409, "binding_paused": 409, "channel_not_enabled": 409}


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _local_date(timezone: str) -> date:
    return _now_utc().astimezone(ZoneInfo(timezone)).date()


def ensure_watch_binding(store: DeskStore, ws: str, recipe: DailyWatchRecipe) -> int:
    """The recipe's one binding per workspace, created disabled on first use; returns its revision."""
    config = watch_config(ws, recipe)
    known = {b["bindingId"]: b for b in store.list_bindings(ws)}
    if config.binding_id not in known:
        store.create_binding(ws, config)
        return 1
    current = known[config.binding_id]["currentRevision"]
    stored = store.get_revision_config(ws, config.binding_id, current)
    if stored["config"]["paramsDigest"] != config.params_digest:
        # A new recipe version is a new candidate revision; the old one keeps its history and stays untouched.
        return store.add_binding_revision(ws, config.binding_id, current, config)
    return current


def error_body(error: DomainError | Exception) -> dict:
    code = getattr(error, "code", None) or "handler_error"
    message = getattr(error, "message", None) or t("The request could not be completed.")
    return {"error": {"code": code, "message": message, "traceId": uuid.uuid4().hex}}


def status_of(error: Exception) -> int:
    return _STATUS.get(getattr(error, "code", ""), 400 if isinstance(error, DomainError) else 500)


_SUMMARY_MESSAGE_LIMIT = 300


def _blocking_message(result: dict) -> str | None:
    reasons = result.get("blockingReasons") or []
    parts: list[str] = []
    seen: set[str] = set()
    for item in reasons:
        raw = item.get("message") if isinstance(item, dict) else (item if isinstance(item, str) else None)
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if text and text not in seen:
            seen.add(text)
            parts.append(text)
    if not parts:
        return None
    joined = "；".join(parts)
    if len(joined) > _SUMMARY_MESSAGE_LIMIT:
        return joined[: _SUMMARY_MESSAGE_LIMIT - 1] + "…"
    return joined


def summary(result: dict) -> dict:
    payload = result.get("payload") or {}
    missing = sorted({row.get("symbol") for row in result.get("exclusions") or []
                      if row.get("coverageClass") in {"unknown_missing", "invalid"} and row.get("symbol")})
    for item in result.get("missingStocks") or []:
        symbol = item.get("symbol") if isinstance(item, dict) else None
        if isinstance(symbol, str) and symbol and symbol not in missing:
            missing.append(symbol)
    out = {"snapshotId": result.get("snapshotId"), "reused": bool(result.get("reused")),
           "blockingCodes": list(result.get("blockingCodes") or []),
           "missingSymbols": missing[:30],
           "missingCount": len(missing),
           "outcome": payload.get("outcome"), "sessionDate": payload.get("sessionDate") or result.get("sessionDate"),
           "tentative": bool(result.get("tentative") or payload.get("tentative")),
           "missingStocks": list(result.get("missingStocks") or payload.get("missingStocks") or [])[:50],
           "missingLimit": result.get("missingLimit"),
           "completeCount": result.get("completeCount", payload.get("completeCount")),
           "nextBackfillAt": result.get("nextBackfillAt") or payload.get("nextBackfillAt"),
           "revisionNo": result.get("revisionNo"),
           "revisionKind": result.get("revisionKind") or payload.get("revisionKind"),
           "realtime": result.get("realtime", payload.get("realtime"))}
    message = _blocking_message(result)
    if message:
        out["message"] = message
    return out


class Desk:
    def __init__(self, ctx, store: DeskStore):
        self.ctx, self.store = ctx, store
        self.sources: dict[str, object] = {}
        self.wakeup = asyncio.Event()
        self._current_job_id: str | None = None
        self._current_task: asyncio.Task | None = None
        self.states: dict[str, dict] = {}
        self._quant_providers: dict[str, object] = {}
        self._last_schedule_ms = 0
        self._backfill_tasks: dict[tuple, asyncio.Task] = {}
        self._backfill_semaphore = asyncio.Semaphore(int(os.environ.get(
            "TALYX_RECOMMENDATION_BACKFILL_CONCURRENCY", "1")))

    def wake(self) -> None:
        """A job the panel just queued runs at once instead of at the next poll."""
        self.wakeup.set()

    def cancel_job(self, job_id: str) -> None:
        if self._current_job_id == job_id and self._current_task is not None:
            self._current_task.cancel()

    def source(self, ws: str):
        from .providers.market_watch import MarketWatchSource
        if ws not in self.sources:
            self.sources[ws] = MarketWatchSource(self.ctx, workspace=ws)
        return self.sources[ws]

    def quant_provider(self, ws: str):
        cached = self._quant_providers.get(ws)
        if cached is not None:
            return cached
        ctx = self.ctx
        if ctx is None:
            source = self.sources.get(ws)
            if source is not None and hasattr(source, "score") and hasattr(source, "workspace"):
                return source
            ctx = getattr(source, "ctx", None) if source is not None else None
        if ctx is None:
            raise DomainError(code="quant_unavailable", message=t("Quant signal provider is unavailable."))
        provider = QuantSignalProvider(ctx, ws)
        self._quant_providers[ws] = provider
        return provider

    def recipe(self, ws: str, recipe_id: str) -> DailyWatchRecipe:
        recipe = RECIPES.get(recipe_id)
        if recipe is not None:
            return recipe
        found = self.store.get_custom_recipe(ws, recipe_id)
        if found is None:
            raise DomainError(code="unknown_recipe", message="unknown daily watch recipe",
                              details={"recipeId": recipe_id})
        return found

    def _retry_input_token(self, ws: str, binding: str, revision: int, recipe: DailyWatchRecipe,
                           day: date) -> str:
        """Cheap fingerprint of the inputs a manual-only retry gate waits on (revision/day/snapshot/binding state)."""
        latest = None
        if hasattr(self.store, "latest_watch_snapshot_on_day"):
            try:
                latest = self.store.latest_watch_snapshot_on_day(
                    ws, binding_id=binding, revision=revision, market=recipe.market,
                    channel=Channel.WATCH, mode=Mode.FORWARD, session_date=day,
                    recipe_id=recipe.recipe_id, recipe_digest=recipe.digest())
            except Exception:  # noqa: BLE001
                latest = None
        updated = self.store.binding_updated_at(ws, binding) if hasattr(self.store, "binding_updated_at") else None
        return content_digest({
            "recipe": recipe.digest(), "revision": revision, "day": day.isoformat(),
            "latestSnapshotId": latest.get("snapshotId") if latest else None,
            "latestRevisionNo": latest.get("revisionNo") if latest else None,
            "bindingUpdatedAt": updated,
        })

    def _record_forward_retry(self, ws: str, job: dict, request: dict, recipe: DailyWatchRecipe | None,
                              revision: int, state: str, result: dict) -> None:
        """Persist the automatic retry condition for one strategy revision/date after a forward job ends."""
        if job.get("mode") != "forward" or recipe is None:
            return
        binding, day_iso = job["bindingId"], job["sessionDate"]
        try:
            day = date.fromisoformat(day_iso)
        except ValueError:
            return
        if state == "succeeded":
            self.store.clear_retry(ws, binding, revision, day_iso)
            return
        if request.get("backfill"):
            # Backfill targets own their own schedule/retry table; never create a second auto-retry loop.
            self.store.clear_retry(ws, binding, revision, day_iso)
            return
        existing = self.store.get_retry(ws, binding, revision, day_iso)
        if state == "cancelled":
            self.store.save_retry(
                ws, binding, revision, day_iso, recipe.recipe_id, state="cancelled",
                attempts=(existing or {}).get("attempts", 0), next_at_ms=None,
                error_code="cancelled", error="cancelled by user",
                input_token=self._retry_input_token(ws, binding, revision, recipe, day),
                last_attempt_ms=self._store_now_ms())
            return
        codes = set(result.get("blockingCodes") or [])
        error_code = ",".join(sorted(codes)) if codes else (result.get("errorCode") or state)
        message = result.get("message") or error_code
        token = self._retry_input_token(ws, binding, revision, recipe, day)
        now_ms = self._store_now_ms()
        if state == "blocked":
            missing = result.get("missingStocks") or result.get("missingSymbols") or []
            if ("market_incomplete" in codes or "signal_stale" in codes
                    or ("coverage_unexplained" in codes and missing)):
                # Data-gap blockers are owned by the persisted backfill target (or will be next tick); no
                # independent auto-retry row.
                self.store.clear_retry(ws, binding, revision, day_iso)
                return
            transient = bool(codes & _RETRY_TRANSIENT_BLOCK_CODES)
        elif state == "failed":
            transient = (result.get("errorCode") not in _RETRY_MANUAL_ERROR_CODES
                         and result.get("errorCode") not in _RETRY_TRANSIENT_BLOCK_CODES | {"cancelled"})
            if result.get("errorCode") in {"session_closed", "session_waiting_market", "session_calendar_unknown"}:
                transient = False
        else:
            transient = False
        if existing and existing.get("state") == "backoff" and transient:
            attempts = int(existing.get("attempts", 0)) + 1
        elif transient:
            attempts = 1
        if transient:
            delay = min(RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)), RETRY_MAX_SECONDS)
            self.store.save_retry(
                ws, binding, revision, day_iso, recipe.recipe_id, state="backoff",
                attempts=attempts, next_at_ms=now_ms + delay * 1000, error_code=error_code,
                error=message, input_token=token, last_attempt_ms=now_ms)
        else:
            self.store.save_retry(
                ws, binding, revision, day_iso, recipe.recipe_id, state="waiting_manual",
                attempts=(existing or {}).get("attempts", 0), next_at_ms=None, error_code=error_code,
                error=message, input_token=token, last_attempt_ms=now_ms)

    async def _forward_retry_gate(self, ws: str, binding: str, revision: int,
                                  recipe: DailyWatchRecipe, day_iso: str,
                                  latest_job: dict | None = None) -> bool:
        """Whether a forward attempt for this day may be queued now.

        A persisted retry row owns the backoff / manual / cancelled condition, including for older sessions that are
        recovered after a restart across midnight. A pending backfill target owns data-gap retries, and an in-flight
        job owns the day until it finishes. Terminal jobs without a retry row (legacy or interrupted) get one derived
        from their result so discovery can never spin or silently publish twice.
        """
        pending = await asyncio.to_thread(self.store.get_backfill, ws, binding, revision, day_iso)
        if pending and pending.get("state") == "pending":
            return False
        latest = latest_job if latest_job is not None else await asyncio.to_thread(
            self.store.latest_forward_job, ws, binding, revision, day_iso)
        if latest is not None and latest.get("state") in {"queued", "running"}:
            return False
        retry = await asyncio.to_thread(self.store.get_retry, ws, binding, revision, day_iso)
        now_ms = self._store_now_ms()
        day = date.fromisoformat(day_iso)
        if retry is not None:
            state = retry.get("state")
            if state in {"waiting_manual", "cancelled"}:
                token = await asyncio.to_thread(self._retry_input_token, ws, binding, revision, recipe, day)
                if retry.get("inputToken") == token:
                    return False
                await asyncio.to_thread(self.store.clear_retry, ws, binding, revision, day_iso)
                return True
            if state == "backoff":
                if retry.get("nextAtMs") is not None and now_ms < int(retry["nextAtMs"]):
                    return False
                return True
            return False
        if latest is None:
            return True
        if latest.get("state") == "succeeded":
            return False
        token = await asyncio.to_thread(self._retry_input_token, ws, binding, revision, recipe, day)
        result = latest.get("result") or {}
        if latest.get("state") == "cancelled":
            await asyncio.to_thread(
                self.store.save_retry, ws, binding, revision, day_iso, recipe.recipe_id, state="cancelled",
                attempts=0, next_at_ms=None, error_code="cancelled", error="cancelled by user",
                input_token=token, last_attempt_ms=now_ms)
            return False
        codes = set(result.get("blockingCodes") or [])
        missing = result.get("missingStocks") or result.get("missingSymbols") or []
        if latest.get("state") == "blocked" and (
                "market_incomplete" in codes or "signal_stale" in codes
                or ("coverage_unexplained" in codes and bool(missing))):
            # Owned by the persisted backfill target; an orphan block without a pending target (legacy or dropped
            # rows, e.g. 2026-12-16) rebuilds one due target instead of staying stuck forever.
            if pending is None or pending.get("state") != "pending":
                missing_stocks = result.get("missingStocks") or []
                missing_symbols = result.get("missingSymbols") or []
                if not missing_stocks and isinstance(missing_symbols, list):
                    missing_stocks = [{"symbol": symbol, "fields": ["bars"]}
                                      for symbol in missing_symbols if isinstance(symbol, str)]
                fields: dict[str, list[str]] = {}
                for item in missing_stocks:
                    if not isinstance(item, dict):
                        continue
                    for fname in item.get("fields") or []:
                        if isinstance(fname, str) and item.get("symbol"):
                            fields.setdefault(fname, []).append(str(item["symbol"]))
                now_local = _now_utc().astimezone(ZoneInfo("Asia/Shanghai"))
                next_ms = due_ms_on_discovery(day, now_local)
                await asyncio.to_thread(
                    self.store.upsert_backfill, ws, binding, revision, recipe.recipe_id, day_iso,
                    missing_stocks=missing_stocks, fields=fields, next_at_ms=next_ms,
                    last_error=result.get("message") or "recovered blocked session without backfill target",
                    last_error_code="orphan_recovered")
            return False
        transient = bool(codes & _RETRY_TRANSIENT_BLOCK_CODES) or (
            latest.get("state") == "failed"
            and result.get("errorCode") not in _RETRY_MANUAL_ERROR_CODES
            and result.get("errorCode") not in _RETRY_TRANSIENT_BLOCK_CODES | {"cancelled"})
        if transient:
            delay = min(RETRY_BASE_SECONDS, RETRY_MAX_SECONDS)
            await asyncio.to_thread(
                self.store.save_retry, ws, binding, revision, day_iso, recipe.recipe_id,
                state="backoff", attempts=1, next_at_ms=now_ms + delay * 1000,
                error_code=result.get("errorCode") or ",".join(sorted(codes)) or latest.get("state"),
                error=result.get("message") or result.get("errorCode") or latest.get("state"),
                input_token=token, last_attempt_ms=now_ms)
        else:
            await asyncio.to_thread(
                self.store.save_retry, ws, binding, revision, day_iso, recipe.recipe_id,
                state="waiting_manual", attempts=0, next_at_ms=None,
                error_code=",".join(sorted(codes)) or result.get("errorCode") or latest.get("state"),
                error=result.get("message") or result.get("errorCode") or latest.get("state"),
                input_token=token, last_attempt_ms=now_ms)
        return False

    async def note_cancel(self, ws: str, job: dict) -> None:
        """A user cancel must not immediately re-trigger an automatic run for the same revision/date."""
        if job.get("mode") != "forward" or not job.get("bindingId"):
            return
        binding, revision, day_iso = job["bindingId"], job["revision"], job["sessionDate"]
        try:
            recipe_id = self.store.get_binding(ws, binding)["latestConfig"].get("rollingPolicy")
            recipe = self.recipe(ws, recipe_id) if recipe_id else None
        except Exception:  # noqa: BLE001
            recipe = None
        existing = self.store.get_retry(ws, binding, revision, day_iso)
        token = self._retry_input_token(ws, binding, revision, recipe, date.fromisoformat(day_iso)) if recipe else None
        self.store.save_retry(
            ws, binding, revision, day_iso, recipe.recipe_id if recipe else "", state="cancelled",
            attempts=(existing or {}).get("attempts", 0), next_at_ms=None, error_code="cancelled",
            error="cancelled by user", input_token=token, last_attempt_ms=self._store_now_ms())

    async def execute(self, ws: str, job: dict, request: dict) -> None:
        job_id, actor = job["id"], f"desk:{job['id']}"
        self._current_job_id = job_id
        self._current_task = asyncio.current_task()
        should_cancel = lambda: self.store.job(ws, job_id)["state"] == "cancelled"
        downstream_trigger = None
        recipe: DailyWatchRecipe | None = None
        revision = job.get("revision", 0)

        async def report(update: dict) -> None:
            progress = {**update, "updatedAtMs": int(datetime.now(UTC).timestamp() * 1000)}
            await asyncio.to_thread(self.store.update_progress, ws, job_id, progress)

        try:
            if job["mode"] == "import":
                from .catalog import import_history
                await report({"phase": "importing", "message": "导入历史记录"})
                outcome = await import_history(self.ctx, self.store, ws, request["objectId"], request["runId"])
                result = {"bindingId": outcome.get("bindingId"), "decisionCount": outcome.get("decisionCount"),
                          "simulationCount": outcome.get("simulationCount")}
                state, stage = "succeeded", "imported"
            else:
                recipe = self.recipe(ws, request["recipeId"])
                revision = job["revision"] or await asyncio.to_thread(ensure_watch_binding, self.store, ws, recipe)
                if job["mode"] == "forward":
                    from .forward import run_forward_watch
                    target_day = date.fromisoformat(job["sessionDate"])
                    outcome = await asyncio.wait_for(run_forward_watch(
                        self.store, workspace_id=ws, binding_id=job["bindingId"], revision=revision,
                        recipe_id=recipe.recipe_id, source=self.source(ws), session_date=target_day,
                        recipe=recipe, actor=actor, manual=bool(request.get("manual")),
                        progress=report, should_cancel=should_cancel,
                        quant_provider=(self.quant_provider(ws)
                                        if getattr(recipe, "source_kind", "builtin") == "quant_signal" else None),
                    ), timeout=float(os.environ.get("TALYX_RECOMMENDATION_JOB_TIMEOUT", "1800")))
                    result = summary(outcome)
                    if outcome.get("published"):
                        state, stage = "succeeded", "published"
                        if outcome.get("tentative"):
                            existing_target = await asyncio.to_thread(
                                self.store.get_backfill, ws, job["bindingId"], revision, target_day.isoformat())
                            next_ms = due_ms_on_discovery(
                                target_day, _now_utc(),
                                attempts=(existing_target or {}).get("attempts", 0),
                                last_attempt_ms=(existing_target or {}).get("lastAttemptAtMs"))
                            fields = {}
                            for item in outcome.get("missingStocks") or []:
                                for fname in item.get("fields") or []:
                                    fields.setdefault(fname, []).append(item.get("symbol"))
                            await asyncio.to_thread(
                                self.store.upsert_backfill, ws, job["bindingId"], revision, recipe.recipe_id,
                                target_day.isoformat(), missing_stocks=outcome.get("missingStocks") or [],
                                fields=fields, next_at_ms=next_ms, last_job_id=job_id)
                        else:
                            await asyncio.to_thread(
                                self.store.complete_backfill, ws, job["bindingId"], revision, target_day.isoformat())
                        if not outcome.get("reused") and (
                                outcome.get("revisionKind") == "data_revision"
                                or outcome.get("revisedFromSnapshotId")
                                or request.get("recompute")):
                            downstream_trigger = (ws, job["bindingId"], revision, recipe, target_day)
                    else:
                        state, stage = "blocked", "readiness"
                        codes = set(outcome.get("blockingCodes") or [])
                        missing_stocks = outcome.get("missingStocks") or []
                        needs_backfill = (
                            "market_incomplete" in codes
                            or ("coverage_unexplained" in codes and bool(missing_stocks))
                            or ("signal_stale" in codes and bool(missing_stocks))
                        )
                        if needs_backfill:
                            if request.get("postClose"):
                                # Post-close waiting for market data is normal, not a user-facing error alert.
                                result["waitingMarket"] = True
                            existing_target = await asyncio.to_thread(
                                self.store.get_backfill, ws, job["bindingId"], revision, target_day.isoformat())
                            next_ms = due_ms_on_discovery(
                                target_day, _now_utc(),
                                attempts=(existing_target or {}).get("attempts", 0),
                                last_attempt_ms=(existing_target or {}).get("lastAttemptAtMs"))
                            await asyncio.to_thread(
                                self.store.upsert_backfill, ws, job["bindingId"], revision, recipe.recipe_id,
                                target_day.isoformat(), missing_stocks=missing_stocks,
                                fields={}, next_at_ms=next_ms,
                                last_error=(outcome.get("blockingReasons") or [{}])[0].get("message")
                                if outcome.get("blockingReasons") else "missing data",
                                last_error_code=",".join(sorted(codes)), last_job_id=job_id)
                else:
                    if request.get("autoDate") or not job.get("sessionDate"):
                        outcome = await self._auto_replay(ws, job, request, recipe, revision, actor,
                                                          report, should_cancel)
                    else:
                        outcome = await asyncio.wait_for(run_watch_day_async(
                            self.store, workspace_id=ws, binding_id=job["bindingId"], revision=revision,
                            session_date=date.fromisoformat(job["sessionDate"]), recipe_id=recipe.recipe_id,
                            recipe=recipe, source=self.source(ws), actor=actor, explicit_validation=True,
                            progress=report, should_cancel=should_cancel,
                            quant_provider=(self.quant_provider(ws)
                                            if getattr(recipe, "source_kind", "builtin") == "quant_signal" else None),
                        ), timeout=float(os.environ.get("TALYX_RECOMMENDATION_JOB_TIMEOUT", "1800")))
                    result = summary(outcome)
                    if outcome.get("published"):
                        state, stage = "succeeded", "published"
                        if job["mode"] == "replay":
                            await asyncio.to_thread(self._verified, ws, job["bindingId"], revision, recipe, outcome)
                    else:
                        state, stage = "blocked", "readiness"
        except asyncio.CancelledError:
            try:
                if self.store.job(ws, job_id)["state"] == "cancelled":
                    await asyncio.to_thread(self._record_forward_retry, ws, job, request, recipe,
                                            revision, "cancelled", {})
                    return
            except Exception:  # noqa: BLE001
                return
            raise
        except DomainError as error:
            result, state, stage = {"errorCode": error.code, "message": error.message}, "failed", "error"
            if error.code == "attempt_cancelled":
                try:
                    if self.store.job(ws, job_id)["state"] == "cancelled":
                        await asyncio.to_thread(self._record_forward_retry, ws, job, request, recipe,
                                                revision, "cancelled", {})
                        return
                except Exception:  # noqa: BLE001
                    return
        except TimeoutError:
            result, state, stage = {"errorCode": "timeout", "message": "任务超时，已停止等待并保留后续重试机会。"}, "failed", "timeout"
        except Exception as error:  # noqa: BLE001 - the job records a stable code, never a traceback
            log.exception("Job %s failed", job_id)
            result, state, stage = {"errorCode": type(error).__name__, "message": str(error) or type(error).__name__}, "failed", "error"
        finally:
            self._current_job_id = None
            self._current_task = None
        await asyncio.to_thread(self.store.finish, ws, job_id, state, stage, result)
        try:
            await asyncio.to_thread(self._record_forward_retry, ws, job, request, recipe, revision, state, result)
        except Exception:  # noqa: BLE001 - retry bookkeeping must not lose the finished job
            log.exception("Could not persist retry condition for job %s", job_id)
        if downstream_trigger is not None:
            d_ws, d_binding, d_revision, d_recipe, d_day = downstream_trigger
            try:
                await self._enqueue_downstream_recompute(d_ws, d_binding, d_revision, d_recipe, d_day)
            except Exception:  # noqa: BLE001 - downstream recalculation must not fail the published job
                log.exception("Failed to enqueue downstream recompute after revision")

    async def _enqueue_downstream_recompute(self, ws: str, binding: str, revision: int,
                                            recipe: DailyWatchRecipe, day: date) -> None:
        if not hasattr(self.store, "forward_snapshot_dates_after"):
            return
        later = await asyncio.to_thread(
            self.store.forward_snapshot_dates_after, ws, binding, revision, day.isoformat(),
            recipe.recipe_id, recipe.digest())
        if not later:
            return
        next_day = later[0]
        try:
            await asyncio.to_thread(self.store.clear_retry, ws, binding, revision, next_day)
            await asyncio.to_thread(
                self.store.enqueue, ws, uuid.uuid4().hex, binding, revision, "forward", next_day,
                {"recipeId": recipe.recipe_id, "manual": True, "backfill": True, "recompute": True})
            self.wake()
        except DomainError as error:
            if error.code not in {"job_busy", "conflict"}:
                raise

    async def _auto_replay(self, ws: str, job: dict, request: dict, recipe: DailyWatchRecipe, revision: int,
                           actor: str, report, should_cancel) -> dict:
        """Trial run: automatically locate this strategy's most recent complete trading day."""
        source = self.source(ws)
        from .forward import forward_target
        candidates: list[date] = []
        try:
            target = await forward_target(source, recipe.recipe_id, recipe=recipe)
            latest_iso = target.get("sessionDate")
            if target.get("status") == "ready" and latest_iso:
                latest_day = date.fromisoformat(str(latest_iso))
                reader = getattr(source, "_calendar_sessions", None)
                if callable(reader):
                    cal = await reader(recipe.calendar_id, latest_day - timedelta(days=30), latest_day)
                    sessions = sorted(str(s.get("date")) for s in cal.get("sessions") or []
                                      if isinstance(s, dict) and str(s.get("date") or "") <= latest_iso)
                    candidates = [date.fromisoformat(d) for d in reversed(sessions)][:12]
                if latest_day not in candidates:
                    candidates.insert(0, latest_day)
        except Exception:  # noqa: BLE001 - fallback to job day
            pass
        if not candidates:
            candidates = [date.fromisoformat(job["sessionDate"])]
        last_outcome: dict = {}
        for candidate in candidates:
            if should_cancel():
                raise DomainError(code="attempt_cancelled", message="the job was cancelled by the user")
            await report({"phase": "reading", "message": f"寻找最近完整交易日（{candidate.isoformat()}）",  # i18n: ignore
                          "candidate": candidate.isoformat()})
            try:
                outcome = await asyncio.wait_for(run_watch_day_async(
                    self.store, workspace_id=ws, binding_id=job["bindingId"], revision=revision,
                    session_date=candidate, recipe_id=recipe.recipe_id, recipe=recipe,
                    source=source, actor=actor, explicit_validation=True,
                    progress=report, should_cancel=should_cancel,
                    quant_provider=(self.quant_provider(ws)
                                    if getattr(recipe, "source_kind", "builtin") == "quant_signal" else None),
                ), timeout=float(os.environ.get("TALYX_RECOMMENDATION_JOB_TIMEOUT", "1800")))
            except DomainError as error:
                if error.code == "session_date_mismatch":
                    continue
                raise
            last_outcome = outcome
            if outcome.get("published"):
                if candidate.isoformat() != job.get("sessionDate"):
                    await asyncio.to_thread(self.store.update_job_day, ws, job["id"], candidate.isoformat())
                return outcome
        return last_outcome

    def _verified(self, ws: str, binding: str, revision: int, recipe: DailyWatchRecipe, outcome: dict) -> None:
        """A published replay is this recipe's technical receipt: the same code produced the same list twice
        when retried (the store refuses a different second result for the same key)."""
        self.store.record_revision_validation(ws, binding, revision, {
            "parity": "passed", "kind": "daily-watch-replay", "recipeId": recipe.recipe_id,
            "recipeDigest": recipe.digest(), "snapshotId": outcome["snapshotId"],
            "sessionDate": outcome["payload"]["sessionDate"], "mode": outcome["payload"]["mode"],
        }, actor="desk")

    def _store_now_ms(self) -> int:
        store_now = getattr(self.store, "_now", None)
        if callable(store_now):
            try:
                return int(store_now())
            except Exception:  # noqa: BLE001
                pass
        return int(_now_utc().timestamp() * 1000)

    def _launch_backfills(self) -> None:
        """Start due backfill targets as bounded background tasks, never blocking the manual job queue."""
        now_ms = self._store_now_ms()
        try:
            targets = self.store.pending_backfills(now_ms)
        except Exception:  # noqa: BLE001
            log.exception("Could not read pending backfill targets")
            return
        for target in targets:
            key = (target["workspaceId"], target["bindingId"], target["revision"], target["sessionDate"])
            existing = self._backfill_tasks.get(key)
            if existing is not None and not existing.done():
                continue
            task = asyncio.create_task(self._run_backfill_target(target, key))
            self._backfill_tasks[key] = task

            def _done(_task, _key=key):
                if self._backfill_tasks.get(_key) is _task:
                    self._backfill_tasks.pop(_key, None)

            task.add_done_callback(_done)

    async def _process_backfills(self) -> None:
        """Launch due targets and wait for them (used by tests and explicit drains)."""
        self._launch_backfills()
        tasks = list(self._backfill_tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_backfill_target(self, target: dict, key: tuple) -> None:
        async with self._backfill_semaphore:
            try:
                await self._execute_backfill_target(target)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one failed target must not stop others
                log.exception("Backfill target %s failed", key)

    async def _execute_backfill_target(self, target: dict) -> None:
        ws = target["workspaceId"]
        try:
            recipe = self.recipe(ws, target["recipeId"])
        except DomainError:
            await asyncio.to_thread(self.store.drop_backfill, ws, target["bindingId"], target["revision"],
                                    target["sessionDate"], reason="unknown_recipe")
            return
        day = date.fromisoformat(target["sessionDate"])
        now_ms = self._store_now_ms()
        now_dt = datetime.fromtimestamp(now_ms / 1000, tz=UTC).astimezone(ZoneInfo("Asia/Shanghai"))
        today = now_dt.date()
        if day > today:
            return
        source = self.source(ws)
        # Keep chasing only the most recent five trading days; older targets remain manual.
        try:
            gap_days = await source.trading_days_between(recipe.calendar_id, day, today)
        except Exception:  # noqa: BLE001
            gap_days = []
        if len(gap_days) >= 5 and day < today:
            await asyncio.to_thread(self.store.drop_backfill, ws, target["bindingId"], target["revision"],
                                    target["sessionDate"], reason="beyond_5_trading_days")
            return
        latest_job = await asyncio.to_thread(self.store.latest_forward_job, ws, target["bindingId"],
                                             target["revision"], target["sessionDate"])
        if latest_job and latest_job["state"] in {"queued", "running"}:
            return
        try:
            active_download = await self._has_related_active_download(
                source, recipe, day, missing_stocks=target.get("missingStocks") or [])
        except Exception:  # noqa: BLE001
            active_download = False
        if active_download:
            await asyncio.to_thread(
                self.store.upsert_backfill, ws, target["bindingId"], target["revision"], recipe.recipe_id,
                target["sessionDate"], missing_stocks=target.get("missingStocks") or [],
                fields=target.get("fields") or {}, next_at_ms=now_ms + POLL_SECONDS * 1000,
                last_error="行情下载仍在进行中，完成后继续核验", last_error_code="download_in_progress")
            return
        request_preview = build_fetch_requests(recipe, day, target.get("missingStocks") or [])
        download_key = content_digest(request_preview)
        if latest_job is None and download_key in (target.get("downloadKeys") or []):
            # A previous run already recorded this exact successful download but died before enqueueing the
            # verification forward job: reuse the download receipt instead of issuing the same fetch again.
            next_ms = schedule_ms(day, now_dt)
            await asyncio.to_thread(
                self.store.upsert_backfill, ws, target["bindingId"], target["revision"], recipe.recipe_id,
                target["sessionDate"], missing_stocks=target.get("missingStocks") or [],
                fields=target.get("fields") or {}, next_at_ms=next_ms, last_error=None,
                last_error_code=None, download_key=download_key)
            try:
                await asyncio.to_thread(self.store.clear_retry, ws, target["bindingId"], target["revision"],
                                        target["sessionDate"])
                await asyncio.to_thread(
                    self.store.enqueue, ws, uuid.uuid4().hex, target["bindingId"], target["revision"],
                    "forward", target["sessionDate"],
                    {"recipeId": recipe.recipe_id, "manual": True, "backfill": True})
                self.wake()
            except DomainError as error:
                if error.code not in {"job_busy", "conflict"}:
                    raise
            return
        fetch_result = await fetch_missing(source, recipe, day, target.get("missingStocks") or [])
        if fetch_result.get("ok"):
            next_ms = schedule_ms(day, now_dt)
            await asyncio.to_thread(
                self.store.upsert_backfill, ws, target["bindingId"], target["revision"], recipe.recipe_id,
                target["sessionDate"], missing_stocks=target.get("missingStocks") or [],
                fields=target.get("fields") or {}, next_at_ms=next_ms, last_error=None,
                last_error_code=None, attempts_delta=1, download_key=download_key,
                last_job_id=fetch_result.get("jobId"))
            try:
                await asyncio.to_thread(self.store.clear_retry, ws, target["bindingId"], target["revision"],
                                        target["sessionDate"])
                await asyncio.to_thread(
                    self.store.enqueue, ws, uuid.uuid4().hex, target["bindingId"], target["revision"],
                    "forward", target["sessionDate"],
                    {"recipeId": recipe.recipe_id, "manual": True, "backfill": True})
                self.wake()
            except DomainError as error:
                if error.code not in {"job_busy", "conflict"}:
                    raise
        else:
            next_ms = schedule_ms(day, now_dt)
            await asyncio.to_thread(
                self.store.upsert_backfill, ws, target["bindingId"], target["revision"], recipe.recipe_id,
                target["sessionDate"], missing_stocks=target.get("missingStocks") or [],
                fields=target.get("fields") or {}, next_at_ms=next_ms,
                last_error=fetch_result.get("message"), last_error_code=fetch_result.get("code"),
                attempts_delta=1)

    async def _discover_missed_sessions(self) -> None:
        """On restart, discover recent closed trading days an enabled strategy missed while the service was offline."""
        from .forward import _parse_moment
        now_dt = _now_utc().astimezone(ZoneInfo("Asia/Shanghai"))
        today = now_dt.date()
        for ws, binding, revision, recipe_id in await asyncio.to_thread(self.store.enabled):
            recipe = RECIPES.get(recipe_id) or self.store.get_custom_recipe(ws, recipe_id)
            if recipe is None:
                continue
            source = self.source(ws)
            reader = getattr(source, "_calendar_sessions", None) or getattr(source, "calendar", None)
            if not callable(reader):
                continue
            zone = ZoneInfo(recipe.timezone)
            now_local = _now_utc().astimezone(zone)
            try:
                cal = await reader(recipe.calendar_id, today - timedelta(days=24), today)
            except Exception:  # noqa: BLE001 - calendar unavailable: normal scheduler states handle it
                continue
            if not isinstance(cal, dict) or cal.get("evidence") != "verified":
                continue
            parsed_sessions: list[tuple[date, dict]] = []
            for row in cal.get("sessions") or []:
                if not isinstance(row, dict) or not row.get("date"):
                    continue
                try:
                    sday = date.fromisoformat(str(row["date"]))
                except ValueError:
                    continue
                moment = _parse_moment(row.get("close"), zone)
                if moment is not None and moment[0] <= now_local and sday <= today:
                    parsed_sessions.append((sday, row))
            parsed_sessions.sort(key=lambda item: item[0])
            recent = parsed_sessions[-5:]
            updated_ms = await asyncio.to_thread(self.store.binding_updated_at, ws, binding)
            since_day = None
            if updated_ms:
                since_day = datetime.fromtimestamp(updated_ms / 1000, tz=UTC).astimezone(zone).date()
            for sday, _row in reversed(recent):
                if sday == today:
                    # Today's own session (closed after 15:00) is handled by schedule()'s post-close receipt gate,
                    # never eagerly queued here before market data arrives.
                    continue
                if since_day is not None and sday < since_day:
                    continue
                day_iso = sday.isoformat()
                latest_snapshot = await asyncio.to_thread(
                    self.store.latest_watch_snapshot_on_day, ws, binding_id=binding, revision=revision,
                    market=recipe.market, channel=Channel.WATCH, mode=Mode.FORWARD, session_date=sday,
                    recipe_id=recipe.recipe_id, recipe_digest=recipe.digest())
                if latest_snapshot is not None:
                    payload = latest_snapshot.get("payload") or {}
                    if payload.get("tentative"):
                        existing = await asyncio.to_thread(
                            self.store.get_backfill, ws, binding, revision, day_iso)
                        if existing is None or existing.get("state") != "pending":
                            missing_stocks = payload.get("missingStocks") or []
                            fields: dict[str, list[str]] = {}
                            for item in missing_stocks:
                                for fname in item.get("fields") or []:
                                    fields.setdefault(fname, []).append(item.get("symbol"))
                            next_ms = due_ms_on_discovery(
                                sday, now_local,
                                attempts=(existing or {}).get("attempts", 0),
                                last_attempt_ms=(existing or {}).get("lastAttemptAtMs"))
                            await asyncio.to_thread(
                                self.store.upsert_backfill, ws, binding, revision, recipe.recipe_id, day_iso,
                                missing_stocks=missing_stocks, fields=fields, next_at_ms=next_ms,
                                last_error="重启后发现未补齐的暂定榜，继续补采", last_error_code="restart_discovered")
                    continue
                latest_job = await asyncio.to_thread(self.store.latest_forward_job, ws, binding, revision, day_iso)
                # Older sessions with a persisted retry row (for example a backoff that crossed midnight while the
                # process was restarting) recover here once due, keeping their original target day and gate semantics.
                if not await self._forward_retry_gate(ws, binding, revision, recipe, day_iso, latest_job):
                    continue
                try:
                    await asyncio.to_thread(
                        self.store.enqueue, ws, uuid.uuid4().hex, binding, revision, "forward", day_iso,
                        {"recipeId": recipe.recipe_id, "discovered": True})
                    self.wake()
                except DomainError as error:
                    if error.code not in {"job_busy", "conflict"}:
                        raise
                break

    async def _has_related_active_download(self, source, recipe: DailyWatchRecipe, day: date,
                                           missing_stocks: list[dict] | None = None) -> bool:
        from .forward import _read_download_jobs
        try:
            jobs = await _read_download_jobs(source)
        except Exception:  # noqa: BLE001
            return False
        active = {"queued", "running", "waiting"}
        missing_symbols: set[str] = set()
        missing_ids: set[str] = set()
        for item in missing_stocks or []:
            if isinstance(item, dict):
                for key in ("symbol", "code"):
                    value = item.get(key)
                    if isinstance(value, str) and value:
                        missing_symbols.add(value)
                value = item.get("instrumentId")
                if isinstance(value, str) and value:
                    missing_ids.add(value)
            elif isinstance(item, str) and item:
                missing_symbols.add(item)
        for job in jobs:
            if not isinstance(job, dict) or str(job.get("state") or "") not in active:
                continue
            request = job.get("request") or {}
            targets = request.get("targets") or []
            target_list = list(targets) if isinstance(targets, (list, tuple)) else []
            if not target_list:
                if str(job.get("market") or recipe.market) == recipe.market:
                    return True
                continue
            for target in target_list:
                if not isinstance(target, dict):
                    continue
                idx = target.get("index")
                symbol = idx.get("symbol") if isinstance(idx, dict) else (idx if isinstance(idx, str) else None)
                pool_symbols = set(pool_index_symbols(recipe.index_symbol))
                if symbol is not None and symbol in pool_symbols:
                    return True
                if isinstance(idx, dict):
                    idx_venue = idx.get("venueId") or idx.get("market")
                    if idx_venue is not None and str(idx_venue) == recipe.market:
                        # Other indices on the same serial source (e.g. 000300.SH / ALL.SH on Baostock) must wait.
                        return True
                if target.get("market") is not None and str(target.get("market")) == recipe.market:
                    return True
                inst = target.get("instrument")
                if isinstance(inst, dict):
                    inst_symbol = inst.get("symbol") or inst.get("displaySymbol")
                    inst_id = inst.get("instrumentId")
                    venue = inst.get("venueId") or inst.get("market")
                    if (isinstance(inst_symbol, str) and inst_symbol in missing_symbols) or (
                            isinstance(inst_id, str) and inst_id in missing_ids):
                        return True
                    if venue is not None and str(venue) == recipe.market:
                        # Same-market single-stock research/bar fetches share serial sources such as Baostock.
                        return True
                    if venue is None and not missing_symbols and not missing_ids \
                            and str(job.get("market") or recipe.market) == recipe.market:
                        return True
                target_symbol = target.get("symbol")
                if isinstance(target_symbol, str) and (
                        target_symbol in missing_symbols or target_symbol in pool_symbols):
                    return True
        return False

    async def _ensure_post_close_backfill(self, ws: str, binding: str, revision: int,
                                          recipe: DailyWatchRecipe, day: date, now_dt: datetime) -> None:
        """Persist the D+1 02:00 fallback target while post-close market data is still pending.

        The target carries no fake missing-stock guesses; it only guarantees the scheduled backfill wake-up if the
        evening download never arrives (including across a restart).
        """
        day_iso = day.isoformat()
        existing = await asyncio.to_thread(self.store.get_backfill, ws, binding, revision, day_iso)
        if existing is not None and existing.get("state") == "pending":
            return
        next_ms = schedule_ms(day, now_dt)
        await asyncio.to_thread(
            self.store.upsert_backfill, ws, binding, revision, recipe.recipe_id, day_iso,
            missing_stocks=[], fields={}, next_at_ms=next_ms,
            last_error=None, last_error_code=None)

    async def schedule(self) -> None:
        """Discover missed sessions, launch due backfills without blocking, then queue today's automatic runs."""
        try:
            await self._discover_missed_sessions()
        except Exception:  # noqa: BLE001 - discovery must not stop manual queue service
            log.exception("Missed-session discovery failed")
        self._launch_backfills()
        for ws, binding, revision, recipe_id in await asyncio.to_thread(self.store.enabled):
            recipe = RECIPES.get(recipe_id)
            if recipe is None:
                recipe = self.store.get_custom_recipe(ws, recipe_id)
            if recipe is None:
                continue
            try:
                today_dt = _now_utc().astimezone(ZoneInfo(recipe.timezone))
                today = _local_date(recipe.timezone).isoformat()
                from .forward import forward_ready, forward_session
                source = self.source(ws)
                target_day = date.fromisoformat(today)
                session = await forward_session(source, recipe_id, target_date=target_day, recipe=recipe)
                state = {
                    "session": session.get("status"), "sessionDate": session.get("sessionDate"),
                    "today": today, "checkedAt": today_dt.isoformat(timespec="seconds"),
                    "nextCheckAt": (today_dt + timedelta(seconds=POLL_SECONDS)).isoformat(timespec="seconds"),
                }
                self.states[f"{ws}:{binding}"] = state
                if session.get("status") != "ready" or session.get("sessionDate") != today:
                    continue
                if await asyncio.to_thread(self.store.already_ran, ws, binding, revision, today):
                    continue
                try:
                    ready_info = await forward_ready(source, recipe_id, session_date=target_day, recipe=recipe)
                    if not isinstance(ready_info, dict):
                        ready_info = {"status": "verify", "code": "invalid_response"}
                except DomainError as error:
                    if error.code == "calendar_unknown":
                        raise
                    log.warning("forward_ready failed for %s: %s", recipe_id, error.code)
                    ready_info = {"status": "verify", "code": error.code}
                except Exception as error:  # noqa: BLE001 - post-close wait must not fail the scheduler tick
                    log.exception("forward_ready failed for %s", recipe_id)
                    ready_info = {"status": "verify", "code": type(error).__name__}
                ready_status = ready_info.get("status")
                if ready_status == "waiting_market":
                    # A related market download is actively running: waiting is normal and no early forward run
                    # may create a fake block. Keep the persistent 02:00 fallback target instead.
                    state.update({"session": "waiting_market", "forwardReady": ready_status,
                                  "forwardReadyCode": ready_info.get("code")})
                    await self._ensure_post_close_backfill(ws, binding, revision, recipe, target_day, today_dt)
                    continue
                if ready_status != "ready":
                    # No qualifying post-close receipt yet. Try one normal gated forward run so a workspace whose
                    # data was already completed manually/by another channel still publishes; if it blocks, the
                    # persistent 02:00 backfill target takes over and any fresh receipt wakes it earlier.
                    state.update({"forwardReady": ready_status or "verify",
                                  "forwardReadyCode": ready_info.get("code")})
                    if not await self._forward_retry_gate(ws, binding, revision, recipe, today):
                        state["session"] = "waiting_market"
                        await self._ensure_post_close_backfill(ws, binding, revision, recipe, target_day, today_dt)
                        continue
                    try:
                        await asyncio.to_thread(self.store.enqueue, ws, uuid.uuid4().hex, binding, revision,
                                                "forward", today, {"recipeId": recipe_id, "postClose": True})
                    except DomainError as error:
                        if error.code not in {"job_busy", "conflict"}:
                            raise
                    continue
                receipt = ready_info.get("receipt") if isinstance(ready_info, dict) else None
                receipt_job_id = receipt.get("jobId") if isinstance(receipt, dict) else None
                state["forwardReady"] = "ready"
                if receipt_job_id:
                    state["receiptJobId"] = receipt_job_id
                gate_ok = await self._forward_retry_gate(ws, binding, revision, recipe, today)
                if not gate_ok and receipt_job_id:
                    consumed = await asyncio.to_thread(
                        self.store.consumed_receipt, ws, binding, revision, today)
                    retry = await asyncio.to_thread(self.store.get_retry, ws, binding, revision, today)
                    latest = await asyncio.to_thread(
                        self.store.latest_forward_job, ws, binding, revision, today)
                    in_flight = latest is not None and latest.get("state") in {"queued", "running"}
                    if consumed != receipt_job_id and retry is None and not in_flight:
                        # A fresh completed receipt wakes today's forward verification even when a pending
                        # backfill row (from legacy eager blocking) would otherwise suppress it until 02:00.
                        gate_ok = True
                if not gate_ok:
                    continue
                try:
                    await asyncio.to_thread(self.store.enqueue, ws, uuid.uuid4().hex, binding, revision,
                                            "forward", today, {"recipeId": recipe_id})
                    if receipt_job_id:
                        await asyncio.to_thread(
                            self.store.mark_receipt_consumed, ws, binding, revision, today, receipt_job_id)
                except DomainError as error:
                    if error.code not in {"job_busy", "conflict"}:
                        raise
            except DomainError as error:
                if error.code in {"calendar_unknown"}:
                    today_dt = _now_utc().astimezone(ZoneInfo(recipe.timezone))
                    self.states[f"{ws}:{binding}"] = {
                        "session": "calendar_unknown", "sessionDate": None, "today": today_dt.date().isoformat(),
                        "checkedAt": today_dt.isoformat(timespec="seconds"),
                        "nextCheckAt": (today_dt + timedelta(seconds=POLL_SECONDS)).isoformat(timespec="seconds"),
                    }
                    continue
                raise
        self._last_schedule_ms = int(datetime.now(UTC).timestamp() * 1000)

    async def run(self) -> None:
        try:
            while True:
                # Clear BEFORE claiming/scheduling so a wake() arriving during work is never lost.
                self.wakeup.clear()
                try:
                    await self.schedule()
                    processed = 0
                    while processed < 20:
                        claimed = await asyncio.to_thread(self.store.claim)
                        if claimed is None:
                            break
                        processed += 1
                        await self.execute(*claimed)
                    if processed >= 20 or processed > 0:
                        # Run the scheduler again after work so newly created backfill targets and downstream
                        # recomputations are handled promptly (and scheduling is never starved by the queue).
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - a bad poll must not stop later days
                    log.exception("Scheduler tick failed")
                if self.wakeup.is_set():
                    continue
                try:
                    await asyncio.wait_for(self.wakeup.wait(), POLL_SECONDS)
                except TimeoutError:
                    pass
        finally:
            tasks = list(self._backfill_tasks.values())
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)


def dashboard(desk: Desk, ws: str) -> dict:
    data = desk.store.dashboard(ws)
    now_local = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = _local_date("Asia/Shanghai").isoformat()
    data["today"] = today
    # Lightweight read-only default for replay forms: newest published watch snapshot date, else today.
    # Never triggers market.fetch, provider calls or a full-universe scan.
    data["suggestedReplayDate"] = desk.store.latest_watch_session_date(ws) or today
    data["now"] = now_local.isoformat(timespec="seconds")
    data["nextCheckAt"] = (now_local + timedelta(seconds=POLL_SECONDS)).isoformat(timespec="seconds")
    states = {k.split(":", 1)[1]: v for k, v in getattr(desk, "states", {}).items() if k.startswith(ws + ":")}
    data["workStates"] = states
    data["continuous"] = continuous_preflight()
    return data


def _recipe_response(store: DeskStore, ws: str, recipe: DailyWatchRecipe, *, template_id: str | None = None,
                     custom: bool | None = None) -> dict:
    meta = store.get_custom_recipe_meta(ws, recipe.recipe_id) if hasattr(store, "get_custom_recipe_meta") else None
    is_custom = (bool(meta) if custom is None else custom) and recipe.source_kind != "quant_signal"
    spec = recipe.specification()
    response = {
        **spec, **recipe.identity(),
        "bindingId": watch_config(ws, recipe).binding_id,
        "custom": is_custom,
        "templateId": (meta or {}).get("template_id") or template_id or recipe.recipe_id,
        "customVersion": (meta or {}).get("version"),
        "sourceKind": recipe.api_source_kind(custom=is_custom),
        "factor": {**spec["factor"], "turnoverLog": recipe.turnover_log, "skipBars": recipe.factor_skip_bars},
    }
    if recipe.source_kind == "quant_signal":
        response["quant"] = spec["quant"]
    return response


async def _preview_recipe(desk: Desk, ws: str, recipe: DailyWatchRecipe, requested_day: str | None) -> dict:
    from .forward import forward_session, forward_target
    source = desk.source(ws)
    if requested_day:
        try:
            day = date.fromisoformat(requested_day)
        except ValueError:
            raise DomainError(code="invalid_input", message=t("sessionDate must be YYYY-MM-DD.")) from None
        session = await forward_session(source, recipe.recipe_id, target_date=day, recipe=recipe)
    else:
        target = await forward_target(source, recipe.recipe_id, recipe=recipe)
        if target.get("status") != "ready" or not target.get("sessionDate"):
            return {"status": "blocked", "blockingCodes": [f"session_{target.get('status')}"],
                    "message": "暂无可用收盘交易日，请稍后再试。", "payload": None, "sessionDate": None}
        day = date.fromisoformat(str(target["sessionDate"]))
        session = target
    if session.get("status") != "ready":
        return {"status": "blocked", "blockingCodes": [f"session_{session.get('status')}"],
                "message": "该交易日尚未收盘或不是交易日。", "payload": None, "sessionDate": day.isoformat()}
    if getattr(recipe, "source_kind", "builtin") == "quant_signal":
        score = await desk.quant_provider(ws).score(recipe, day)
        suspension_evidence = await collect_quant_suspension_evidence(source, recipe, score, day)
        bundle, verdict, computation = await asyncio.to_thread(
            quant_evaluate, recipe, score, allow_tentative=True,
            suspension_evidence=suspension_evidence,
        )
        if not verdict.ready:
            return {"status": "blocked", "blockingCodes": list(verdict.blocking_codes),
                    "message": "；".join(str(r.get("message")) for r in verdict.blocking_reasons)[:300],
                    "missingStocks": list(verdict.missing_stocks), "sessionDate": day.isoformat(), "payload": None}
        comparison = compare_watch_snapshots(None, {
            "workspaceId": ws, "bindingId": watch_config(ws, recipe).binding_id,
            "bindingRevision": 0, "market": recipe.market, "channel": "watch", "mode": "replay",
            "validity": "historical", "outcome": computation.outcome.value, "recipeId": recipe.recipe_id,
            "recipeDigest": recipe.digest(),
        })
        observed = datetime.now(ZoneInfo(recipe.timezone)).isoformat(timespec="seconds")
        payload = build_watch_payload(
            workspace_id=ws, binding_id=watch_config(ws, recipe).binding_id, binding_revision=0,
            recipe=recipe, computation=computation, comparison=comparison, mode=Mode.REPLAY,
            observed_at=observed, input_manifest_id=None, next_backfill_at=None, realtime=False,
        )
        return {"status": "ready", "sessionDate": day.isoformat(), "payload": payload,
                "tentative": verdict.tentative, "missingStocks": list(verdict.missing_stocks),
                "completeCount": verdict.complete_count if verdict.tentative else verdict.universe_count}
    bundle = await source.collect(recipe, day)
    verdict: ReadinessVerdict = await asyncio.to_thread(
        evaluate_watch_readiness, bundle, recipe, allow_tentative=True,
    )
    if not verdict.ready:
        return {"status": "blocked", "blockingCodes": list(verdict.blocking_codes),
                "message": "；".join(str(r.get("message")) for r in verdict.blocking_reasons)[:300],
                "missingStocks": list(verdict.missing_stocks), "sessionDate": day.isoformat(), "payload": None}
    computation = await asyncio.to_thread(compute_daily_watch, bundle, recipe, readiness=verdict,
                                          allow_tentative=True)
    comparison = compare_watch_snapshots(None, {
        "workspaceId": ws, "bindingId": watch_config(ws, recipe).binding_id,
        "bindingRevision": 0, "market": recipe.market, "channel": "watch", "mode": "replay",
        "validity": "historical", "outcome": computation.outcome.value, "recipeId": recipe.recipe_id,
        "recipeDigest": recipe.digest(),
    })
    observed = datetime.now(ZoneInfo(recipe.timezone)).isoformat(timespec="seconds")
    payload = build_watch_payload(
        workspace_id=ws, binding_id=watch_config(ws, recipe).binding_id, binding_revision=0,
        recipe=recipe, computation=computation, comparison=comparison, mode=Mode.REPLAY,
        observed_at=observed, input_manifest_id=None,
        next_backfill_at=None, realtime=False,
    )
    return {"status": "ready", "sessionDate": day.isoformat(), "payload": payload,
            "tentative": verdict.tentative, "missingStocks": list(verdict.missing_stocks),
            "completeCount": verdict.complete_count if verdict.tentative else verdict.universe_count}


def routes(desk: Desk, probe=None):
    import orjson

    store = desk.store
    app = FastAPI()

    async def body(request: Request) -> dict:
        value = await request.json() if request.method in {"POST", "PUT", "PATCH"} else dict(request.query_params)
        if not isinstance(value, dict):
            raise DomainError(code="invalid_input", message=t("Expected a JSON object."))
        return value

    def send(value, status=200) -> Response:
        return Response(orjson.dumps(value), status_code=status, media_type="application/json")

    def guard(request: Request) -> str:
        ws = request.headers.get("x-talyx-workspace") or ""
        if not ws:
            raise DomainError(code="workspace_required", message=t("The terminal did not name a workspace."))
        return ws

    async def need(store_call, *args, **kwargs):
        return await asyncio.to_thread(store_call, *args, **kwargs)

    async def handle(request: Request, call):
        try:
            ws = guard(request)
            return send(await call(ws, await body(request)))
        except DomainError as error:
            return send(error_body(error), status_of(error))
        except Exception as error:  # noqa: BLE001 - routes answer a code, never a traceback or a path
            log.exception("Route %s %s failed", request.method, request.url.path)
            return send(error_body(error), 500)

    def text(value, field: str) -> str:
        if not isinstance(value, str) or not value or len(value) > 128:
            raise DomainError(code="invalid_input", message=t("{field} is required.", field=field))
        return value

    def revision_of(value) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DomainError(code="invalid_input", message=t("revision must be a non-negative integer."))
        return value

    def need_field(value, field):
        if not isinstance(value, dict) or field not in value:
            raise DomainError(code="invalid_input", message=t("{field} is required.", field=field))
        return value

    async def _quant_signals(ws: str) -> list[dict]:
        recipes = await asyncio.to_thread(store.list_custom_recipes, ws)
        bound = [r for r in recipes if r.source_kind == "quant_signal"]
        return await desk.quant_provider(ws).list_signals(bound)

    @app.get("/dashboard")
    async def get_dashboard(request: Request):
        async def read(ws, _):
            value = await need(dashboard, desk, ws)
            try:
                signals = await _quant_signals(ws)
            except Exception:  # noqa: BLE001 - Quant availability must not break the local dashboard
                signals = []
            value["quantSignals"] = signals
            by_object = {item.get("objectId"): item for item in signals if isinstance(item, dict)}
            for recipe in value.get("recipes") or []:
                quant = recipe.get("quant") if isinstance(recipe, dict) else None
                if not isinstance(quant, dict):
                    continue
                item = by_object.get(quant.get("objectId"))
                if item is None:
                    continue
                recipe["boundRecipeIds"] = list(item.get("boundRecipeIds") or [])
                recipe["boundRecipeId"] = item.get("boundRecipeId")
                recipe["hasUpdate"] = bool(
                    quant.get("version") != item.get("version")
                    or quant.get("projectDigest") != item.get("projectDigest")
                )
            return value
        return await handle(request, read)

    @app.get("/quant/signals")
    async def get_quant_signals(request: Request):
        async def read(ws, _):
            items = await _quant_signals(ws)
            return {"items": items, "total": len(items)}
        return await handle(request, read)

    @app.get("/snapshots/{snapshot_id}")
    async def get_snapshot(request: Request):
        snapshot_id = text(request.path_params["snapshot_id"], "id")

        async def read(ws, _):
            snapshot = await need(store.get_snapshot, ws, snapshot_id)
            return await asyncio.to_thread(_with_names, await _names(desk, ws, snapshot), snapshot)
        return await handle(request, read)

    @app.post("/runs")
    async def post_runs(request: Request):
        async def start(ws, data):
            recipe = await asyncio.to_thread(desk.recipe, ws, text(data.get("recipeId"), "recipeId"))
            mode = data.get("mode")
            if mode not in {"replay", "forward"}:
                raise DomainError(code="invalid_input", message=t("mode must be replay or forward."))
            request_id = text(data.get("requestId"), "requestId")
            revision = await asyncio.to_thread(ensure_watch_binding, store, ws, recipe)
            binding = watch_config(ws, recipe).binding_id
            if mode == "forward":
                if not _verified_revision(store, ws, binding, revision):
                    raise DomainError(code="revision_unverified",
                                      message=t("Run a historical replay successfully before the live daily run."))
            auto_date = bool(data.get("autoDate")) or (mode == "replay" and not data.get("sessionDate"))
            day = data.get("sessionDate")
            if mode == "forward" and not day:
                from .forward import forward_target
                try:
                    target = await forward_target(desk.source(ws), recipe.recipe_id, recipe=recipe)
                except Exception:  # noqa: BLE001 - explicit date may still be supplied next time
                    target = {"status": "calendar_unknown", "sessionDate": None}
                if target.get("status") == "ready" and target.get("sessionDate"):
                    day = target["sessionDate"]
                else:
                    raise DomainError(code=f"session_{target.get('status') or 'closed'}",
                                      message="当前不是可运行交易日或行情尚未收盘，稍后会自动检查。")
            if day:
                day = text(day, "sessionDate")
                try:
                    date.fromisoformat(day)
                except ValueError:
                    raise DomainError(code="invalid_input", message=t("sessionDate must be YYYY-MM-DD.")) from None
            else:
                day = _local_date(recipe.timezone).isoformat()
            payload_request = {"recipeId": recipe.recipe_id}
            if mode == "forward":
                payload_request["manual"] = True
            if auto_date:
                payload_request["autoDate"] = True
            if mode == "forward":
                await need(store.clear_retry, ws, binding, revision, day)
            job = await need(store.enqueue, ws, request_id, binding, revision, mode, day, payload_request)
            desk.wake()
            return job
        return await handle(request, start)

    @app.post("/runs/{job_id}/cancel")
    async def post_cancel(request: Request):
        job_id = text(request.path_params["job_id"], "id")
        async def read(ws, _):
            job = await need(store.cancel, ws, job_id)
            desk.cancel_job(job_id)
            await desk.note_cancel(ws, job)
            return job
        return await handle(request, read)

    def activation(ws: str, data: dict, binding: str, state: Activation):
        revision = revision_of(data.get("revision"))
        current = store.get_binding(ws, binding)
        if state is Activation.ENABLED:
            if not _verified_revision(store, ws, binding, revision):
                raise DomainError(code="revision_unverified",
                                  message=t("This strategy has no successful replay yet; run one first."))
            if current["activeRevision"] != revision:
                store.activate_revision(ws, binding, revision, expected_active_revision=current["activeRevision"])
        store.set_activation(ws, binding, current["currentRevision"], state)
        return _binding(store, ws, binding)

    @app.post("/bindings/{binding_id}/enable")
    async def post_enable(request: Request):
        binding = text(request.path_params["binding_id"], "id")

        async def call(ws, data):
            return await need(activation, ws, data, binding, Activation.ENABLED)
        return await handle(request, call)

    @app.post("/bindings/{binding_id}/pause")
    async def post_pause(request: Request):
        binding = text(request.path_params["binding_id"], "id")

        async def call(ws, data):
            return await need(activation, ws, data, binding, Activation.PAUSED)
        return await handle(request, call)

    @app.get("/recipes")
    async def get_recipes(request: Request):
        async def call(ws, _):
            return {"templates": await need(template_catalog),
                    "items": [_recipe_response(store, ws, r) for r in [*RECIPES.values(), *store.list_custom_recipes(ws)]]}
        return await handle(request, call)

    @app.get("/recipes/templates")
    async def get_recipe_templates(request: Request):
        async def call(_ws, _):
            return {"items": await need(template_catalog)}
        return await handle(request, call)

    @app.get("/recipes/{recipe_id}/target")
    async def get_recipe_target(request: Request):
        recipe_id = text(request.path_params["recipe_id"], "id")
        async def call(ws, _):
            recipe = await asyncio.to_thread(desk.recipe, ws, recipe_id)
            from .forward import forward_target
            target = await forward_target(desk.source(ws), recipe.recipe_id, recipe=recipe)
            return {**target, "recipeId": recipe.recipe_id, "displayDate": target.get("sessionDate")}
        return await handle(request, call)

    @app.post("/recipes")
    async def post_recipe(request: Request):
        async def call(ws, data):
            template_id = text(data.get("templateId"), "templateId")
            template = await asyncio.to_thread(desk.recipe, ws, template_id)
            recipe_id = new_custom_recipe_id()
            recipe = await need(build_custom_recipe, template_id, recipe_id=recipe_id,
                                recipe_version="1.0.0", name=data.get("name"), overrides=data.get("overrides") or {},
                                source=template)
            await need(store.save_custom_recipe, ws, recipe, template_id=template_id)
            await need(ensure_watch_binding, store, ws, recipe)
            return _recipe_response(store, ws, recipe, template_id=template_id, custom=True)
        return await handle(request, call)

    @app.post("/recipes/preview")
    async def post_recipe_preview(request: Request):
        async def call(ws, data):
            session_day = data.get("sessionDate")
            session_arg = session_day if isinstance(session_day, str) and session_day else None
            overrides = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
            raw_top_n = data.get("topN", overrides.get("topN"))
            raw_direction = data.get("direction", overrides.get("direction"))
            if data.get("quantObjectId") is not None:
                info = await desk.quant_provider(ws).read_signal(text(data.get("quantObjectId"), "quantObjectId"))
                recipe = await need(
                    build_quant_recipe, info,
                    name=data.get("name") or info.get("name"), top_n=raw_top_n, direction=raw_direction,
                )
                return await _preview_recipe(desk, ws, recipe, session_arg)
            if data.get("recipeId") and not data.get("templateId"):
                source_recipe = await asyncio.to_thread(desk.recipe, ws, text(data.get("recipeId"), "recipeId"))
                if source_recipe.source_kind == "quant_signal":
                    top_n = source_recipe.top_n if raw_top_n is None else raw_top_n
                    direction = source_recipe.rank_direction if raw_direction is None else raw_direction
                    if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= 100:
                        raise DomainError(code="invalid_input", message=t("topN must be an integer between 1 and 100."))
                    if direction not in {"asc", "desc"}:
                        raise DomainError(code="invalid_input", message=t("direction must be desc or asc."))
                    name = str(data.get("name") or source_recipe.strategy_name).strip()
                    if not name or len(name) > 80:
                        raise DomainError(code="invalid_input", message=t("Strategy name must be 1-80 characters."))
                    recipe = dataclass_replace(
                        source_recipe, strategy_name=name,
                        display_name=f"{name} · Quant 信号 ({source_recipe.recipe_id})",
                        top_n=top_n, rank_direction=direction,
                    )
                    return await _preview_recipe(desk, ws, recipe, session_arg)
            else:
                template_id = text(data.get("templateId"), "templateId")
                source_recipe = await asyncio.to_thread(desk.recipe, ws, template_id)
            recipe = await need(
                build_custom_recipe,
                data.get("templateId") or source_recipe.recipe_id,
                recipe_id=new_custom_recipe_id(), recipe_version="preview",
                name=data.get("name") or source_recipe.strategy_name,
                overrides=data.get("overrides") or {}, source=source_recipe,
            )
            return await _preview_recipe(desk, ws, recipe, session_arg)
        return await handle(request, call)

    @app.post("/recipes/from-quant")
    async def post_recipe_from_quant(request: Request):
        async def call(ws, data):
            object_id = text(data.get("quantObjectId") or data.get("objectId"), "quantObjectId")
            info = await desk.quant_provider(ws).read_signal(object_id)
            overrides = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
            raw_top_n = data.get("topN", overrides.get("topN"))
            raw_direction = data.get("direction", overrides.get("direction"))
            recipe = await need(
                build_quant_recipe, info,
                name=data.get("name") if data.get("name") is not None else info.get("name"),
                top_n=raw_top_n, direction=raw_direction,
            )
            await need(store.save_custom_recipe, ws, recipe, template_id="quant_signal")
            revision = await need(ensure_watch_binding, store, ws, recipe)
            return {
                **_recipe_response(store, ws, recipe, template_id="quant_signal", custom=False),
                "bindingRevision": revision, "hasUpdate": False,
            }
        return await handle(request, call)

    @app.post("/recipes/{recipe_id}/sync-quant")
    async def post_recipe_sync_quant(request: Request):
        recipe_id = text(request.path_params["recipe_id"], "id")

        async def call(ws, _data):
            existing = await need(store.get_custom_recipe, ws, recipe_id)
            if existing is None:
                raise DomainError(code="not_found", message=t("Custom strategy not found or is read-only."),
                                  details={"recipeId": recipe_id})
            if existing.source_kind != "quant_signal" or not existing.quant_object_id:
                raise DomainError(code="invalid_input", message=t("Only a Quant signal strategy can sync a new Quant version."))
            info = await desk.quant_provider(ws).read_signal(existing.quant_object_id)
            recipe = await need(sync_quant_recipe, existing, info)
            await need(store.save_custom_recipe, ws, recipe, template_id="quant_signal")
            binding_id = watch_config(ws, recipe).binding_id
            before = await need(store.get_binding, ws, binding_id) if any(
                b["bindingId"] == binding_id for b in store.list_bindings(ws)) else None
            revision = await need(ensure_watch_binding, store, ws, recipe)
            return {
                **_recipe_response(store, ws, recipe, template_id="quant_signal", custom=False),
                "bindingRevision": revision,
                "previousRevision": before["currentRevision"] if before else None,
                "hasUpdate": False,
            }
        return await handle(request, call)

    @app.put("/recipes/{recipe_id}")
    @app.post("/recipes/{recipe_id}")
    async def put_recipe(request: Request):
        recipe_id = text(request.path_params["recipe_id"], "id")
        async def call(ws, data):
            existing = await need(store.get_custom_recipe, ws, recipe_id)
            if existing is None:
                raise DomainError(code="not_found", message=t("Custom strategy not found or is read-only."),
                                  details={"recipeId": recipe_id})
            if existing.source_kind == "quant_signal":
                supplied = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
                unknown = set(supplied) - {"topN", "direction"}
                if unknown:
                    raise DomainError(
                        code="invalid_input",
                        message=t("Quant signal strategies only update name, topN and direction; use sync-quant to update the Quant version."),
                        details={"fields": sorted(unknown)},
                    )
                recipe = await need(
                    reconfigure_quant_recipe, existing,
                    name=data.get("name") if data.get("name") is not None else existing.strategy_name,
                    top_n=supplied.get("topN", data.get("topN", existing.top_n)),
                    direction=supplied.get("direction", data.get("direction", existing.rank_direction)),
                    recipe_version=next_custom_version(existing.recipe_version),
                )
                await need(store.save_custom_recipe, ws, recipe, template_id="quant_signal")
                revision = await need(ensure_watch_binding, store, ws, recipe)
                return {
                    **_recipe_response(store, ws, recipe, template_id="quant_signal", custom=False),
                    "bindingRevision": revision,
                }
            overrides = {
                "indexSymbol": existing.index_symbol,
                "lookbackWindow": existing.lookback_window,
                "topN": existing.top_n,
            }
            if existing.factor_kind == "momentum_skip":
                overrides["skipBars"] = existing.factor_skip_bars
            if existing.turnover_window is not None:
                overrides["turnoverWindow"] = existing.turnover_window
            supplied = data.get("overrides") or {}
            if not isinstance(supplied, dict):
                raise DomainError(code="invalid_input", message="overrides must be an object")
            overrides.update(supplied)
            new_version = next_custom_version(existing.recipe_version)
            recipe = await need(build_custom_recipe, existing.recipe_id, recipe_id=existing.recipe_id,
                                recipe_version=new_version,
                                name=data.get("name") or existing.strategy_name,
                                overrides=overrides, source=existing)
            meta = await need(store.get_custom_recipe_meta, ws, recipe_id)
            await need(store.save_custom_recipe, ws, recipe, template_id=(meta or {}).get("template_id"))
            revision = await need(ensure_watch_binding, store, ws, recipe)
            return {**_recipe_response(store, ws, recipe, template_id=(meta or {}).get("template_id"), custom=True),
                    "bindingRevision": revision}
        return await handle(request, call)

    @app.post("/recipes/{recipe_id}/copy")
    async def post_recipe_copy(request: Request):
        recipe_id = text(request.path_params["recipe_id"], "id")
        async def call(ws, data):
            source_recipe = await asyncio.to_thread(desk.recipe, ws, recipe_id)
            if source_recipe.source_kind == "quant_signal":
                supplied = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
                unknown = set(supplied) - {"topN", "direction"}
                if unknown:
                    raise DomainError(
                        code="invalid_input",
                        message=t("Quant signal strategies only update name, topN and direction; use sync-quant to update the Quant version."),
                        details={"fields": sorted(unknown)},
                    )
                recipe = await need(
                    reconfigure_quant_recipe, source_recipe,
                    name=data.get("name") or f"{source_recipe.strategy_name} 副本",
                    top_n=supplied.get("topN", data.get("topN", source_recipe.top_n)),
                    direction=supplied.get("direction", data.get("direction", source_recipe.rank_direction)),
                    recipe_id=new_quant_recipe_id(), recipe_version="1.0.0",
                )
                await need(store.save_custom_recipe, ws, recipe, template_id="quant_signal")
                revision = await need(ensure_watch_binding, store, ws, recipe)
                return {
                    **_recipe_response(store, ws, recipe, template_id="quant_signal", custom=False),
                    "bindingRevision": revision,
                }
            overrides = {
                "indexSymbol": source_recipe.index_symbol,
                "lookbackWindow": source_recipe.lookback_window,
                "topN": source_recipe.top_n,
            }
            if source_recipe.factor_kind == "momentum_skip":
                overrides["skipBars"] = source_recipe.factor_skip_bars
            if source_recipe.turnover_window is not None:
                overrides["turnoverWindow"] = source_recipe.turnover_window
            overrides.update(data.get("overrides") or {})
            new_id = new_custom_recipe_id()
            name = data.get("name") or f"{source_recipe.strategy_name} 副本"
            recipe = await need(build_custom_recipe, source_recipe.recipe_id, recipe_id=new_id,
                                recipe_version="1.0.0", name=name, overrides=overrides, source=source_recipe)
            template_id = recipe_id if recipe_id in RECIPES else (
                (await need(store.get_custom_recipe_meta, ws, recipe_id) or {}).get("template_id") or recipe_id)
            await need(store.save_custom_recipe, ws, recipe, template_id=template_id)
            await need(ensure_watch_binding, store, ws, recipe)
            return _recipe_response(store, ws, recipe, template_id=template_id, custom=True)
        return await handle(request, call)

    @app.get("/sources")
    async def get_sources(request: Request):
        async def call(ws, _):
            from .catalog import list_completed_runs
            return {"items": await list_completed_runs(desk.ctx, ws)}
        return await handle(request, call)

    @app.post("/inspect")
    async def post_inspect(request: Request):
        async def call(ws, data):
            from .catalog import preflight_history
            return await preflight_history(desk.ctx, ws, text(data.get("objectId"), "objectId"),
                                           text(data.get("runId"), "runId"))
        return await handle(request, call)

    @app.post("/import")
    async def post_import(request: Request):
        async def call(ws, data):
            object_id, run_id = text(data.get("objectId"), "objectId"), text(data.get("runId"), "runId")
            binding = str(uuid.uuid5(uuid.NAMESPACE_URL, f"talyx:history:{ws}:{object_id}:{run_id}"))
            if any(b["bindingId"] == binding for b in store.list_bindings(ws)):
                raise DomainError(code="conflict", message=t("This backtest is already imported."))
            job = await need(store.enqueue, ws, text(data.get("requestId"), "requestId"), binding, 0, "import",
                             _local_date("Asia/Shanghai").isoformat(), {"objectId": object_id, "runId": run_id})
            desk.wake()
            return job
        return await handle(request, call)

    @app.post("/notifications")
    async def post_notifications(request: Request):
        async def call(ws, data):
            if not isinstance(data.get("enabled"), bool):
                raise DomainError(code="invalid_input", message=t("enabled must be true or false."))
            return await need(store.preferences, ws, data["enabled"])
        return await handle(request, call)

    @app.get("/resonance")
    async def get_resonance(request: Request):
        async def call(ws, data):
            return await need(resonance, store, ws, session_date=text(data.get("sessionDate"), "sessionDate"),
                        **_research_filters(data))
        return await handle(request, call)

    @app.get("/instruments/{instrument_id}/history")
    async def get_instrument(request: Request):
        instrument_id = text(request.path_params["instrument_id"], "id")

        async def call(ws, data):
            filters = _research_filters(data)
            return await need(instrument_history, store, ws, instrument_id=instrument_id,
                        date_from=text(data.get("dateFrom"), "dateFrom"),
                        date_to=text(data.get("dateTo"), "dateTo"), **filters)
        return await handle(request, call)

    if probe is not None:  # the isolated diagnostic probe, registered only when its environment flag is set
        app.post("/probe/quant")(probe)
    return app


async def _names(desk: Desk, ws: str, snapshot: dict) -> dict[str, str]:
    """Display names for a recorded strategy's instruments, read from Market's identity records. The stored
    snapshot is never rewritten: the frozen run carried engine ids, the panel shows the stock's name."""
    payload = snapshot.get("payload") or {}
    if payload.get("channel") not in {"decision", "simulation"}:
        return {}
    ids = list(dict.fromkeys([row["instrumentId"] for key in ("targets", "ranking") for row in payload.get(key) or []
                              if row.get("instrumentId") and not row.get("name")]))[:500]
    names: dict[str, str] = {}
    for first in range(0, len(ids), 200):
        page = await desk.source(ws).client.instruments_get({"symbols": ids[first:first + 200], "limit": 200}, workspace=ws)
        for item in page.get("items") or []:
            if item.get("status") in {"found", "redirect"} and item.get("instrument"):
                names[item["instrument"]["instrumentId"]] = item["instrument"].get("name") or ""
    return names


def _with_names(names: dict[str, str], snapshot: dict) -> dict:
    payload = dict(snapshot.get("payload") or {})
    symbols = {row["instrumentId"]: row["symbol"] for row in payload.get("ranking") or [] if row.get("symbol")}
    for key in ("targets", "ranking"):
        if payload.get(key):
            payload[key] = [{**row, "name": row.get("name") or names.get(row.get("instrumentId")) or None,
                             "symbol": row.get("symbol") or symbols.get(row.get("instrumentId"))} for row in payload[key]]
    return {**snapshot, "payload": payload}


def _research_filters(data: dict) -> dict:
    mode = data.get("mode") or "forward"
    if mode not in {"forward", "replay"}:
        raise DomainError(code="invalid_input", message=t("mode must be forward or replay."))
    return {"market": data.get("market") or "CN", "channel": data.get("channel") or "watch", "mode": mode}


def _verified_revision(store: DeskStore, ws: str, binding: str, revision: int) -> bool:
    row = store.get_revision_config(ws, binding, revision)
    return bool(row["verifiedAtMs"] and (row["validation"] or {}).get("parity") == "passed")


def _binding(store: DeskStore, ws: str, binding: str) -> dict:
    current = store.get_binding(ws, binding)
    config = current["activeConfig"] or current["latestConfig"]
    return {"bindingId": binding, "activation": current["activation"],
            "currentRevision": current["currentRevision"], "activeRevision": current["activeRevision"],
            "baselineRunId": config["baselineRunId"], "recipeId": config.get("rollingPolicy")}
