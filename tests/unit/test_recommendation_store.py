"""Recommendation's store on synthetic data: migrations, revision CAS, workspace isolation, leases with fencing
tokens, idempotent publication and rollback. The G11 and G12 subsets that belong to M1, updated to the M1.1
publication contract (explicit active revisions, manifest citations, storage-assigned snapshot ids)."""
from __future__ import annotations

import json

import pytest

from modules.recommendation.backend.domain import (
    Activation,
    BindingConfig,
    Channel,
    DomainError,
    JobState,
    Mode,
    request_key,
)
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_fakes import (
    OTHER_WORKSPACE,
    SESSION,
    WORKSPACE,
    FakeClock,
    activating_a_binding,
    binding_config,
    payload,
    ranked_targets,
    validating_attempt,
)

SLOT = dict(binding_id=binding_config().binding_id, revision=1, market="CN", session_date=SESSION,
            channel=Channel.WATCH, mode=Mode.FORWARD)


def make_store(tmp_path, clock: FakeClock | None = None) -> Store:
    store = Store(tmp_path / "recommendation" / "store.sqlite3", now=clock)
    store.migrate()
    return store


def seeded_store(tmp_path, clock: FakeClock | None = None, *, binding_id: str | None = None,
                 workspace: str = WORKSPACE) -> tuple[Store, BindingConfig, int]:
    """A store with one binding at revision 1 and one day slot; returns (store, config, slot id)."""
    store = make_store(tmp_path, clock)
    config = binding_config(binding_id) if binding_id else binding_config()
    store.create_binding(workspace, config)
    slot_id = store.ensure_slot(workspace, SLOT["binding_id"], SLOT["revision"], SLOT["market"], SLOT["session_date"],
                                SLOT["channel"], SLOT["mode"])
    return store, config, slot_id


# ── migrations ─────────────────────────────────────────────────────────────────────────────────────────────────────


def test_migrations_are_idempotent_and_create_the_logical_tables(tmp_path):
    store = make_store(tmp_path)
    assert store.migrate() >= 1
    tables = {row["name"] for row in store._conn().execute(  # noqa: SLF001
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    expected = {"meta", "bindings", "binding_revisions", "day_slots", "attempts", "input_manifests", "snapshots",
                "snapshot_items", "snapshot_events", "execution_events", "outbox", "audit_log", "quarantine_v1"}
    assert expected <= tables


# ── bindings, immutable revisions, activation ──────────────────────────────────────────────────────────────────────


def test_binding_is_born_disabled_and_revisions_are_immutable_under_cas(tmp_path):
    store, config, _ = seeded_store(tmp_path)
    created = store.get_binding(WORKSPACE, config.binding_id)
    assert created["activation"] == Activation.DISABLED.value
    assert created["currentRevision"] == 1
    assert created["activeRevision"] is None  # a new binding has no live version yet
    revised = BindingConfig(**{**config.__dict__, "source_digest": "d" * 64})
    with pytest.raises(DomainError) as stale:
        store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=7, config=revised)
    assert stale.value.code == "stale_revision"
    assert store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=1, config=revised) == 2
    state = store.get_binding(WORKSPACE, config.binding_id)
    assert state["currentRevision"] == 2 and state["activeRevision"] is None  # the candidate did not activate
    assert state["activeConfig"] is None and state["activeConfigDigest"] is None
    assert state["latestConfig"]["sourceDigest"] == "d" * 64  # the candidate's config is the latest, not the live
    store.record_revision_validation(WORKSPACE, config.binding_id, 2, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 2, expected_active_revision=None)
    assert store.get_binding(WORKSPACE, config.binding_id)["activeConfig"]["sourceDigest"] == "d" * 64
    assert store.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.DISABLED.value
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=2, activation=Activation.ENABLED)
    assert store.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.ENABLED.value
    with pytest.raises(DomainError) as late:
        store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    assert late.value.code == "stale_revision"


