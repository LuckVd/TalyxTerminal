"""M2-A.1 store regressions for the three independent-reviewer counter-examples against the M1-final code.

Each test is written against the reviewer's repro *before* the minimal fix and must fail on that code:

* (A) a legacy library whose live revision carries no trusted validation evidence could be revived through a
  bare ``record_revision_validation(passed)`` — the pre-migration lease survived the upgrade and the old fencing
  token still published;
* (B) ``_revoke_binding_leases`` ignored the run mode: recording a failed live validation also killed an
  explicitly authorized replay lease;
* (C) a v3 database whose counter had already dropped below the quarantined ids kept reissuing those ids after
  the v4 upgrade, because no stage re-derived the known sequence floor from the isolation records.

Everything runs against the real SQLite store, never a mock; the two-connection tests keep the old lease alive on
purpose so the failure cannot be masked by releasing it early.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest

from modules.recommendation.backend.domain import (
    Activation,
    BindingConfig,
    Channel,
    DomainError,
    JobState,
    Mode,
    Validity,
    request_key,
)
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_fakes import (
    SESSION,
    WORKSPACE,
    FakeClock,
    binding_config,
    payload,
    ranked_targets,
)


def make_store(tmp_path, clock: FakeClock | None = None) -> Store:
    store = Store(tmp_path / "recommendation" / "store.sqlite3", now=clock)
    store.migrate()
    return store


def live_store(tmp_path, clock: FakeClock | None = None, *, mode: Mode = Mode.FORWARD) -> \
        tuple[Store, BindingConfig, int]:
    store = make_store(tmp_path, clock)
    config = binding_config()
    store.create_binding(WORKSPACE, config)
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=None)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    slot_id = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.WATCH, mode)
    return store, config, slot_id


def validating_attempt(store: Store, workspace: str, slot_id: int, key: str) -> str:
    attempt = store.record_attempt(workspace, slot_id, request_key=key)
    for state in (JobState.CHECKING, JobState.RUNNING, JobState.VALIDATING):
        store.update_attempt(workspace, attempt["attemptId"], job_state=state)
    return attempt["attemptId"]


def slot_row(store: Store, slot_id: int) -> sqlite3.Row:
    with store._lock:  # noqa: SLF001
        return store._conn().execute(  # noqa: SLF001
            "SELECT slot_id, lease_owner, lease_token, lease_expires_at_ms, success_snapshot_id FROM day_slots"
            " WHERE slot_id=?", (slot_id,)).fetchone()


def audit_rows(store: Store, action: str) -> list[dict]:
    with store._lock:  # noqa: SLF001
        rows = store._conn().execute(  # noqa: SLF001
            "SELECT subject_json FROM audit_log WHERE action=? ORDER BY audit_id", (action,)).fetchall()
    return [json.loads(row["subject_json"]) for row in rows]


def strip_validation_evidence(store: Store, binding_id: str) -> None:
    """Make the live revision's evidence look like a legacy database's: columns exist, values gone."""
    with store._lock:  # noqa: SLF001
        store._conn().execute(  # noqa: SLF001
            "UPDATE binding_revisions SET validation_json=NULL, verified_at_ms=NULL"
            " WHERE workspace_id=? AND binding_id=? AND revision=1", (WORKSPACE, binding_id))


# ── (A) a legacy library without evidence must not revive through a bare recorded pass ─────────────────────────────


def build_legacy_v3_library(tmp_path, clock: FakeClock) -> tuple[object, int, BindingConfig, int, str, str, str]:
    """A v3 database exactly as the reviewer built it: enabled binding, active revision, a live forward lease, a
    validating attempt and a sealed manifest — and no validation evidence at all. The builder connection is closed
    with the lease still held: the reopening store must face it, nothing is released early."""
    import modules.recommendation.backend.store as store_module

    original = dict(store_module.MIGRATIONS)
    try:
        store_module.MIGRATIONS.pop(4, None)  # today's code limited to v3, the schema the legacy library has
        store, config, slot_id = live_store(tmp_path, clock)
        key = request_key("slot", SESSION.isoformat())
        attempt_id = validating_attempt(store, WORKSPACE, slot_id, key)
        manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
        lease = store.acquire_lease(WORKSPACE, slot_id, owner="legacy-worker", ttl_ms=10_000)
        strip_validation_evidence(store, config.binding_id)
        path = store._path  # noqa: SLF001
        token = lease.token
        attempt, manifest = attempt_id, manifest_id
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
    return path, token, config, slot_id, key, attempt, manifest


def test_legacy_library_cannot_revive_through_a_recorded_pass_alone(tmp_path):
    """The reviewer's exact repro: open the legacy v3 library (it upgrades to v4), record ``parity=passed``, and
    try to publish with the pre-migration token. The upgrade must put the binding into an explicit disabled state,
    kill the legacy field lease and its fencing token for good, and leave revival to the explicit user acts."""
    clock = FakeClock()
    path, legacy_token, config, slot_id, key, attempt_id, manifest_id = build_legacy_v3_library(tmp_path, clock)

    store_a = Store(path, now=clock)  # the reopening connection runs the upgrade + startup verification
    assert store_a.migrate() == 4
    state = store_a.get_binding(WORKSPACE, config.binding_id)
    assert state["activation"] == Activation.DISABLED.value  # (A1) an explicit stopped state, not a silent live one

    slot = slot_row(store_a, slot_id)
    assert slot["lease_owner"] is None and slot["lease_expires_at_ms"] is None  # (A2) the legacy field lease died
    assert int(slot["lease_token"]) > legacy_token                             # (A2) the old token is retired

    store_b = Store(path, now=clock)  # the second connection is the one that records the new evidence
    with pytest.raises(DomainError) as enable_without_evidence:
        store_a.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    assert enable_without_evidence.value.code == "revision_unverified"  # enabling still demands evidence first

    store_b.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    with pytest.raises(DomainError) as stale_publish:  # (A5) the migration-era token can never publish again
        store_a.publish_snapshot(WORKSPACE, slot_id, legacy_token, attempt_id, key,
                                 payload(binding_id=config.binding_id, targets=ranked_targets(2)),
                                 manifest_id=manifest_id)
    assert stale_publish.value.code == "lease_stale"
    with pytest.raises(DomainError) as stale_beat:
        store_a.heartbeat_lease(WORKSPACE, slot_id, legacy_token, ttl_ms=10_000, attempt_id=attempt_id)
    assert stale_beat.value.code == "lease_stale"
    assert store_a.pending_outbox(WORKSPACE) == []  # nothing slipped out through the dead token

    with pytest.raises(DomainError) as not_enabled:  # (A3) a passed receipt alone revives nothing
        store_b.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    assert not_enabled.value.code == "binding_not_enabled"

    store_b.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1,  # (A4) the explicit user act
                           activation=Activation.ENABLED)
    revived = store_b.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    assert revived.token > legacy_token  # (A5) a fresh field run takes a strictly newer token
    snapshot_id = store_b.publish_snapshot(WORKSPACE, slot_id, revived.token, attempt_id, key,
                                           payload(binding_id=config.binding_id, targets=ranked_targets(2)),
                                           manifest_id=manifest_id)
    assert store_b.pending_outbox(WORKSPACE) == []  # this publication notified nothing (notify not requested)
    assert store_b.get_snapshot(WORKSPACE, snapshot_id)["payload"]["sessionDate"] == SESSION.isoformat()
    events = [entry for entry in audit_rows(store_b, "startup_verification")]
    assert events and events[0].get("disabledBindings") == 1 and events[0].get("revokedForwardLeases") == 1

    # nothing was deleted: the legacy attempt, manifest and history all survive the upgrade and the revival
    assert store_b.get_manifest(WORKSPACE, manifest_id)["content"] == {"inputs": ["v1"]}
    attempts = store_b.get_attempt(WORKSPACE, attempt_id)
    assert attempts["slot_id"] == slot_id
    store_a.close()
    store_b.close()


def test_a_v4_library_is_rechecked_on_the_next_open(tmp_path):
    """A database already migrated to v4 by the previous code keeps the same protection: the next opening runs the
    same startup verification, so an enabled binding without trusted evidence is stopped there too."""
    clock = FakeClock()
    store, config, slot_id = live_store(tmp_path, clock)
    strip_validation_evidence(store, config.binding_id)
    store.close()  # already at v4: no migration is pending, the verification must run on the plain reopen

    reopened = Store(store._path, now=clock)  # noqa: SLF001
    assert reopened.migrate() == 4
    assert reopened.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.DISABLED.value
    slot = slot_row(reopened, slot_id)
    assert slot["lease_owner"] is None
    reopened.close()


@pytest.mark.parametrize("damage", [
    {"validation_json": None, "verified_at_ms": 1_765_000_000_000},            # a stamp without a receipt
    {"validation_json": "{\"parity\":\"passed\"}", "verified_at_ms": None},    # a receipt without a stamp
    {"validation_json": "{\"parity\":\"failed\"}", "verified_at_ms": 1_765_000_000_000},  # a failed receipt stamped
    {"validation_json": "not-json", "verified_at_ms": 1_765_000_000_000},      # an unreadable receipt
])
def test_inconsistent_validation_evidence_is_untrusted_everywhere(tmp_path, damage):
    """Validation state and receipt must agree, or the evidence counts as absent: no forward gate, no activation,
    no enabling may trust it — and the startup verification stops a binding whose live revision carries it."""
    clock = FakeClock()
    store, config, slot_id = live_store(tmp_path, clock)
    sets = ", ".join(f"{column}=?" for column in damage)
    with store._lock:  # noqa: SLF001
        store._conn().execute(  # noqa: SLF001
            f"UPDATE binding_revisions SET {sets} WHERE workspace_id=? AND binding_id=? AND revision=1",
            (*damage.values(), WORKSPACE, config.binding_id))

    with pytest.raises(DomainError) as lease:
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    assert lease.value.code == "revision_unverified"
    with pytest.raises(DomainError) as activation:
        store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=1)
    assert activation.value.code == "revision_unverified"
    store.close()

    reopened = Store(store._path, now=clock)  # noqa: SLF001
    reopened.migrate()
    assert reopened.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.DISABLED.value
    reopened.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    reopened.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    assert reopened.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000).token > 0
    reopened.close()


def test_failed_then_passed_recovery_needs_only_the_explicit_enable(tmp_path):
    """The normal failed→passed recovery: re-recording the evidence does not resume anything, and the live
    revision is already the active one — so the one explicit user act the code actually demands is enabling.
    ``activate_revision`` is not part of the requirement and the test must not silently assume it."""
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    attempt_id = validating_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed"})
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})

    assert store.get_binding(WORKSPACE, config.binding_id)["activeRevision"] == 1  # the live revision never left
    with pytest.raises(DomainError) as still_dark:
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    assert still_dark.value.code == "binding_not_enabled"

    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    assert store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key,
                                  payload(binding_id=config.binding_id, targets=ranked_targets(2)),
                                  manifest_id=manifest_id)
    store.close()


# ── (B) a live validation failure must not kill an authorized replay lease ─────────────────────────────────────────


def test_live_validation_failure_spares_an_authorized_replay_lease(tmp_path):
    """Recording ``parity=failed`` for the live revision revokes the forward field lease in the same transaction —
    and nothing else: an explicitly authorized replay lease keeps its token and keeps running under its own
    authorization, while the user's own pause still stops everything."""
    store, config, forward_slot = live_store(tmp_path)
    replay_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.WATCH,
                                    Mode.REPLAY)
    forward_key = request_key("slot", SESSION.isoformat())
    forward_attempt = validating_attempt(store, WORKSPACE, forward_slot, forward_key)
    forward_manifest, _ = store.save_manifest(WORKSPACE, forward_slot, forward_key, {"inputs": ["v1"]})
    forward_lease = store.acquire_lease(WORKSPACE, forward_slot, owner="worker-live", ttl_ms=10_000)
    forward_snapshot = store.publish_snapshot(WORKSPACE, forward_slot, forward_lease.token, forward_attempt,
                                              forward_key, payload(binding_id=config.binding_id,
                                                                   targets=ranked_targets(2)),
                                              manifest_id=forward_manifest)

    replay_key = request_key("slot", SESSION.isoformat(), "replay")
    replay_attempt = validating_attempt(store, WORKSPACE, replay_slot, replay_key)
    replay_manifest, _ = store.save_manifest(WORKSPACE, replay_slot, replay_key, {"inputs": ["v1"]})
    replay_lease = store.acquire_lease(WORKSPACE, replay_slot, owner="worker-history", ttl_ms=10_000,
                                       explicit_validation=True)
    forward_token_before = int(slot_row(store, forward_slot)["lease_token"])
    replay_token_before = int(slot_row(store, replay_slot)["lease_token"])

    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed"})

    forward_now = slot_row(store, forward_slot)
    assert forward_now["lease_owner"] is None  # the live technical failure revoked the forward lease at once
    assert int(forward_now["lease_token"]) > forward_token_before
    assert store.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.DISABLED.value
    replay_now = slot_row(store, replay_slot)
    assert int(replay_now["lease_token"]) == replay_token_before  # (B) the replay lease was not touched
    assert replay_now["lease_owner"] == "worker-history"
    assert replay_now["lease_expires_at_ms"] > 0  # still live

    with pytest.raises(DomainError) as stale:
        store.publish_snapshot(WORKSPACE, forward_slot, forward_lease.token, forward_attempt, forward_key,
                               payload(binding_id=config.binding_id, targets=ranked_targets(2)),
                               manifest_id=forward_manifest, notify=True)
    assert stale.value.code == "lease_stale"
    with pytest.raises(DomainError) as forward_refused:
        store.acquire_lease(WORKSPACE, forward_slot, owner="worker-live-2", ttl_ms=10_000)
    assert forward_refused.value.code == "binding_not_enabled"

    with pytest.raises(DomainError) as unauthorized:  # (B3) the replay still needs its explicit authorization
        store.heartbeat_lease(WORKSPACE, replay_slot, replay_lease.token, ttl_ms=10_000, attempt_id=replay_attempt)
    assert unauthorized.value.code == "binding_not_enabled"
    renewed = store.heartbeat_lease(WORKSPACE, replay_slot, replay_lease.token, ttl_ms=10_000,
                                    attempt_id=replay_attempt, explicit_validation=True)
    assert renewed.token == replay_lease.token  # the authorized historical run continues on the same token

    replay_body = payload(binding_id=config.binding_id, mode=Mode.REPLAY.value,
                          validity=Validity.HISTORICAL.value, targets=ranked_targets(2))
    replay_snapshot = store.publish_snapshot(WORKSPACE, replay_slot, replay_lease.token, replay_attempt,
                                             replay_key, replay_body, manifest_id=replay_manifest,
                                             explicit_validation=True)
    assert store.pending_outbox(WORKSPACE) == []  # (B4) replay never notifies
    assert slot_row(store, forward_slot)["success_snapshot_id"] == forward_snapshot  # (B4) no live pointer touched
    assert slot_row(store, replay_slot)["success_snapshot_id"] == replay_snapshot   # its own slot's own pointer

    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    paused = slot_row(store, replay_slot)
    assert paused["lease_owner"] is None and int(paused["lease_token"]) > replay_token_before  # (B5) pause is total
    with pytest.raises(DomainError) as after_pause:
        store.heartbeat_lease(WORKSPACE, replay_slot, replay_lease.token, ttl_ms=10_000,
                              attempt_id=replay_attempt, explicit_validation=True)
    assert after_pause.value.code == "lease_stale"


