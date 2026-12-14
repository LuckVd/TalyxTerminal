"""The terminal's own queue: one job per binding, honest cancellation, and recovery after a restart."""
from __future__ import annotations

import json
from datetime import date

import pytest

from modules.recommendation.backend.desk import ensure_watch_binding
from modules.recommendation.backend.desk_store import DeskStore, watch_config
from modules.recommendation.backend.domain import Activation, Channel, DomainError, Mode
from modules.recommendation.backend.recipes import LOWVOL_DAILY_V1

WS = "ws-desk"


def opened(path) -> DeskStore:
    store = DeskStore(path)
    store.open_desk()
    return store


def code(error) -> str:
    return getattr(error, "code", type(error).__name__)


def test_queue_is_idempotent_and_serial_per_binding(tmp_path):
    store = opened(tmp_path / "desk.sqlite3")
    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    request = {"recipeId": LOWVOL_DAILY_V1.recipe_id}
    first = store.enqueue(WS, "job-1", binding, 1, "replay", "2026-12-10", request)
    assert first["state"] == "queued" and first["cancellable"]
    assert store.enqueue(WS, "job-1", binding, 1, "replay", "2026-12-10", request)["id"] == "job-1"
    with pytest.raises(DomainError) as same_key:
        store.enqueue(WS, "job-1", binding, 1, "replay", "2026-12-11", request)
    assert code(same_key.value) == "conflict"
    with pytest.raises(DomainError) as second:
        store.enqueue(WS, "job-2", binding, 1, "forward", "2026-12-11", request)
    assert code(second.value) == "job_busy"
    assert store.claim()[1]["stage"] == "reading"
    assert store.claim() is None
    store.cancel(WS, "job-1")
    assert store.job(WS, "job-1")["state"] == "cancelled"
    assert store.enqueue(WS, "job-2", binding, 1, "forward", "2026-12-11", request)["state"] == "queued"


def test_publishing_jobs_cannot_be_cancelled(tmp_path):
    store = opened(tmp_path / "desk.sqlite3")
    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    store.enqueue(WS, "job-1", binding, 1, "replay", "2026-12-10", {})
    store.claim()
    ensure_watch_binding(store, WS, LOWVOL_DAILY_V1)
    day = date(2026, 12, 10)
    slot = store.ensure_slot(WS, binding, 1, "CN", day, Channel.WATCH, Mode.REPLAY)
    # The lease is the point of no return: the panel's cancel is refused once a publication may exist.
    with pytest.raises(DomainError) as refused:
        store.acquire_lease(WS, slot, "desk:job-1", 60_000)
    assert code(refused.value) == "binding_not_enabled"  # the fresh binding is disabled on purpose
    assert store.job(WS, "job-1")["stage"] == "reading"  # a refused lease leaves the job cancellable
    store.record_revision_validation(WS, binding, 1, {"parity": "passed"})
    store.activate_revision(WS, binding, 1, expected_active_revision=None)
    store.set_activation(WS, binding, 1, Activation.ENABLED)
    store.acquire_lease(WS, slot, "desk:job-1", 60_000)
    assert store.job(WS, "job-1")["stage"] == "publishing"
    assert not store.job(WS, "job-1")["cancellable"]
    with pytest.raises(DomainError) as late:
        store.cancel(WS, "job-1")
    assert code(late.value) == "not_cancellable"
    # A cancelled job never takes a lease, so nothing of it reaches the store.
    store.release_lease(WS, slot, 1)
    store.finish(WS, "job-1", "succeeded", "published", {"snapshotId": "s-1"})
    store.enqueue(WS, "job-2", binding, 1, "replay", "2026-12-11", {})
    store.claim()
    store.cancel(WS, "job-2")
    other = store.ensure_slot(WS, binding, 1, "CN", date(2026, 12, 11), Channel.WATCH, Mode.REPLAY)
    with pytest.raises(DomainError) as gone:
        store.acquire_lease(WS, other, "desk:job-2", 60_000)
    assert code(gone.value) == "attempt_cancelled"


def test_restart_reconciles_by_receipt_never_by_guess(tmp_path):
    path = tmp_path / "desk.sqlite3"
    store = opened(path)
    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    ensure_watch_binding(store, WS, LOWVOL_DAILY_V1)
    store.enqueue(WS, "published", binding, 1, "forward", "2026-12-10", {})
    history_binding = "00000000-0000-0000-0000-000000000001"
    store.enqueue(WS, "interrupted", history_binding, 1, "import", "2026-12-10", {})
    for _ in ("published", "interrupted"):
        store.claim()
    # Simulate a committed publication whose process died before the job row was updated.
    owner = "desk:published"
    store.audit_event(WS, "watch_revisions_audit", {"snapshotId": "snap-1", "reused": False}, actor=owner)
    store.audit_event(WS, "other", {"x": 1}, actor="desk:interrupted")
    # Hold the slot under both owners as a crashed worker would.
    day = date(2026, 12, 10)
    slot = store.ensure_slot(WS, binding, 1, "CN", day, Channel.WATCH, Mode.FORWARD)
    with store._tx() as tx:
        tx.execute("UPDATE day_slots SET lease_owner=?, lease_token=7 WHERE slot_id=?", (owner, slot))
    store.close()

    again = opened(path)
    jobs = {job["id"]: job for job in again.dashboard(WS)["jobs"]}
    assert jobs["published"]["state"] == "succeeded"
    assert jobs["published"]["result"] == {"snapshotId": "snap-1", "reused": False}
    assert jobs["interrupted"]["state"] == "blocked"
    assert jobs["interrupted"]["result"] == {"blockingCodes": ["interrupted"]}
    with again._lock:
        row = again._conn().execute("SELECT lease_owner, lease_token FROM day_slots WHERE slot_id=?",
                                    (slot,)).fetchone()
    assert row["lease_owner"] is None and row["lease_token"] == 8
    # The watermark: a day that ran is not run again, a day that was interrupted may be.
    assert again.already_ran(WS, binding, 1, "2026-12-10") is True
    assert again.already_ran(WS, binding, 1, "2026-12-11") is False