def test_duplicate_binding_id_is_refused(tmp_path):
    store, config, _ = seeded_store(tmp_path)
    with pytest.raises(DomainError, match="already exists"):
        store.create_binding(WORKSPACE, config)


# ── workspace isolation (G12 subset) ───────────────────────────────────────────────────────────────────────────────


def test_same_binding_id_in_two_workspaces_stays_separate(tmp_path):
    store = make_store(tmp_path)
    config_a = binding_config()
    config_b = binding_config()
    store.create_binding(WORKSPACE, config_a)
    store.create_binding(OTHER_WORKSPACE, config_b)
    activating_a_binding(store, WORKSPACE, config_a.binding_id)
    store.set_activation(WORKSPACE, config_a.binding_id, 1, Activation.ENABLED)
    assert store.get_binding(WORKSPACE, config_a.binding_id)["activation"] == Activation.ENABLED.value
    assert store.get_binding(OTHER_WORKSPACE, config_b.binding_id)["activation"] == Activation.DISABLED.value
    with pytest.raises(DomainError) as absent:
        store.get_binding(OTHER_WORKSPACE, "does-not-exist")
    assert absent.value.code == "not_found"
    slot_a = store.ensure_slot(WORKSPACE, SLOT["binding_id"], 1, SLOT["market"], SLOT["session_date"],
                               SLOT["channel"], SLOT["mode"])
    slot_b = store.ensure_slot(OTHER_WORKSPACE, SLOT["binding_id"], 1, SLOT["market"], SLOT["session_date"],
                               SLOT["channel"], SLOT["mode"])
    assert slot_a != slot_b
    with pytest.raises(DomainError) as foreign_slot:
        store.acquire_lease(OTHER_WORKSPACE, slot_a, owner="worker-b", ttl_ms=1_000)
    assert foreign_slot.value.code == "not_found"
    only_here = BindingConfig(**{**binding_config("9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d").__dict__})
    store.create_binding(WORKSPACE, only_here)
    with pytest.raises(DomainError) as foreign:
        store.set_activation(OTHER_WORKSPACE, only_here.binding_id, 1, Activation.ENABLED)
    assert foreign.value.code == "not_found"


# ── leases, fencing and the disabled gate ──────────────────────────────────────────────────────────────────────────


def test_lease_is_exclusive_then_expires_into_a_takeover_with_a_bigger_token(tmp_path):
    clock = FakeClock()
    store, _, slot_id = seeded_store(tmp_path, clock)
    activating_a_binding(store, WORKSPACE, SLOT["binding_id"])
    store.set_activation(WORKSPACE, SLOT["binding_id"], 1, Activation.ENABLED)
    key = request_key("slot", SESSION.isoformat())
    attempt_id = validating_attempt(store, WORKSPACE, slot_id, key)
    first = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=1_000)
    assert first.token == 1
    with pytest.raises(DomainError, match="live lease"):
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=1_000)
    store.heartbeat_lease(WORKSPACE, slot_id, first.token, ttl_ms=1_000, attempt_id=attempt_id)
    clock.advance(999)
    with pytest.raises(DomainError, match="live lease"):
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=1_000)
    clock.advance(2)
    second = store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=1_000)
    assert second.token == first.token + 1
    with pytest.raises(DomainError, match="lease token"):
        store.heartbeat_lease(WORKSPACE, slot_id, first.token, ttl_ms=1_000, attempt_id=attempt_id)
    store.release_lease(WORKSPACE, slot_id, second.token)
    with pytest.raises(DomainError):
        store.release_lease(WORKSPACE, slot_id, second.token)


def test_disabled_and_paused_bindings_may_not_start_tasks(tmp_path):
    store, _, slot_id = seeded_store(tmp_path)
    with pytest.raises(DomainError, match="binding is disabled"):
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=1_000)
    store.set_activation(WORKSPACE, SLOT["binding_id"], 1, Activation.PAUSED)
    with pytest.raises(DomainError, match="binding is paused"):
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=1_000)


# ── attempts and their state machine ───────────────────────────────────────────────────────────────────────────────