def test_candidate_validation_failure_spares_the_authorized_replay_lease(tmp_path):
    """A candidate revision's failed validation changes nothing: the live revision keeps running and an authorized
    replay lease of the binding survives untouched."""
    store, config, forward_slot = live_store(tmp_path)
    replay_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.WATCH,
                                    Mode.REPLAY)
    replay_lease = store.acquire_lease(WORKSPACE, replay_slot, owner="worker-history", ttl_ms=10_000,
                                       explicit_validation=True)
    replay_token = int(slot_row(store, replay_slot)["lease_token"])
    candidate = BindingConfig(**{**config.__dict__, "source_digest": "d" * 64})
    store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=1, config=candidate)
    store.record_revision_validation(WORKSPACE, config.binding_id, 2, {"parity": "failed"})

    assert store.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.ENABLED.value
    replay_now = slot_row(store, replay_slot)
    assert int(replay_now["lease_token"]) == replay_token and replay_now["lease_owner"] == "worker-history"
    renewed = store.heartbeat_lease(WORKSPACE, replay_slot, replay_lease.token, ttl_ms=10_000,
                                    attempt_id=validating_attempt(store, WORKSPACE, replay_slot,
                                                                  request_key("slot", "replay-check")),
                                    explicit_validation=True)
    assert renewed.token == replay_token
    store.close()


