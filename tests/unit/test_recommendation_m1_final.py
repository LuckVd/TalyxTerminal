"""M1 final regression tests: one test per defect of the independent reviewer's post-M1.2 SQLite verification,
written to fail on the M1.2 code and pass after the minimal fix.

Defect groups: (一) a live forward run could still publish after the active revision's technical validation was
re-recorded as failed; (二) a migration stage could lower the known AUTOINCREMENT ceiling of ``day_slots``;
(三) ``snapshots.manifest_id`` was not constrained at the database level — only workspace, slot and request key
were. Everything runs against the real SQLite store, never a mock; database-level refusal is proven on a second
raw connection with ``PRAGMA foreign_keys=ON``.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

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
    OTHER_WORKSPACE,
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


def live_store(tmp_path, clock: FakeClock | None = None, *, mode: Mode = Mode.FORWARD,
               channel: Channel = Channel.WATCH) -> tuple[Store, BindingConfig, int]:
    """A store with one binding: revision 1 validated, activated and the binding enabled; one day slot."""
    store = make_store(tmp_path, clock)
    config = binding_config()
    store.create_binding(WORKSPACE, config)
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=None)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    slot_id = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, channel, mode)
    return store, config, slot_id


def validated_attempt(store: Store, workspace: str, slot_id: int, key: str) -> str:
    attempt = store.record_attempt(workspace, slot_id, request_key=key)
    for state in (JobState.CHECKING, JobState.RUNNING, JobState.VALIDATING):
        store.update_attempt(workspace, attempt["attemptId"], job_state=state)
    return attempt["attemptId"]


def publish(store: Store, workspace: str, config: BindingConfig, slot_id: int, *, key: str,
            manifest_id: str, attempt_id: str, token: int, mode: Mode = Mode.FORWARD,
            validity: str = Validity.CURRENT.value, notify: bool = False,
            targets: list[dict] | None = None) -> str:
    body = payload(binding_id=config.binding_id, mode=mode.value, validity=validity,
                   targets=targets if targets is not None else ranked_targets(2))
    return store.publish_snapshot(workspace, slot_id, token, attempt_id, key, body,
                                  manifest_id=manifest_id, notify=notify)


def row(connection: sqlite3.Connection, sql: str, *parameters) -> sqlite3.Row:
    return connection.execute(sql, parameters).fetchone()


def sequence_of(connection: sqlite3.Connection, table: str = "day_slots") -> int:
    found = row(connection, "SELECT seq FROM sqlite_sequence WHERE name=?", table)
    return int(found["seq"]) if found else 0


def schema_version(store: Store) -> int:
    with store._lock:  # noqa: SLF001
        found = row(store._conn(), "SELECT value FROM meta WHERE key='schema_version'")  # noqa: SLF001
    return int(found["value"])


# ── (一) a failed re-validation must kill the live run, and history must survive it ────────────────────────────────


def test_failed_revalidation_revokes_the_live_lease_and_blocks_publication(tmp_path):
    """The reviewer's repro: validate, activate, enable, take a forward lease, then re-record ``parity=failed``.
    The held fencing token must die, publication must refuse, a fresh lease must refuse, re-enabling must demand
    the validation evidence again — and the recommendations published before the failure stay untouched."""
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    first = validated_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    published_before = publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id,
                               attempt_id=first, token=lease.token)
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        token_before = int(row(connection, "SELECT lease_token FROM day_slots WHERE slot_id=?", slot_id)["lease_token"])

    verdict = store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed"})
    assert verdict["verifiedAtMs"] is None

    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        slot_now = row(connection, "SELECT lease_token, lease_owner, lease_expires_at_ms FROM day_slots"
                       " WHERE slot_id=?", slot_id)
    assert int(slot_now["lease_token"]) > token_before  # the in-flight token is invalidated
    assert slot_now["lease_owner"] is None and slot_now["lease_expires_at_ms"] is None  # the lease is revoked

    with pytest.raises(DomainError) as stale_publish:
        publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id, attempt_id=first,
                token=lease.token, notify=True)  # the exact in-flight publication the reviewer replayed
    assert stale_publish.value.code == "lease_stale"
    with pytest.raises(DomainError) as stale_beat:
        store.heartbeat_lease(WORKSPACE, slot_id, lease.token, ttl_ms=10_000, attempt_id=first)
    assert stale_beat.value.code == "lease_stale"
    with pytest.raises(DomainError) as fresh:
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    assert fresh.value.code == "binding_not_enabled"  # no live lease after an invalidation, not even a new one
    assert store.pending_outbox(WORKSPACE) == []  # nothing was published after the failure

    with pytest.raises(DomainError) as enable:
        store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    assert enable.value.code == "revision_unverified"  # enabling re-checks the live revision's evidence

    kept = store.get_snapshot(WORKSPACE, published_before)  # the failure deletes no historical recommendation
    assert kept["payload"]["sessionDate"] == SESSION.isoformat()
    assert len(store.list_items(WORKSPACE, published_before)) == 2
    assert len(store.pending_outbox(WORKSPACE)) == 0
    store.close()


def test_recovery_after_revalidation_requires_explicit_live_restoration(tmp_path):
    """Re-passing the validation alone resumes nothing: live running comes back only through the explicit acts of
    activating the revision again and enabling the binding."""
    store, config, slot_id = live_store(tmp_path)
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed"})
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    with pytest.raises(DomainError) as still_dark:
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    assert still_dark.value.code == "binding_not_enabled"  # a passed receipt alone is not a restoration
    store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=1)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    key = request_key("slot", SESSION.isoformat())
    attempt = validated_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id, attempt_id=attempt,
            token=lease.token)
    store.close()


def test_candidate_validation_failure_spares_the_live_revision(tmp_path):
    """A candidate revision's failed validation changes nothing for the still-valid live revision: the binding
    stays enabled, the live revision keeps its evidence, the forward run continues."""
    store, config, slot_id = live_store(tmp_path)
    candidate = BindingConfig(**{**config.__dict__, "source_digest": "d" * 64})
    store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=1, config=candidate)
    store.record_revision_validation(WORKSPACE, config.binding_id, 2, {"parity": "failed"})

    state = store.get_binding(WORKSPACE, config.binding_id)
    assert state["activation"] == Activation.ENABLED.value and state["activeRevision"] == 1
    live = store.get_revision_config(WORKSPACE, config.binding_id, 1)
    assert live["verifiedAtMs"] is not None and live["validation"]["parity"] == "passed"
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    key = request_key("slot", SESSION.isoformat())
    attempt = validated_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id, attempt_id=attempt,
            token=lease.token)
    store.close()


def test_legacy_active_revision_without_verification_evidence_cannot_run_forward(tmp_path):
    """An ``active_revision`` migrated from an old database carries no validation evidence: no forward lease, no
    heartbeat and no publication may run it — while re-recording the evidence restores eligibility explicitly."""
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    attempt = validated_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    earlier = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)  # evidence still valid here
    with store._lock:  # noqa: SLF001
        store._conn().execute(  # noqa: SLF001
            "UPDATE binding_revisions SET validation_json=NULL, verified_at_ms=NULL"
            " WHERE workspace_id=? AND binding_id=? AND revision=1", (WORKSPACE, config.binding_id))

    with pytest.raises(DomainError) as lease:
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    assert lease.value.code == "revision_unverified"
    with pytest.raises(DomainError) as beat:
        store.heartbeat_lease(WORKSPACE, slot_id, earlier.token, ttl_ms=10_000, attempt_id=attempt)
    assert beat.value.code == "revision_unverified"
    with pytest.raises(DomainError) as publish_refused:
        publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id, attempt_id=attempt,
                token=earlier.token)
    assert publish_refused.value.code == "revision_unverified"  # the publication gate re-checks inside its tx

    store.release_lease(WORKSPACE, slot_id, earlier.token)
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=1)
    revived = store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    assert revived.token > earlier.token  # the new evidence issues a strictly larger fencing token
    store.close()


def test_invalidation_and_publication_order_is_safe_across_two_connections(tmp_path):
    """Both orders of the two transactions keep the invariant: a failure committed first kills the publication;
    a publication committed first survives only as history, and the failure then revokes its lease."""
    # order A: the failure lands before the publication
    store_a, config, slot_id = live_store(tmp_path / "a")
    key = request_key("slot", SESSION.isoformat())
    attempt = validated_attempt(store_a, WORKSPACE, slot_id, key)
    manifest_id, _ = store_a.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    lease = store_a.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    store_b = Store(tmp_path / "a" / "recommendation" / "store.sqlite3")
    store_b.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed"})
    with pytest.raises(DomainError) as refused:
        publish(store_a, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id, attempt_id=attempt,
                token=lease.token, notify=True)
    assert refused.value.code == "lease_stale"
    assert store_a.pending_outbox(WORKSPACE) == []
    store_a.close()
    store_b.close()

    # order B: the publication lands before the failure — it stands as history, then the lease dies
    store_a, config, slot_id = live_store(tmp_path / "b")
    attempt = validated_attempt(store_a, WORKSPACE, slot_id, key)
    manifest_id, _ = store_a.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    lease = store_a.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    snapshot_id = publish(store_a, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id,
                          attempt_id=attempt, token=lease.token, notify=True)
    store_b = Store(tmp_path / "b" / "recommendation" / "store.sqlite3")
    store_b.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed"})
    assert len(store_b.pending_outbox(WORKSPACE)) == 1  # the earlier publication's own notification stays
    with pytest.raises(DomainError) as stale:
        store_a.heartbeat_lease(WORKSPACE, slot_id, lease.token, ttl_ms=10_000, attempt_id=attempt)
    assert stale.value.code == "lease_stale"
    with pytest.raises(DomainError) as again:
        store_a.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt, key,
                                 payload(binding_id=config.binding_id, targets=ranked_targets(2)),
                                 manifest_id=manifest_id)
    assert again.value.code == "lease_stale"
    assert store_b.get_binding(WORKSPACE, config.binding_id)["activation"] == Activation.DISABLED.value
    assert store_b.get_snapshot(WORKSPACE, snapshot_id)["payload"]["sessionDate"] == SESSION.isoformat()
    store_a.close()
    store_b.close()


# ── (二) no migration stage may lower the known AUTOINCREMENT ceiling ──────────────────────────────────────────────


def _build_v1_with_history(path, *, sessions: int = 1) -> None:
    """A real v1 database whose ``day_slots`` AUTOINCREMENT counter once reached ``sessions``: ids 1..N were handed
    out and only id 1 survives (ids 2..N were retired). The stored ceiling is 100 while MAX(slot_id) is 1."""
    from modules.recommendation.backend.store import MIGRATIONS
    connection = sqlite3.connect(path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.executescript(MIGRATIONS[1].script)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    connection.execute("INSERT INTO bindings VALUES ('w', 'b', 1, 'disabled', 1, 1)")
    connection.execute("INSERT INTO binding_revisions VALUES ('w', 'b', 1, '{}', 'digest', 1)")
    start = date(2026, 12, 1)
    for index in range(sessions):
        day = start + timedelta(days=index)
        connection.execute(
            "INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel, mode,"
            " created_at_ms) VALUES ('w', 'b', 1, 'CN', ?, 'watch', 'forward', ?)", (day.isoformat(), index + 1))
    for index in range(1, sessions):  # retire ids 2..N the way real history did: rows deleted, ceiling kept
        day = start + timedelta(days=index)
        connection.execute("DELETE FROM day_slots WHERE session_date=?", (day.isoformat(),))
    connection.close()


def _hand_migrate_like_the_old_buggy_v2(path) -> int:
    """Reproduce the pre-M1.2 schema v2 on a database (no child rows, so history stays self-consistent), and
    return the ceiling it leaves behind — the value our own later migrations must never go below."""
    from modules.recommendation.backend.store import DAY_SLOTS_V2, QUARANTINE_V1
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(QUARANTINE_V1)
    connection.execute("ALTER TABLE bindings ADD COLUMN active_revision INTEGER")
    connection.execute("UPDATE bindings SET active_revision=current_revision")
    connection.execute(DAY_SLOTS_V2)
    connection.execute("INSERT INTO day_slots_v2 (workspace_id, binding_id, revision, market, session_date,"
                       " channel, mode, success_snapshot_id, last_attempt_at_ms, lease_owner, lease_token,"
                       " lease_expires_at_ms, created_at_ms) SELECT workspace_id, binding_id, revision, market,"
                       " session_date, channel, mode, success_snapshot_id, last_attempt_at_ms, lease_owner,"
                       " lease_token, lease_expires_at_ms, created_at_ms FROM day_slots")  # the bug: no slot_id
    connection.execute("DROP TABLE day_slots")
    connection.execute("ALTER TABLE day_slots_v2 RENAME TO day_slots")
    ceiling = int(connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()[0])
    connection.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    connection.close()
    return ceiling


def _build_store_at(path, *, version: int) -> int:
    """Build a database at exactly ``version`` with today's code, and return the ceiling it carries."""
    import modules.recommendation.backend.store as store_module
    original = dict(store_module.MIGRATIONS)
    try:
        while len(store_module.MIGRATIONS) > version:
            store_module.MIGRATIONS.pop(max(store_module.MIGRATIONS))
        _build_v1_with_history(path, sessions=100)
        store = Store(path)
        reached = store.migrate()
        assert reached == version
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
    connection = sqlite3.connect(path)
    ceiling = int(connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()[0])
    connection.close()
    return ceiling