def test_attempts_are_appended_never_replaced_and_transitions_are_checked(tmp_path):
    store, _, slot_id = seeded_store(tmp_path)
    first = store.record_attempt(WORKSPACE, slot_id, request_key="key-1", correlation_key="corr-1")
    second = store.record_attempt(WORKSPACE, slot_id, request_key="key-2")
    assert (first["attemptNo"], second["attemptNo"]) == (1, 2)
    store.update_attempt(WORKSPACE, first["attemptId"], job_state=JobState.CHECKING)
    with pytest.raises(DomainError) as jump:
        store.update_attempt(WORKSPACE, first["attemptId"], job_state=JobState.VALIDATING)
    assert jump.value.code == "job_state_invalid"
    store.update_attempt(WORKSPACE, first["attemptId"], job_state=JobState.WAITING_DATA)
    store.update_attempt(WORKSPACE, first["attemptId"], job_state=JobState.CHECKING)
    store.update_attempt(WORKSPACE, first["attemptId"], job_state=JobState.FAILED,
                         error={"code": "market_incomplete"})
    stored = store.get_attempt(WORKSPACE, first["attemptId"])
    assert stored["job_state"] == JobState.FAILED.value and json.loads(stored["error_json"])["code"] == \
        "market_incomplete"
    assert stored["ended_at_ms"] is not None
    with pytest.raises(DomainError) as terminal:
        store.update_attempt(WORKSPACE, first["attemptId"], job_state=JobState.CHECKING)
    assert terminal.value.code == "job_state_terminal"


# ── manifests and idempotent publication (G11 subset) ──────────────────────────────────────────────────────────────


def published_payload(binding_id: str) -> dict:
    return payload(binding_id=binding_id, targets=ranked_targets(2))


def test_manifest_is_idempotent_and_refuses_divergence(tmp_path):
    store, config, slot_id = seeded_store(tmp_path)
    activating_a_binding(store, WORKSPACE, config.binding_id)
    store.set_activation(WORKSPACE, config.binding_id, 1, Activation.ENABLED)
    key = request_key("slot", {"day": SESSION.isoformat()})
    manifest_id, digest = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": [{"versionId": "ver-1"}]})
    again, again_digest = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": [{"versionId": "ver-1"}]})
    assert (again, again_digest) == (manifest_id, digest)
    with pytest.raises(DomainError, match="different input manifests"):
        store.save_manifest(WORKSPACE, slot_id, key, {"inputs": [{"versionId": "ver-2"}]})


def test_publish_is_fenced_idempotent_and_appends_revisions(tmp_path):
    clock = FakeClock()
    store, config, slot_id = seeded_store(tmp_path, clock)
    activating_a_binding(store, WORKSPACE, config.binding_id)
    store.set_activation(WORKSPACE, config.binding_id, 1, Activation.ENABLED)
    key = request_key("slot", {"day": SESSION.isoformat(), "inputs": "v1"})
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": "v1"})
    body = published_payload(config.binding_id)
    first_attempt = validating_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    snapshot_id = store.publish_snapshot(WORKSPACE, slot_id, lease.token, first_attempt, key, body,
                                         manifest_id=manifest_id, notify=True)
    retry_attempt = validating_attempt(store, WORKSPACE, slot_id, key)
    assert store.publish_snapshot(WORKSPACE, slot_id, lease.token, retry_attempt, key, body,
                                  manifest_id=manifest_id) == snapshot_id  # idempotent: the original wins
    assert len(store.list_items(WORKSPACE, snapshot_id)) == 2
    slot_row = store._conn().execute("SELECT * FROM day_slots WHERE workspace_id=? AND slot_id=?",  # noqa: SLF001
                                     (WORKSPACE, slot_id)).fetchone()
    assert slot_row["success_snapshot_id"] == snapshot_id
    divergent = validating_attempt(store, WORKSPACE, slot_id, key)
    with pytest.raises(DomainError, match="different results"):
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, divergent, key,
                               {**body, "targets": ranked_targets(3)}, manifest_id=manifest_id)
    next_key = request_key("slot", {"day": SESSION.isoformat(), "inputs": "v2"})
    next_manifest, _ = store.save_manifest(WORKSPACE, slot_id, next_key, {"inputs": "v2"})
    next_attempt = validating_attempt(store, WORKSPACE, slot_id, next_key)
    second = store.publish_snapshot(WORKSPACE, slot_id, lease.token, next_attempt, next_key,
                                    {**body, "targets": ranked_targets(2)}, manifest_id=next_manifest)
    assert second != snapshot_id
    assert store.get_snapshot(WORKSPACE, second)["previousSnapshotId"] == snapshot_id
    assert store.get_snapshot(WORKSPACE, second)["manifestId"] == next_manifest
    pending = store.pending_outbox(WORKSPACE)
    assert len(pending) == 1  # the idempotent retry did not notify twice
    assert pending[0]["payload"]["snapshotId"] == snapshot_id
    store.mark_outbox_delivered(WORKSPACE, pending[0]["eventId"])
    assert store.pending_outbox(WORKSPACE) == []
    with pytest.raises(DomainError, match="no pending outbox"):
        store.mark_outbox_delivered(WORKSPACE, pending[0]["eventId"])