# ── (C) the v3→v4 upgrade must re-derive the known sequence floor from the isolation records ───────────────────────


def _build_v3_library_with_history(path, *, sessions: int = 100) -> int:
    """A library built by today's code limited to v3, from a v1 history whose counter once reached ``sessions``."""
    import modules.recommendation.backend.store as store_module

    original = dict(store_module.MIGRATIONS)
    try:
        while len(store_module.MIGRATIONS) > 3:
            store_module.MIGRATIONS.pop(max(store_module.MIGRATIONS))
        from tests.unit.test_recommendation_m1_final import _build_v1_with_history
        _build_v1_with_history(path, sessions=sessions)
        store = Store(path)
        assert store.migrate() == 3
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
    connection = sqlite3.connect(path)
    ceiling = int(connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()[0])
    connection.close()
    return ceiling


def test_v4_upgrade_recalls_the_quarantined_sequence_floor(tmp_path):
    """The reviewer's v3 state: counter already fallen to 1 while the isolation records still prove slot id 2 was
    handed out. The v4 upgrade must raise the counter back above the provable floor, and the *next real insert*
    must land strictly above it — not merely the counter value."""
    path = tmp_path / "store.sqlite3"
    ceiling = _build_v3_library_with_history(path)
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='day_slots'")  # the damage the reviewer constructed
    raw.execute("INSERT INTO quarantine_v1 (table_name, workspace_id, record_key_json, row_json, reason,"
                " quarantined_at_ms) VALUES ('day_slots', 'w', '{\"slot_id\": 2}', '{\"slot_id\": 2}',"
                " 'orphan-slot', 1)")
    assert raw.execute("SELECT COALESCE(MAX(slot_id), 0) FROM day_slots").fetchone()[0] == 1
    slots_before = raw.execute("SELECT workspace_id, slot_id, binding_id, revision, session_date FROM day_slots"
                               ).fetchall()
    raw.close()

    store = Store(path)
    assert store.migrate() == 4
    assert store.migrate() == 4  # a repeated upgrade changes nothing
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        sequence = int(connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()[0])
        assert sequence >= 2          # (C2) the quarantined id is counted again
        assert sequence <= ceiling    # (C4) no evidence, no invented recovery beyond the proven floor
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    next_slot = store.ensure_slot("w", "b", 1, "CN", date(2027, 1, 4), Channel.WATCH, Mode.FORWARD)
    assert next_slot > 2  # (C3) the actual next row never reuses a quarantined id
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        stored = connection.execute("SELECT slot_id FROM day_slots WHERE slot_id=?", (next_slot,)).fetchone()
        slots_after = connection.execute("SELECT workspace_id, slot_id, binding_id, revision, session_date"
                                         " FROM day_slots WHERE slot_id <> ?", (next_slot,)).fetchall()
    assert int(stored["slot_id"]) == next_slot
    assert [tuple(row) for row in slots_after] == [tuple(row) for row in slots_before]  # history untouched

    # (C6) the four-column manifest citation still refuses a wrong reference at the database level
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA foreign_keys=ON")
    slot_id = int(raw.execute("SELECT MIN(slot_id) FROM day_slots").fetchone()[0])
    raw.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                " content_digest, created_at_ms) VALUES ('w', 'm-probe', ?, 'k-probe', '{}', 'd', 1)", (slot_id,))
    raw.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id,"
                " content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
                " VALUES ('w', 's-probe', ?, 1, 'k-probe', 'm-probe', 'd', '{}', 'current', 1, NULL)", (slot_id,))
    with pytest.raises(sqlite3.IntegrityError) as refused:
        raw.execute("UPDATE snapshots SET manifest_id='m-bogus' WHERE snapshot_id='s-probe'")
    assert "FOREIGN KEY" in str(refused.value)  # the repaired citation key survived the floor recall
    raw.close()
    store.close()