def test_already_ran_watermark_covers_blocked_and_failed_but_not_cancelled(tmp_path):
    """A forward day that ended ``blocked`` or ``failed`` must NOT be re-queued every scheduler tick; only a
    cancelled attempt leaves the day open for a rerun (§3 one-run-per-day watermark)."""
    store = opened(tmp_path / "desk.sqlite3")
    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    request = {"recipeId": LOWVOL_DAILY_V1.recipe_id}

    # blocked forward run on 2026-12-14 -> watermark set, while manual POST /runs enqueue still works
    store.enqueue(WS, "f-blocked", binding, 1, "forward", "2026-12-14", request)
    assert store.already_ran(WS, binding, 1, "2026-12-14") is True  # in-flight counts as ran
    store.claim()
    store.finish(WS, "f-blocked", "blocked", "readiness", {"blockingCodes": ["coverage_unexplained"]})
    assert store.already_ran(WS, binding, 1, "2026-12-14") is True
    manual = store.enqueue(WS, "f-manual", binding, 1, "forward", "2026-12-14", request)
    assert manual["state"] == "queued"
    store.cancel(WS, "f-manual")

    # failed forward run on 2026-12-15 -> watermark set
    store.enqueue(WS, "f-failed", binding, 1, "forward", "2026-12-15", request)
    store.claim()
    store.finish(WS, "f-failed", "failed", "error", {"errorCode": "handler_error"})
    assert store.already_ran(WS, binding, 1, "2026-12-15") is True

    # cancelled forward run on 2026-12-16 -> day stays open for a rerun
    store.enqueue(WS, "f-cancel", binding, 1, "forward", "2026-12-16", request)
    store.claim()
    store.cancel(WS, "f-cancel")
    assert store.already_ran(WS, binding, 1, "2026-12-16") is False

    # succeeded forward run still counts
    store.enqueue(WS, "f-ok", binding, 1, "forward", "2026-12-17", request)
    store.claim()
    store.finish(WS, "f-ok", "succeeded", "published", {"snapshotId": "s-ok"})
    assert store.already_ran(WS, binding, 1, "2026-12-17") is True

    # replay jobs never set the forward watermark
    store.enqueue(WS, "r-1", binding, 1, "replay", "2026-12-18", request)
    assert store.already_ran(WS, binding, 1, "2026-12-18") is False


@pytest.mark.parametrize("terminal_state,terminal_stage", [("blocked", "readiness"), ("failed", "error")])
def test_scheduler_does_not_requeue_after_blocked_or_failed_forward(tmp_path, monkeypatch, terminal_state, terminal_stage):
    """``Desk.schedule()`` must enqueue exactly one forward job per binding/day even when the previous forward
    run ended ``blocked`` or ``failed``, while a ``cancelled`` job may be re-queued."""
    import asyncio

    from modules.recommendation.backend import desk as desk_module
    from modules.recommendation.backend import forward as forward_module
    from modules.recommendation.backend.desk import Desk

    store = opened(tmp_path / f"desk-{terminal_state}.sqlite3")
    ensure_watch_binding(store, WS, LOWVOL_DAILY_V1)
    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    store.record_revision_validation(WS, binding, 1, {"parity": "passed"})
    store.activate_revision(WS, binding, 1, expected_active_revision=None)
    store.set_activation(WS, binding, 1, Activation.ENABLED)

    class ReadySource:
        workspace = WS

        async def forward_session(self, *_args, **_kwargs):
            return {"status": "ready", "sessionDate": "2026-12-14"}

        async def forward_ready(self, *_args, **_kwargs):
            return {"status": "ready", "receipt": {"jobId": "job-1"}}

    source = ReadySource()
    monkeypatch.setattr(forward_module, "forward_session", source.forward_session)
    monkeypatch.setattr(forward_module, "forward_ready", source.forward_ready)
    monkeypatch.setattr(desk_module, "_local_date", lambda _tz: date(2026, 12, 14))

    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]

    # Tick 1: enqueue first forward job, cancel it -> Tick 2 may re-enqueue
    asyncio.run(desk.schedule())
    first = store.claim()
    assert first is not None
    store.cancel(WS, first[1]["id"])
    assert store.already_ran(WS, binding, 1, "2026-12-14") is False

    asyncio.run(desk.schedule())
    second = store.claim()
    assert second is not None and second[1]["id"] != first[1]["id"]
    store.finish(WS, second[1]["id"], terminal_state, terminal_stage, {"blockingCodes": ["coverage_unexplained"]})

    # Ticks 3 & 4: must NOT enqueue any further forward job after blocked/failed
    asyncio.run(desk.schedule())
    asyncio.run(desk.schedule())
    non_cancelled = [
        j for j in store.dashboard(WS)["jobs"]
        if j["mode"] == "forward" and j["sessionDate"] == "2026-12-14" and j["state"] != "cancelled"
    ]
    assert len(non_cancelled) == 1 and non_cancelled[0]["state"] == terminal_state