def test_publish_refuses_stale_tokens_and_foreign_payload_identity(tmp_path):
    store, config, slot_id = seeded_store(tmp_path)
    activating_a_binding(store, WORKSPACE, config.binding_id)
    store.set_activation(WORKSPACE, config.binding_id, 1, Activation.ENABLED)
    key = request_key("slot", {"day": SESSION.isoformat()})
    attempt_id = validating_attempt(store, WORKSPACE, slot_id, key)
    first = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=1_000)
    body = published_payload(config.binding_id)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    with pytest.raises(DomainError, match="lease token"):
        store.publish_snapshot(WORKSPACE, slot_id, first.token + 5, attempt_id, key, body,
                               manifest_id=manifest_id)
    with pytest.raises(DomainError, match="does not match its day slot"):
        store.publish_snapshot(WORKSPACE, slot_id, first.token, attempt_id, key, payload(
            binding_id="another-binding", targets=ranked_targets(2)), manifest_id=manifest_id)


def test_publish_is_atomic_when_a_step_fails_midway(tmp_path):
    clock = FakeClock()
    store, config, slot_id = seeded_store(tmp_path, clock)
    activating_a_binding(store, WORKSPACE, config.binding_id)
    store.set_activation(WORKSPACE, config.binding_id, 1, Activation.ENABLED)
    key = request_key("slot", {"day": SESSION.isoformat()})
    attempt_id = validating_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    original_audit = store._audit

    def failing_audit(connection, workspace_id, action, subject, *, actor="recommendation"):
        if action == "publish_snapshot":
            raise DomainError(code="disk_full", message="the write failed halfway through")
        original_audit(connection, workspace_id, action, subject, actor=actor)

    store._audit = failing_audit  # type: ignore[method-assign]
    with pytest.raises(DomainError, match="halfway"):
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key,
                               published_payload(config.binding_id), manifest_id=manifest_id)
    store._audit = original_audit  # type: ignore[method-assign]
    with store._lock:
        counts = {table: store._conn().execute(f"SELECT COUNT(*) AS n FROM {table} WHERE workspace_id=?",  # noqa: SLF001
                                               (WORKSPACE,)).fetchone()["n"]
                  for table in ("snapshots", "snapshot_items", "outbox")}
    assert counts == {"snapshots": 0, "snapshot_items": 0, "outbox": 0}
    slot_row = store._conn().execute("SELECT lease_token, success_snapshot_id FROM day_slots"  # noqa: SLF001
                                     " WHERE workspace_id=? AND slot_id=?", (WORKSPACE, slot_id)).fetchone()
    assert slot_row["lease_token"] == lease.token and slot_row["success_snapshot_id"] is None
    retry = store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key,
                                   published_payload(config.binding_id), manifest_id=manifest_id)
    assert retry