@pytest.mark.parametrize("start", ["v1", "old-v2", "v3"])
def test_no_upgrade_path_lowers_the_known_sequence_ceiling(tmp_path, start):
    """From every historical schema version — and across a repeated migration — the ``day_slots`` id ceiling never
    goes down, and the next slot inserted lands strictly above everything handed out before."""
    path = tmp_path / "store.sqlite3"
    ceiling = 100
    if start == "v1":
        _build_v1_with_history(path, sessions=100)
    elif start == "old-v2":
        _build_v1_with_history(path, sessions=100)
        ceiling = _hand_migrate_like_the_old_buggy_v2(path)  # the old code already lost the 100; take stock
    else:
        ceiling = _build_store_at(path, version=3)

    store = Store(path)
    assert store.migrate() == 4
    assert store.migrate() == 4  # a repeated migration changes nothing
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        assert sequence_of(connection) >= ceiling
        assert int(row(connection, "SELECT COALESCE(MAX(slot_id), 0) AS m FROM day_slots")["m"]) <= ceiling
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    assert violations == []
    next_slot = store.ensure_slot("w", "b", 1, "CN", date(2027, 1, 4), Channel.WATCH, Mode.FORWARD)
    assert next_slot > ceiling  # the next real insert continues above the historical ceiling
    if start == "v1":
        assert next_slot > 100  # the reviewer's exact figure: 100 known, one row left, next id must beat 100
    store.close()


