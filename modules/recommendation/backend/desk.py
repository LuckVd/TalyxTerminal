"""Terminal jobs: what the panel starts, what runs after close, and the private routes serving both.

One queue, one runner. A job only reads public providers and commits into this module's own store. The
scheduler polls the exchange calendar and the market's own completion records; it never collects data.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, Response
from talyx_sdk.i18n import t

from .continuous import continuous_preflight
from .desk_store import DeskStore, watch_config
from .domain import Activation, DomainError
from .insights import instrument_history, resonance
from .recipes import RECIPES, DailyWatchRecipe, get_recipe
from .watch import run_watch_day_async

log = logging.getLogger("talyx.recommendation.desk")
POLL_SECONDS = 120
_STATUS = {"conflict": 409, "stale_revision": 409, "job_busy": 409, "not_cancellable": 409,
           "lease_busy": 409, "not_found": 404, "unsupported_run": 409, "job_state_terminal": 409,
           "revision_unverified": 409, "revision_not_active": 409, "no_active_revision": 409,
           "binding_not_enabled": 409, "binding_paused": 409, "channel_not_enabled": 409}


def _local_date(timezone: str) -> date:
    return datetime.now(ZoneInfo(timezone)).date()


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
    out = {"snapshotId": result.get("snapshotId"), "reused": bool(result.get("reused")),
           "blockingCodes": list(result.get("blockingCodes") or []), "missingSymbols": missing[:30],
           "outcome": payload.get("outcome"), "sessionDate": payload.get("sessionDate") or result.get("sessionDate")}
    message = _blocking_message(result)
    if message:
        out["message"] = message
    return out


class Desk:
    def __init__(self, ctx, store: DeskStore):
        self.ctx, self.store = ctx, store
        self.sources: dict[str, object] = {}
        self.wakeup = asyncio.Event()

    def wake(self) -> None:
        """A job the panel just queued runs at once instead of at the next poll."""
        self.wakeup.set()

    def source(self, ws: str):
        from .providers.market_watch import MarketWatchSource
        if ws not in self.sources:
            self.sources[ws] = MarketWatchSource(self.ctx, workspace=ws)
        return self.sources[ws]

    async def execute(self, ws: str, job: dict, request: dict) -> None:
        job_id, actor = job["id"], f"desk:{job['id']}"
        try:
            if job["mode"] == "import":
                from .catalog import import_history
                outcome = await import_history(self.ctx, self.store, ws, request["objectId"], request["runId"])
                result = {"bindingId": outcome.get("bindingId"), "decisionCount": outcome.get("decisionCount"),
                          "simulationCount": outcome.get("simulationCount")}
                state, stage = "succeeded", "imported"
            else:
                recipe = get_recipe(request["recipeId"])
                revision = job["revision"] or await asyncio.to_thread(ensure_watch_binding, self.store, ws, recipe)
                if job["mode"] == "forward":
                    from .forward import run_forward_watch
                    outcome = await run_forward_watch(
                        self.store, workspace_id=ws, binding_id=job["bindingId"], revision=revision,
                        recipe_id=recipe.recipe_id, source=self.source(ws), actor=actor)
                else:
                    outcome = await run_watch_day_async(
                        self.store, workspace_id=ws, binding_id=job["bindingId"], revision=revision,
                        session_date=date.fromisoformat(job["sessionDate"]), recipe_id=recipe.recipe_id,
                        source=self.source(ws), actor=actor, explicit_validation=True)
                result = summary(outcome)
                if outcome.get("published"):
                    state, stage = "succeeded", "published"
                    if job["mode"] == "replay":
                        await asyncio.to_thread(self._verified, ws, job["bindingId"], revision, recipe, outcome)
                else:
                    state, stage = "blocked", "readiness"
        except DomainError as error:
            result, state, stage = {"errorCode": error.code, "message": error.message}, "failed", "error"
            if error.code == "attempt_cancelled":
                return  # the user's cancel already ended this job
        except Exception as error:  # noqa: BLE001 - the job records a stable code, never a traceback
            log.exception("Job %s failed", job_id)
            result, state, stage = {"errorCode": type(error).__name__}, "failed", "error"
        await asyncio.to_thread(self.store.finish, ws, job_id, state, stage, result)

    def _verified(self, ws: str, binding: str, revision: int, recipe: DailyWatchRecipe, outcome: dict) -> None:
        """A published replay is this recipe's technical receipt: the same code produced the same list twice
        when retried (the store refuses a different second result for the same key)."""
        self.store.record_revision_validation(ws, binding, revision, {
            "parity": "passed", "kind": "daily-watch-replay", "recipeId": recipe.recipe_id,
            "recipeDigest": recipe.digest(), "snapshotId": outcome["snapshotId"],
            "sessionDate": outcome["payload"]["sessionDate"], "mode": outcome["payload"]["mode"],
        }, actor="desk")

    async def schedule(self) -> None:
        """After close, once the market's own record shows today's batch complete, queue one forward run per
        enabled strategy. The job table is the watermark: a day runs once, whatever order polls arrive in."""
        for ws, binding, revision, recipe_id in await asyncio.to_thread(self.store.enabled):
            recipe = RECIPES.get(recipe_id)
            if recipe is None:
                continue
            today = _local_date(recipe.timezone).isoformat()
            if await asyncio.to_thread(self.store.already_ran, ws, binding, revision, today):
                continue
            from .forward import forward_ready, forward_session
            session = await forward_session(self.source(ws), recipe_id)
            if session.get("status") != "ready" or session.get("sessionDate") != today:
                continue
            ready = await forward_ready(self.source(ws), recipe_id)
            if ready.get("status") != "ready":
                continue
            try:
                await asyncio.to_thread(self.store.enqueue, ws, uuid.uuid4().hex, binding, revision, "forward",
                                        today, {"recipeId": recipe_id})
            except DomainError as error:
                if error.code != "job_busy":
                    raise

    async def run(self) -> None:
        while True:
            try:
                while True:
                    claimed = await asyncio.to_thread(self.store.claim)
                    if claimed is None:
                        break
                    await self.execute(*claimed)
                await self.schedule()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a bad poll must not stop later days
                log.exception("Scheduler tick failed")
            self.wakeup.clear()
            try:
                await asyncio.wait_for(self.wakeup.wait(), POLL_SECONDS)
            except TimeoutError:
                pass


def dashboard(desk: Desk, ws: str) -> dict:
    data = desk.store.dashboard(ws)
    today = _local_date("Asia/Shanghai").isoformat()
    data["today"] = today
    # Lightweight read-only default for replay forms: newest published watch snapshot date, else today.
    # Never triggers market.fetch, provider calls or a full-universe scan.
    data["suggestedReplayDate"] = desk.store.latest_watch_session_date(ws) or today
    data["now"] = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    data["continuous"] = continuous_preflight()
    return data


def routes(desk: Desk, probe=None):
    import orjson

    store = desk.store
    app = FastAPI()

    async def body(request: Request) -> dict:
        value = await request.json() if request.method == "POST" else dict(request.query_params)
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

    @app.get("/dashboard")
    async def get_dashboard(request: Request):
        async def read(ws, _):
            return await need(dashboard, desk, ws)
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
            recipe = get_recipe(text(data.get("recipeId"), "recipeId"))
            mode = data.get("mode")
            if mode not in {"replay", "forward"}:
                raise DomainError(code="invalid_input", message=t("mode must be replay or forward."))
            request_id = text(data.get("requestId"), "requestId")
            revision = await asyncio.to_thread(ensure_watch_binding, store, ws, recipe)
            binding = watch_config(ws, recipe).binding_id
            if mode == "forward":
                current = store.get_binding(ws, binding)
                if current["activeRevision"] is None or not _verified_revision(store, ws, binding, revision):
                    raise DomainError(code="revision_unverified",
                                      message=t("Run a historical replay successfully before the live daily run."))
            day = data.get("sessionDate")
            day = text(day, "sessionDate") if mode == "replay" and day else _local_date(recipe.timezone).isoformat()
            try:
                date.fromisoformat(day)
            except ValueError:
                raise DomainError(code="invalid_input", message=t("sessionDate must be YYYY-MM-DD.")) from None
            job = await need(store.enqueue, ws, request_id, binding, revision, mode, day, {"recipeId": recipe.recipe_id})
            desk.wake()
            return job
        return await handle(request, start)

    @app.post("/runs/{job_id}/cancel")
    async def post_cancel(request: Request):
        job_id = text(request.path_params["job_id"], "id")
        async def read(ws, _):
            return await need(store.cancel, ws, job_id)
        return await handle(request, read)

    def activation(ws: str, data: dict, binding: str, state: Activation):
        revision = revision_of(data.get("revision"))
        current = store.get_binding(ws, binding)
        if state is Activation.ENABLED:
            if not _verified_revision(store, ws, binding, revision):
                raise DomainError(code="revision_unverified",
                                  message=t("This strategy has no successful replay yet; run one first."))
            if current["activeRevision"] is None:
                store.activate_revision(ws, binding, revision, expected_active_revision=None)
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
    found = store.get_binding(ws, binding)
    row = store.get_revision_config(ws, binding, revision)
    return bool(row["verifiedAtMs"] and (row["validation"] or {}).get("parity") == "passed"
                and (found["activeRevision"] in {None, revision}))


def _binding(store: DeskStore, ws: str, binding: str) -> dict:
    current = store.get_binding(ws, binding)
    config = current["activeConfig"] or current["latestConfig"]
    return {"bindingId": binding, "activation": current["activation"],
            "currentRevision": current["currentRevision"], "activeRevision": current["activeRevision"],
            "baselineRunId": config["baselineRunId"], "recipeId": config.get("rollingPolicy")}
