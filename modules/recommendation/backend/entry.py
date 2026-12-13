"""Recommendation's declarations: the module, its lifecycle, and the gated M2-A evidence probe route.

M1 was a skeleton on purpose. The store opens only in this module's own data directory, only when the module
process starts; a binding exists only after an explicit act, and every binding is born disabled. Starting the
module runs a migration and nothing else — no Quant call, no research computation, no market read.

The M2-A/M2-A.1 probe route (``POST /probe/quant``) is a *diagnostic*: it drives Quant's generated public client
through declared read actions and consumes only the material references the contract returned (see
providers/quant_probe.py and providers/evidence.py). It is **not registered by default** (M2-A.1 problem H): the
module's normal start exposes no probe route at all, and the route exists only when the explicit isolated-diagnostic
flag ``TALYX_RECOMMENDATION_PROBE=1`` is set in the module's environment — the flag an isolated integration test
sets, never a production default. The route trusts only the Host-stamped workspace header (the Host re-stamps it
from the open window's session; a caller-chosen workspace id is refused at the Host), validates its input —
including a strict ``mode`` whitelist (M2-A.2 problem G: unknown modes are refused, never reinterpreted) — and
answers errors with a stable code and a safe message: no traceback, no machine paths, no cross-workspace detail,
and never a caller-supplied file path. With an ``objectId`` the workspace-ownership proof runs *before* any
material read; a failed proof stops the answer at the ownership stage.

Lifecycle (M1.1): migration runs on a worker thread via ``asyncio.to_thread`` — SQLite never runs on the event loop
thread — and a failed start closes the store again so the process exits without a dangling handle. The module
process itself ends when the Host closes the connection (the SDK exits with ``os._exit`` and runs no cleanup), which
is safe for this store: WAL keeps the on-disk state consistent across such exits. ``store.close()`` exists for
graceful paths (tests, embedded use) and the store is a context manager.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from talyx_sdk.declare import Module
from talyx_sdk.process import Context

from .desk import Desk
from .desk import routes as routes_desk
from .desk_store import DeskStore
from .providers.quant_probe import OwnershipRefused

module = Module("recommendation")

store: DeskStore | None = None
desk: Desk | None = None

PROBE_FLAG = "TALYX_RECOMMENDATION_PROBE"  # set only by an isolated diagnostic environment; default is off
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PROBE_MODES = ("evidence", "verify")  # the mode whitelist: anything else is refused, never silently reinterpreted


def _mode_of(mode, expectations) -> tuple[str, str | None]:
    """Resolve the probe mode: an explicit ``mode`` must be whitelisted (M2-A.2 problem G — the previous code
    fell through unknown modes into the default sweep); without one, expectations imply ``verify``."""
    if mode is not None and mode not in PROBE_MODES:
        return "evidence", "invalid_mode"
    if mode == "verify" or (mode is None and expectations is not None):
        return "verify", None
    return "evidence", None


@module.on_start
async def start(ctx: Context) -> None:
    """Open this module's store in its own data domain; the schema migrates before anything else can touch it.
    The scheduler then polls the calendar and the market's completion records; it collects nothing itself."""
    global store, desk
    directories = await ctx.platform.storage()
    candidate = DeskStore(Path(directories["dataDir"]) / "recommendation.sqlite3")
    try:
        await asyncio.to_thread(candidate.open_desk)
    except BaseException:
        await asyncio.to_thread(candidate.close)
        raise
    store = candidate
    desk = Desk(ctx, candidate)
    asyncio.get_running_loop().create_task(desk.run())


def _safe_error(stage: str, error: Exception) -> dict:
    """A stable error code plus, when the error type carries one, its own controlled message. Raw exception text is
    never echoed: pyarrow or OS errors embed machine paths, and a diagnostic must not leak them (M2-A.1 H)."""
    code = getattr(error, "code", None) or type(error).__name__
    answer: dict = {"error": {"code": str(code), "stage": stage}}
    message = getattr(error, "message", None)
    if isinstance(message, str) and message:
        answer["error"]["message"] = message
    return answer


@module.private_routes
def routes(ctx: Context):
    """The panel's routes, plus the gated diagnostic probe only when ``TALYX_RECOMMENDATION_PROBE=1``."""
    import orjson
    from fastapi import Request, Response

    from .providers.quant_probe import QuantProbe

    gated = os.environ.get(PROBE_FLAG) == "1"  # the gate: registration itself is the off switch

    async def probe_quant(request: Request) -> Response:
        workspace = request.headers.get("x-talyx-workspace") or ""  # stamped by the Host, not caller-chosen
        if not workspace:
            return Response(orjson.dumps({"error": {"code": "workspace_required", "stage": "gate"}}),
                            media_type="application/json")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return Response(orjson.dumps({"error": {"code": "invalid_input", "stage": "gate"}}),
                            media_type="application/json")
        run_id = body.get("runId")
        if not isinstance(run_id, str) or not _SAFE_ID.match(run_id):
            return Response(orjson.dumps({"error": {"code": "invalid_input", "stage": "gate",
                                                    "field": "runId"}}), media_type="application/json")
        object_id = body.get("objectId")
        if object_id is not None and (not isinstance(object_id, str) or not _SAFE_ID.match(object_id)):
            return Response(orjson.dumps({"error": {"code": "invalid_input", "stage": "gate",
                                                    "field": "objectId"}}), media_type="application/json")
        library_version = body.get("libraryVersion")
        if library_version is not None and (not isinstance(library_version, str)
                                            or not _SAFE_ID.match(library_version)):
            return Response(orjson.dumps({"error": {"code": "invalid_input", "stage": "gate",
                                                    "field": "libraryVersion"}}), media_type="application/json")
        expectations = body.get("expectations")
        if expectations is not None and not isinstance(expectations, (dict, str)):
            return Response(orjson.dumps({"error": {"code": "invalid_input", "stage": "gate",
                                                    "field": "expectations"}}), media_type="application/json")
        mode, mode_problem = _mode_of(body.get("mode"), expectations)
        if mode_problem is not None:
            return Response(orjson.dumps({"error": {"code": mode_problem, "stage": "gate",
                                                    "field": "mode",
                                                    "allowed": list(PROBE_MODES)}}),
                            media_type="application/json")
        probe = QuantProbe(ctx, workspace=workspace)
        try:
            if mode == "verify":
                answer = {"verification": await probe.verify(run_id, expectations=expectations,
                                                             object_id=object_id)}
            else:
                answer = await probe.evidence(run_id, library_version=library_version, object_id=object_id)
        except OwnershipRefused as refusal:
            # the formal consumption path stops before any material read: no references, no digests, and no
            # detail about the workspace the run actually lives in
            answer = {"error": {"code": refusal.code, "stage": "ownership"}, "ownership": refusal.ownership}
        except Exception as error:  # noqa: BLE001 - the diagnostic reports a stable code, never a traceback
            answer = _safe_error("probe", error)
        answer["workspace"] = workspace  # the trusted, Host-stamped caller context of this answer
        return Response(orjson.dumps(answer), media_type="application/json")

    probe_quant.__annotations__ = {"request": Request}
    return routes_desk(desk, probe_quant if gated else None)