def test_sequence_floor_survives_even_when_the_counter_row_is_missing(tmp_path):
    """A database whose ``sqlite_sequence`` row was lost entirely still never reissues an id below the surviving
    or quarantined maximum — the floor is rebuilt from the rows that remain."""
    from modules.recommendation.backend.store import QUARANTINE_V1
    path = tmp_path / "store.sqlite3"
    _build_v1_with_history(path, sessions=100)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(QUARANTINE_V1)
    connection.execute("INSERT INTO quarantine_v1 (table_name, workspace_id, record_key_json, row_json, reason,"
                       " quarantined_at_ms) VALUES ('day_slots', 'w', '{\"slot_id\": 60}', '{\"slot_id\": 60}',"
                       " 'orphan', 1)")
    connection.execute("DELETE FROM sqlite_sequence WHERE name='day_slots'")
    connection.close()
    store = Store(path)
    assert store.migrate() == 4
    with store._lock:  # noqa: SLF001
        assert sequence_of(store._conn()) >= 60  # noqa: SLF001  the quarantined id stays retired
    next_slot = store.ensure_slot("w", "b", 1, "CN", date(2027, 1, 4), Channel.WATCH, Mode.FORWARD)
    assert next_slot > 60
    store.close()


# ── (三) the manifest citation is a database-level foreign key, not only a publish-path check ───────────────────────