def test_summary_passes_through_blocking_reason_message():
    from modules.recommendation.backend.desk import summary

    blocked = {
        "status": "blocked", "published": False, "snapshotId": None, "blockingCodes": ["coverage_unexplained"],
        "blockingReasons": [
            {"code": "coverage_unexplained", "message": "时点有效成分数（0）与配方预期成分数（500）不一致"},
            {"code": "coverage_unexplained", "message": "观测日 2026-12-14 缺少有效的指数成分股历史记录"},
            {"code": "coverage_unexplained", "message": "时点有效成分数（0）与配方预期成分数（500）不一致"},  # duplicate
        ],
        "exclusions": [], "sessionDate": "2026-12-14", "payload": None,
    }
    out = summary(blocked)
    assert out["blockingCodes"] == ["coverage_unexplained"]
    assert out["missingSymbols"] == []
    assert out["message"] == "时点有效成分数（0）与配方预期成分数（500）不一致；观测日 2026-12-14 缺少有效的指数成分股历史记录"

    # Long messages are capped at 300 chars with an ellipsis, never dropped
    long_blocked = {**blocked, "blockingReasons": [{"code": "x", "message": "甲" * 500}]}
    long_out = summary(long_blocked)
    assert len(long_out["message"]) == 300 and long_out["message"].endswith("…")

    # Published / non-blocked results keep the original structure (no message key)
    published = summary({"status": "published", "published": True, "snapshotId": "s-1", "payload": {"outcome": "selected", "sessionDate": "2026-12-10"}})
    assert "message" not in published and published["snapshotId"] == "s-1" and published["missingSymbols"] == []

    # Missing-symbol exclusions still flow through alongside the message
    with_missing = summary({
        **blocked,
        "exclusions": [{"symbol": "301611.SZ", "coverageClass": "unknown_missing"},
                       {"symbol": "600000.SH", "coverageClass": "valid"}],
    })
    assert with_missing["missingSymbols"] == ["301611.SZ"] and "message" in with_missing


def test_notifications_only_for_enabled_live_runs_and_deduplicated(tmp_path):
    store = opened(tmp_path / "desk.sqlite3")
    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    for name, mode, day in (("r", "replay", "2026-12-10"), ("f1", "forward", "2026-12-11"),
                            ("f2", "forward", "2026-12-11"), ("f3", "forward", "2026-12-14")):
        store.enqueue(WS, name, binding, 1, mode, day, {})
        store.claim()
        if name == "f2":
            store.preferences(WS, True)
        store.finish(WS, name, "blocked" if name == "f2" else "succeeded", "readiness" if name == "f2" else "published",
                     {"blockingCodes": ["coverage_unexplained"]} if name == "f2" else {"snapshotId": "s-" + name})
    notices = store.dashboard(WS)["notices"]
    # f1 ran while notifications were off (nothing recorded), f2 blocked (recorded), f3 published after a
    # block is a recovery; the replay never notifies.
    by_day = {n["sessionDate"]: n for n in notices}
    assert by_day["2026-12-11"]["kind"] == "blocked" and by_day["2026-12-11"]["blockingCodes"] == ["coverage_unexplained"]
    assert by_day["2026-12-14"]["kind"] == "recovered" and len(notices) == 2


def test_dashboard_lists_recipes_bindings_and_history_without_payloads(tmp_path):
    store = opened(tmp_path / "desk.sqlite3")
    ensure_watch_binding(store, WS, LOWVOL_DAILY_V1)
    revision = ensure_watch_binding(store, WS, LOWVOL_DAILY_V1)
    assert revision == 1
    store.record_revision_validation(WS, watch_config(WS, LOWVOL_DAILY_V1).binding_id, 1, {"parity": "passed"})
    data = store.dashboard(WS)
    recipe = next(r for r in data["recipes"] if r["recipeId"] == LOWVOL_DAILY_V1.recipe_id)
    binding = next(b for b in data["bindings"] if b["bindingId"] == recipe["bindingId"])
    assert binding["recipeId"] == LOWVOL_DAILY_V1.recipe_id and binding["verified"]
    assert binding["activation"] == "disabled" and binding["activeRevision"] is None
    assert "payload" not in json.dumps(data["history"])