def test_a_v4_library_with_a_fallen_counter_is_repaired_on_the_next_open(tmp_path):
    """A database the previous code already carried to v4 with a counter below its quarantined ids is repaired by
    the same startup verification — the fix is not tied to running the v4 migration itself."""
    path = tmp_path / "store.sqlite3"
    _build_v3_library_with_history(path)
    store = Store(path)
    assert store.migrate() == 4  # upgraded by the previous code without the floor recall
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='day_slots'")
    raw.execute("INSERT INTO quarantine_v1 (table_name, workspace_id, record_key_json, row_json, reason,"
                " quarantined_at_ms) VALUES ('day_slots', 'w', '{\"slot_id\": 5}', '{\"slot_id\": 5}',"
                " 'orphan-slot', 1)")
    raw.close()
    store.close()

    reopened = Store(path)
    assert reopened.migrate() == 4
    with reopened._lock:  # noqa: SLF001
        sequence = int(reopened._conn().execute(  # noqa: SLF001
            "SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()[0])
    assert sequence >= 5
    assert reopened.ensure_slot("w", "b", 1, "CN", date(2027, 1, 5), Channel.WATCH, Mode.FORWARD) > 5
    reopened.close()


def test_no_evidence_means_no_invented_recovery(tmp_path):
    """A fallen counter with *no* surviving evidence is not fabricated back to a forgotten ceiling: the store only
    guarantees never to reissue an id it can still prove was handed out."""
    path = tmp_path / "store.sqlite3"
    _build_v3_library_with_history(path)
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='day_slots'")
    raw.close()
    store = Store(path)
    assert store.migrate() == 4
    with store._lock:  # noqa: SLF001
        sequence = int(store._conn().execute(  # noqa: SLF001
            "SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()[0])
        surviving = int(store._conn().execute("SELECT COALESCE(MAX(slot_id), 0) FROM day_slots").fetchone()[0])  # noqa: SLF001
    assert sequence == max(sequence, surviving)  # the counter is at least the surviving maximum
    assert store.ensure_slot("w", "b", 1, "CN", date(2027, 1, 6), Channel.WATCH, Mode.FORWARD) > surviving
    store.close()