def _live_store_with_published_snapshot(tmp_path):
    from modules.recommendation.backend.domain import DomainError
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    attempt = validated_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    snapshot_id = publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id,
                          attempt_id=attempt, token=lease.token)
    try:
        store.release_lease(WORKSPACE, slot_id, lease.token)
    except DomainError:
        pass
    return store, config, slot_id, key, manifest_id, snapshot_id


def _manifest_in_other_workspace(connection: sqlite3.Connection) -> str:
    """A legally shaped manifest of another workspace (with its own binding, revision and slot), for the
    cross-workspace variant."""
    connection.execute("INSERT INTO bindings (workspace_id, binding_id, current_revision, activation,"
                       " created_at_ms, updated_at_ms, active_revision) VALUES (?, 'b-x', 1, 'disabled', 1, 1,"
                       " NULL)", (OTHER_WORKSPACE,))
    connection.execute("INSERT INTO binding_revisions (workspace_id, binding_id, revision, config_json,"
                       " config_digest, created_at_ms, validation_json, verified_at_ms)"
                       " VALUES (?, 'b-x', 1, '{}', 'digest', 1, NULL, NULL)", (OTHER_WORKSPACE,))
    connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                       " mode, created_at_ms) VALUES (?, 'b-x', 1, 'CN', '2026-12-03', 'watch', 'forward', 1)",
                       (OTHER_WORKSPACE,))
    slot = connection.execute("SELECT slot_id FROM day_slots WHERE workspace_id=?", (OTHER_WORKSPACE,)).fetchone()[0]
    connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                       " content_digest, created_at_ms) VALUES (?, 'm-other', ?, 'k-other', '{}', 'd', 1)",
                       (OTHER_WORKSPACE, slot))
    return "m-other"


