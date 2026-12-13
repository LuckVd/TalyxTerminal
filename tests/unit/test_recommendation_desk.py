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