def test_database_rejects_snapshots_pointing_at_foreign_manifests(tmp_path):
    """With ``PRAGMA foreign_keys=ON`` the database itself must refuse a snapshot whose ``manifest_id`` names
    nothing, another workspace, another slot, or the same slot under a different request key — while the
    snapshot's own workspace, slot and request key columns stay valid, so only the manifest citation is on trial."""
    store, config, slot_id, key, manifest_id, snapshot_id = _live_store_with_published_snapshot(tmp_path)
    # two further legal manifests to point at: one of another slot, one of the same slot under another request key
    other_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, "CN", date(2026, 12, 4), Channel.WATCH,
                                   Mode.FORWARD)
    other_slot_manifest, _ = store.save_manifest(WORKSPACE, other_slot, request_key("slot", "2026-12-04"),
                                                 {"inputs": ["day-2"]})
    other_request_manifest, _ = store.save_manifest(WORKSPACE, slot_id,
                                                    request_key("slot", SESSION.isoformat(), "other"),
                                                    {"inputs": ["v1b"]})

    with store._lock:  # noqa: SLF001
        other_workspace_manifest = _manifest_in_other_workspace(store._conn())  # noqa: SLF001

    bad_targets = {
        "nonexistent": "m-never-existed",
        "other-workspace": other_workspace_manifest,
        "other-slot": other_slot_manifest,
        "same-slot-other-request": other_request_manifest,
    }
    path = tmp_path / "recommendation" / "store.sqlite3"
    store.close()
    for label, bad_manifest in bad_targets.items():
        raw = sqlite3.connect(path)
        raw.execute("PRAGMA foreign_keys=ON")
        before = raw.execute("SELECT workspace_id, slot_id, request_key, manifest_id FROM snapshots"
                             " WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        with pytest.raises(sqlite3.IntegrityError) as refused:
            # only manifest_id changes: the other three citation columns stay legal, so the refusal can only be
            # about the manifest reference itself
            raw.execute("UPDATE snapshots SET manifest_id=? WHERE snapshot_id=?", (bad_manifest, snapshot_id))
        assert "FOREIGN KEY" in str(refused.value), label
        after = raw.execute("SELECT workspace_id, slot_id, request_key, manifest_id FROM snapshots"
                            " WHERE snapshot_id=?", (snapshot_id,)).fetchone()
        assert after == before, label  # the store kept the true citation: nothing was rewritten
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []
        raw.close()


def test_v4_migration_refuses_a_database_with_a_wrong_manifest_reference(tmp_path):
    """A database that reached schema v3 cleanly but then got a wrong ``manifest_id`` must not be upgraded by
    guessing: v4 refuses with a foreign-key violation, rolls back with the version bump, and leaves every row as
    it entered."""
    import modules.recommendation.backend.store as store_module
    original = dict(store_module.MIGRATIONS)
    db_path = tmp_path / "recommendation" / "store.sqlite3"
    try:
        store_module.MIGRATIONS.pop(4, None)
        store, config, slot_id, key, manifest_id, snapshot_id = _live_store_with_published_snapshot(tmp_path)
        assert store.migrate() == 3
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
    raw = sqlite3.connect(db_path)
    raw.execute("UPDATE snapshots SET manifest_id='m-bogus'")  # legal under v3's incomplete citation key
    raw.commit()
    counts_before = tuple(raw.execute("SELECT (SELECT COUNT(*) FROM snapshots), (SELECT COUNT(*) FROM"
                                      " input_manifests), (SELECT COUNT(*) FROM day_slots)").fetchone())
    raw.close()
    store = Store(db_path)
    with pytest.raises(DomainError) as blocked:
        store.migrate()
    assert blocked.value.code == "migration_fk_violation"
    assert schema_version(store) == 3  # the version bump rolled back with the migration
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        counts_after = tuple(connection.execute("SELECT (SELECT COUNT(*) FROM snapshots), (SELECT COUNT(*) FROM"
                                                " input_manifests), (SELECT COUNT(*) FROM day_slots)"
                                                ).fetchone())
        still = connection.execute("SELECT manifest_id FROM snapshots").fetchone()["manifest_id"]
    assert counts_after == counts_before  # nothing was changed, nothing was guessed
    assert still == "m-bogus"  # the store does not rewrite history behind the reviewer's back
    store.close()


def test_schema_v4_keeps_keys_history_and_publish_round_trip(tmp_path):
    """A fresh database migrates to v4, a real publication round-trips (manifest cited, items stored, retry
    reused), and the idempotent retry still reproduces the original snapshot."""
    store, config, slot_id, key, manifest_id, snapshot_id = _live_store_with_published_snapshot(tmp_path)
    assert schema_version(store) == 4
    stored = store.get_snapshot(WORKSPACE, snapshot_id)
    assert stored["manifestId"] == manifest_id and len(store.list_items(WORKSPACE, snapshot_id)) == 2
    assert store.get_manifest(WORKSPACE, manifest_id)["content"] == {"inputs": ["v1"]}
    retry = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    assert publish(store, WORKSPACE, config, slot_id, key=key, manifest_id=manifest_id, attempt_id=retry,
                   token=lease.token) == snapshot_id
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        count = row(connection, "SELECT COUNT(*) AS n FROM snapshots")["n"]
        assert int(count) == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    store.close()


def test_raw_fk_enforcement_is_present_in_the_fresh_schema(tmp_path):
    """The fresh schema itself carries the full citation key — proven by asking SQLite for the constraint, not by
    trusting the publish path."""
    store = make_store(tmp_path)
    with store._lock:  # noqa: SLF001
        connection = store._conn()  # noqa: SLF001
        snapshots_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='snapshots'"
                                           ).fetchone()["sql"].replace('"', "")
        manifest_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND"
                                          " name='input_manifests'").fetchone()["sql"].replace('"', "")
    assert "FOREIGN KEY (workspace_id, manifest_id, slot_id, request_key)" in snapshots_sql
    assert "REFERENCES input_manifests (workspace_id, manifest_id, slot_id, request_key)" in snapshots_sql
    assert "UNIQUE (workspace_id, manifest_id, slot_id, request_key)" in manifest_sql
    store.close()
