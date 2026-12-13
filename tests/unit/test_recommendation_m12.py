"""M1.2 regression tests: one test per defect of the independent SQLite verification round, written to fail on the
M1.1 code and pass after the fix.

Defect groups: (一) the v1→v2 migration renumbered day slots and mis-bound history; (二) the budget rule checked
channels it does not apply to; (三) idempotent retries collided on runtime metadata; (四) ``get_binding`` returned
the candidate config as if it were the live one; (五) an unenabled binding could not run its own historical
validation. Everything runs against the real SQLite store — round trips, migrations, transactions — never a mock.
New APIs are imported inside the test that needs them, so the file still runs against the unfixed M1.1 code.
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
    Outcome,
    Validity,
    request_key,
)
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_fakes import (
    SESSION,
    WORKSPACE,
    FakeClock,
    activate_live,
    binding_config,
    payload,
    ranked_targets,
)

SLOT = dict(binding_id=binding_config().binding_id, revision=1, market="CN", session_date=SESSION,
            channel=Channel.WATCH, mode=Mode.FORWARD)


def make_store(tmp_path, clock: FakeClock | None = None) -> Store:
    store = Store(tmp_path / "recommendation" / "store.sqlite3", now=clock)
    store.migrate()
    return store


def live_store(tmp_path, clock: FakeClock | None = None, *, config: BindingConfig | None = None,
               workspace: str = WORKSPACE, mode: Mode = Mode.FORWARD,
               channel: Channel = Channel.WATCH) -> tuple[Store, BindingConfig, int]:
    """A store with one binding: revision 1 validated, activated and the binding enabled; one day slot."""
    store = make_store(tmp_path, clock)
    config = config or binding_config()
    store.create_binding(workspace, config)
    activate_live(store, workspace, config.binding_id, 1)
    store.set_activation(workspace, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    slot_id = store.ensure_slot(workspace, config.binding_id, 1, config.market, SESSION, channel, mode)
    return store, config, slot_id


def validated_attempt(store: Store, workspace: str, slot_id: int, key: str) -> str:
    """One attempt walked to ``validating``: the only state a publication may succeed from."""
    attempt = store.record_attempt(workspace, slot_id, request_key=key)
    for state in (JobState.CHECKING, JobState.RUNNING, JobState.VALIDATING):
        store.update_attempt(workspace, attempt["attemptId"], job_state=state)
    return attempt["attemptId"]


def slot_revision(store: Store, workspace: str, slot_id: int) -> int:
    with store._lock:  # noqa: SLF001
        return int(store._conn().execute(  # noqa: SLF001
            "SELECT revision FROM day_slots WHERE workspace_id=? AND slot_id=?",
            (workspace, slot_id)).fetchone()["revision"])


def publish(store: Store, workspace: str, config: BindingConfig, slot_id: int, *,
            mode: Mode = Mode.FORWARD, validity: str = Validity.CURRENT.value, notify: bool = False,
            targets: list[dict] | None = None, content: dict | None = None, **payload_changes) -> str:
    """The runner-shaped happy path: attempt → manifest → lease → publish, always releasing the lease afterwards.
    The request key covers the sealed input content, so different inputs are different requests."""
    sealed = content or {"inputs": ["v1"]}
    key = request_key("slot", SESSION.isoformat(), mode.value, sealed)
    attempt_id = validated_attempt(store, workspace, slot_id, key)
    manifest_id, _ = store.save_manifest(workspace, slot_id, key, sealed)
    lease = store.acquire_lease(workspace, slot_id, owner="worker-a", ttl_ms=10_000)
    try:
        body = payload(binding_id=config.binding_id, revision=slot_revision(store, workspace, slot_id),
                       mode=mode.value, validity=validity,
                       targets=ranked_targets(2) if targets is None else targets)
        body.update(payload_changes)
        return store.publish_snapshot(workspace, slot_id, lease.token, attempt_id, key, body,
                                      manifest_id=manifest_id, notify=notify)
    finally:
        try:
            store.release_lease(workspace, slot_id, lease.token)
        except DomainError:
            pass


def budgeted_config(weight_each: float, cash: float) -> BindingConfig:
    from modules.recommendation.backend.domain import LongOnlyEqualBudget
    return BindingConfig(**{**binding_config().__dict__,
                            "budget": LongOnlyEqualBudget(weight_each=weight_each, cash_weight=cash)})


def decided_body(config: BindingConfig, *, targets: list[dict], cash: float | None = 0.05,
                 **changes) -> dict:
    """A decision-channel payload carrying the original strategy's own decision identity."""
    body = payload(binding_id=config.binding_id, channel=Channel.DECISION.value, outcome=Outcome.DECIDED.value,
                   targets=targets)
    body["decisionId"], body["decisionAt"], body["targetCashWeight"] = "d1", 1_765_000_000_000, cash
    body.update(changes)
    return body


def identity_payload(session_date: str) -> str:
    """A payload_json with the business identity a published snapshot must be able to prove."""
    return json.dumps({"schemaVersion": 2, "bindingId": "b", "bindingRevision": 1, "market": "CN",
                       "sessionDate": session_date, "channel": "watch", "mode": "forward"}, sort_keys=True)


# ── (一) P0: the migration must keep every slot id and never mis-bind history ───────────────────────────────────────


def build_v1_store(path, *, orphan_slots: set[int] = frozenset()) -> None:
    """A real v1 database: five day slots (ids 1..5, sessions 2026-12-01..05). Slots in ``orphan_slots`` point at
    revision 9, which does not exist. Every valid slot gets an attempt, a manifest and a snapshot whose payload
    carries the slot's own business identity — slot 2 (2026-12-02) is the reviewer's repro case."""
    from modules.recommendation.backend.store import MIGRATIONS
    connection = sqlite3.connect(path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.executescript(MIGRATIONS[1].script)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    connection.execute("INSERT INTO bindings VALUES ('w', 'b', 1, 'disabled', 1, 1)")
    connection.execute("INSERT INTO binding_revisions VALUES ('w', 'b', 1, '{}', 'digest', 1)")
    for index in range(1, 6):
        session = f"2026-12-{index:02d}"
        revision = 9 if index in orphan_slots else 1
        connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date,"
                           " channel, mode, created_at_ms) VALUES ('w', 'b', ?, 'CN', ?, 'watch', 'forward', ?)",
                           (revision, session, index))
        if revision == 9:
            continue
        slot_id = connection.execute("SELECT slot_id FROM day_slots WHERE session_date=?", (session,)).fetchone()[0]
        connection.execute("INSERT INTO attempts (workspace_id, attempt_id, slot_id, attempt_no, request_key,"
                           " job_state, started_at_ms) VALUES ('w', ?, ?, 1, ?, 'queued', 1)",
                           (f"a-{session}", slot_id, f"k-{session}"))
        connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key,"
                           " content_json, content_digest, created_at_ms) VALUES ('w', ?, ?, ?, '{}', 'd', 1)",
                           (f"m-{session}", slot_id, f"k-{session}"))
        connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                           " manifest_id, content_digest, payload_json, validity, published_at_ms)"
                           " VALUES ('w', ?, ?, 1, ?, ?, 'd', ?, 'current', 1)",
                           (f"s-{session}", slot_id, f"k-{session}", f"m-{session}", identity_payload(session)))
    connection.close()


@pytest.mark.parametrize("orphans", [{1}, {3}, {5}, {1, 3, 5}], ids=["first", "middle", "last", "spread"])
def test_migration_preserves_slot_ids_and_child_binding(tmp_path, orphans):
    """The rebuild must copy the original slot_ids verbatim: a renumbered slot re-binds every attempt, manifest and
    snapshot to the wrong day while foreign_key_check stays green — the P0 that was independently reproduced."""
    path = tmp_path / "v1.sqlite3"
    build_v1_store(path, orphan_slots=orphans)
    store = Store(path)
    store.migrate()
    with store._lock:  # noqa: SLF001
        connection = store._conn()
        rows = connection.execute("SELECT slot_id, session_date FROM day_slots ORDER BY slot_id").fetchall()
        expected = {index: f"2026-12-{index:02d}" for index in range(1, 6) if index not in orphans}
        assert {row["slot_id"]: row["session_date"] for row in rows} == expected  # ids survive exactly
        slot_1202 = connection.execute("SELECT slot_id FROM day_slots WHERE session_date='2026-12-02'").fetchone()
        attempt = connection.execute("SELECT slot_id FROM attempts WHERE attempt_id='a-2026-12-02'").fetchone()
        assert attempt["slot_id"] == slot_1202["slot_id"]  # the reviewer's repro: 12-02 stays on 12-02
        for snapshot in connection.execute(
                "SELECT s.payload_json AS payload_json, d.session_date AS session_date FROM snapshots s"
                " JOIN day_slots d ON s.workspace_id=d.workspace_id AND s.slot_id=d.slot_id").fetchall():
            assert json.loads(snapshot["payload_json"])["sessionDate"] == snapshot["session_date"]
        sequence = connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()
        assert sequence is not None and int(sequence["seq"]) >= 5  # a retired id is never reissued
    next_slot = store.ensure_slot("w", "b", 1, "CN", date(2026, 12, 6), Channel.WATCH, Mode.FORWARD)
    assert next_slot > 5  # new slots continue after the historical maximum, quarantined ids included
    store.close()


def test_a_foreign_key_violation_rolls_back_the_version_with_the_migration(tmp_path):
    """The migration's integrity check must run before the commit: a violation rolls the schema version back
    together with the migration, leaving the database untouched and retryable."""
    import modules.recommendation.backend.store as store_module

    original = dict(store_module.MIGRATIONS)

    def violating(connection) -> None:
        connection.execute("CREATE TABLE scratch_v2 (x TEXT)")
        connection.execute("INSERT INTO attempts (workspace_id, attempt_id, slot_id, attempt_no, request_key,"
                           " job_state, started_at_ms) VALUES ('w', 'a-ghost', 999, 1, 'k', 'queued', 1)")

    store_module.MIGRATIONS[2] = store_module.Migration(version=2, apply=violating)
    try:
        path = tmp_path / "v1.sqlite3"
        build_v1_store(path)
        store = Store(path)
        with pytest.raises(DomainError) as failure:
            store.migrate()
        assert failure.value.code == "migration_fk_violation"
        with store._lock:  # noqa: SLF001
            connection = store._conn()
            version = int(connection.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"])
            assert version == 1  # the version bump rolled back with the migration
            tables = {row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert "scratch_v2" not in tables
            ghosts = connection.execute(
                "SELECT COUNT(*) AS n FROM attempts WHERE attempt_id='a-ghost'").fetchone()["n"]
            assert ghosts == 0
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
    store2 = Store(path)
    assert store2.migrate() >= 2  # the database stays retryable
    store2.close()


def build_v1_with_bad_citations(path) -> None:
    """One clean slot plus three snapshots: a good one, one citing a manifest that does not exist and one citing
    a manifest of another slot and request key."""
    from modules.recommendation.backend.store import MIGRATIONS
    connection = sqlite3.connect(path, isolation_level=None)
    connection.executescript(MIGRATIONS[1].script)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    connection.execute("INSERT INTO bindings VALUES ('w', 'b', 1, 'disabled', 1, 1)")
    connection.execute("INSERT INTO binding_revisions VALUES ('w', 'b', 1, '{}', 'digest', 1)")
    connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                       " mode, created_at_ms) VALUES ('w', 'b', 1, 'CN', '2026-12-01', 'watch', 'forward', 1)")
    connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                       " mode, created_at_ms) VALUES ('w', 'b', 1, 'CN', '2026-12-02', 'watch', 'forward', 2)")
    slot_1 = connection.execute("SELECT slot_id FROM day_slots WHERE session_date='2026-12-01'").fetchone()[0]
    slot_2 = connection.execute("SELECT slot_id FROM day_slots WHERE session_date='2026-12-02'").fetchone()[0]
    connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                       " content_digest, created_at_ms) VALUES ('w', 'm-1', ?, 'k-1', '{}', 'd', 1)", (slot_1,))
    connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                       " content_digest, created_at_ms) VALUES ('w', 'm-2', ?, 'k-2', '{}', 'd', 1)", (slot_2,))
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms)"
                       " VALUES ('w', 's-good', ?, 1, 'k-1', 'm-1', 'd', ?, 'current', 1)",
                       (slot_1, identity_payload("2026-12-01")))
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms)"
                       " VALUES ('w', 's-ghost', ?, 2, 'k-3', 'm-ghost', 'd', ?, 'current', 2)",
                       (slot_1, identity_payload("2026-12-01")))
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms)"
                       " VALUES ('w', 's-misbound', ?, 3, 'k-4', 'm-2', 'd', ?, 'current', 3)",
                       (slot_1, identity_payload("2026-12-01")))
    connection.close()


def test_migration_quarantines_snapshots_citing_missing_or_misbound_manifests(tmp_path):
    """A snapshot whose manifest_id names nothing, or names a manifest of another slot/request, is untraceable
    history: quarantined row for row — the manifest rows themselves stay."""
    path = tmp_path / "v1.sqlite3"
    build_v1_with_bad_citations(path)
    store = Store(path)
    store.migrate()
    with store._lock:  # noqa: SLF001
        connection = store._conn()
        kept = [row["snapshot_id"] for row in connection.execute(
            "SELECT snapshot_id FROM snapshots WHERE workspace_id='w'").fetchall()]
        assert kept == ["s-good"]
        quarantined = " ".join(row["record_key_json"] for row in connection.execute(
            "SELECT record_key_json FROM quarantine_v1 WHERE table_name='snapshots'").fetchall())
        assert "s-ghost" in quarantined and "s-misbound" in quarantined
        manifests = [row["manifest_id"] for row in connection.execute(
            "SELECT manifest_id FROM input_manifests WHERE workspace_id='w' ORDER BY manifest_id").fetchall()]
        assert manifests == ["m-1", "m-2"]
        version = int(connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"])
        assert version >= 2
    store.close()


def test_migration_clears_dangling_success_and_previous_references(tmp_path):
    """Quarantining a snapshot must not leave a slot pointing at it as its success, nor a newer snapshot pointing
    at it as its previous: the pointers are cleared, never guessed and never deleted."""
    from modules.recommendation.backend.store import MIGRATIONS
    path = tmp_path / "v1.sqlite3"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.executescript(MIGRATIONS[1].script)
    connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    connection.execute("INSERT INTO bindings VALUES ('w', 'b', 1, 'disabled', 1, 1)")
    connection.execute("INSERT INTO binding_revisions VALUES ('w', 'b', 1, '{}', 'digest', 1)")
    connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                       " mode, success_snapshot_id, created_at_ms)"
                       " VALUES ('w', 'b', 1, 'CN', '2026-12-01', 'watch', 'forward', 's-gone', 1)")
    slot_id = connection.execute("SELECT slot_id FROM day_slots").fetchone()[0]
    connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                       " content_digest, created_at_ms) VALUES ('w', 'm-1', ?, 'k-1', '{}', 'd', 1)", (slot_id,))
    connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                       " content_digest, created_at_ms) VALUES ('w', 'm-2', ?, 'k-2', '{}', 'd', 1)", (slot_id,))
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
                       " VALUES ('w', 's-gone', ?, 1, 'k-1', NULL, 'd', ?, 'current', 1, NULL)", (slot_id, "{}"))
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
                       " VALUES ('w', 's-keep', ?, 2, 'k-2', 'm-2', 'd', ?, 'current', 2, 's-gone')",
                       (slot_id, identity_payload("2026-12-01")))
    connection.execute("UPDATE day_slots SET success_snapshot_id='s-gone'")
    connection.close()
    store = Store(path)
    store.migrate()
    with store._lock:  # noqa: SLF001
        connection = store._conn()
        slot = connection.execute("SELECT success_snapshot_id FROM day_slots").fetchone()
        assert slot["success_snapshot_id"] is None  # s-gone was quarantined; the pointer is cleared
        keep = connection.execute("SELECT previous_snapshot_id FROM snapshots WHERE"
                                  " snapshot_id='s-keep'").fetchone()
        assert keep["previous_snapshot_id"] is None
        audit = connection.execute("SELECT subject_json FROM audit_log WHERE action='migrate_v2'").fetchone()
        repairs = json.loads(audit["subject_json"])["repairedPointers"]
        assert repairs["successSnapshot"] == 1 and repairs["previousSnapshot"] == 1
    store.close()


def _hand_migrate_like_the_old_buggy_v2(path) -> None:
    """Reproduce what the pre-M1.2 migration did: quarantine the orphan slot, then rebuild day_slots without
    copying slot_id, and commit schema_version 2."""
    from modules.recommendation.backend.store import DAY_SLOTS_V2, QUARANTINE_V1
    build_v1_store(path, orphan_slots={1})
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(QUARANTINE_V1)
    connection.execute("INSERT INTO quarantine_v1 (table_name, workspace_id, record_key_json, row_json, reason,"
                       " quarantined_at_ms) SELECT 'day_slots', workspace_id,"
                       " json_object('slot_id', slot_id), json_object('slot_id', slot_id), 'orphan', 1"
                       " FROM day_slots WHERE revision=9")
    connection.execute("DELETE FROM day_slots WHERE revision=9")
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
    connection.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    connection.close()


def test_a_v2_database_with_misbound_history_is_blocked_not_guessed(tmp_path):
    """A database the buggy v2 already migrated carries history bound to the wrong day slots. Opening it must be
    blocked with a report — no guessing, no deletion, no version bump."""
    path = tmp_path / "buggy-v2.sqlite3"
    _hand_migrate_like_the_old_buggy_v2(path)
    store = Store(path)
    with store._lock:  # noqa: SLF001
        connection = store._conn()
        before = {table: connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                  for table in ("day_slots", "attempts", "input_manifests", "snapshots")}
    with pytest.raises(DomainError) as blocked:
        store.migrate()
    assert blocked.value.code == "migration_corruption"
    assert blocked.value.details["issues"]  # the report names the mis-bound snapshots
    with store._lock:  # noqa: SLF001
        connection = store._conn()
        after = {table: connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                 for table in ("day_slots", "attempts", "input_manifests", "snapshots")}
        version = int(connection.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"])
    assert after == before  # nothing was changed, nothing was deleted
    assert version == 2  # the version did not advance
    store.close()


def test_a_consistent_v2_database_upgrades_to_v3_cleanly(tmp_path):
    """A database whose v2 state is self-consistent — including one written by the fixed migration — upgrades to
    v3: the revision-validation columns appear, cross-slot success pointers are cleared and the sequence floor is
    restored, all audited."""
    import modules.recommendation.backend.store as store_module

    original = dict(store_module.MIGRATIONS)
    path = tmp_path / "v2.sqlite3"
    try:
        # a database left at v2 by the previous release: remove every version newer than 2
        for newer in [v for v in store_module.MIGRATIONS if v > 2]:
            store_module.MIGRATIONS.pop(newer, None)
        build_v1_store(path, orphan_slots={1})
        store = Store(path)
        assert store.migrate() == 2
        with store._lock:  # noqa: SLF001
            connection = store._conn()
            slot_a = connection.execute("SELECT slot_id FROM day_slots ORDER BY slot_id LIMIT 1").fetchone()
            slot_b = connection.execute("SELECT slot_id FROM day_slots ORDER BY slot_id LIMIT 1 OFFSET 1").fetchone()
            snapshot = connection.execute("SELECT snapshot_id, slot_id FROM snapshots ORDER BY snapshot_id"
                                          " LIMIT 1").fetchone()
            assert snapshot["slot_id"] == slot_a["slot_id"]
            # a success pointer naming another slot's snapshot, one naming a missing snapshot, and a regressed
            # sequence: all three are safe repairs v3 applies
            connection.execute("UPDATE day_slots SET success_snapshot_id=? WHERE slot_id=?",
                               (snapshot["snapshot_id"], slot_b["slot_id"]))
            connection.execute("UPDATE day_slots SET success_snapshot_id='gone' WHERE slot_id=?",
                               (slot_a["slot_id"],))
            connection.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='day_slots'")
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
    store = Store(path)
    # the upgrade walks the full chain now (v3, then the schema v4 the M1 final round added); the v3 effects
    # asserted below are applied on the way and stay in place
    assert store.migrate() == 4
    with store._lock:  # noqa: SLF001
        connection = store._conn()
        columns = {row[1] for row in connection.execute("PRAGMA table_info(binding_revisions)").fetchall()}
        assert {"validation_json", "verified_at_ms"} <= columns
        repaired = connection.execute("SELECT success_snapshot_id FROM day_slots ORDER BY slot_id").fetchall()
        assert all(row["success_snapshot_id"] is None for row in repaired)
        sequence = connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()
        assert sequence is not None and int(sequence["seq"]) >= 5
        audit = connection.execute("SELECT subject_json FROM audit_log WHERE action='migrate_v3'").fetchone()
        repairs = json.loads(audit["subject_json"])["repairs"]
        assert repairs["foreignSuccessSnapshot"] == 1 and repairs["missingSuccessSnapshot"] == 1
    store.close()


# ── (二) P0: the budget applies only where it applies ───────────────────────────────────────────────────────────────


def test_monthly_non_rebalance_days_publish_under_the_budget(tmp_path):
    """A monthly strategy's no-event and skipped days, an empty watch list and a simulation day all publish under
    the #8 budget — they are not position publications and must not be blocked by the equal-weight rule."""
    store, config, slot_id = live_store(tmp_path, config=budgeted_config(0.0475, 0.05), channel=Channel.DECISION)
    no_event = publish(store, WORKSPACE, config, slot_id, channel=Channel.DECISION.value,
                       outcome=Outcome.NO_EVENT.value, targets=[], content={"inputs": ["day-1"]})
    skipped = publish(store, WORKSPACE, config, slot_id, channel=Channel.DECISION.value,
                      outcome=Outcome.SKIPPED.value, targets=[], content={"inputs": ["day-2"]})
    assert store.get_snapshot(WORKSPACE, no_event)["payload"]["outcome"] == Outcome.NO_EVENT.value
    assert store.get_snapshot(WORKSPACE, skipped)["payload"]["outcome"] == Outcome.SKIPPED.value

    watch_store, watch_config, watch_slot = live_store(tmp_path / "watch", config=budgeted_config(0.0475, 0.05))
    empty = publish(watch_store, WORKSPACE, watch_config, watch_slot, outcome=Outcome.EMPTY.value, targets=[],
                    content={"inputs": ["day-1"]})
    ranks_only = [{"instrumentId": f"vi2_{index:016d}", "rank": index, "score": round(1.0 / index, 9)}
                  for index in range(1, 6)]
    ranked = publish(watch_store, WORKSPACE, watch_config, watch_slot, targets=ranks_only,
                     content={"inputs": ["day-2"]})
    assert watch_store.get_snapshot(WORKSPACE, empty)["payload"]["outcome"] == Outcome.EMPTY.value
    ranked_payload = watch_store.get_snapshot(WORKSPACE, ranked)["payload"]
    assert ranked_payload["outcome"] == Outcome.SELECTED.value
    assert "targetCashWeight" not in ranked_payload  # the watch list carries no invented positions and no cash

    sim_config = BindingConfig(**{**binding_config().__dict__, "channels": frozenset({Channel.SIMULATION})})
    sim_store, sim_config, sim_slot = live_store(tmp_path / "sim", config=sim_config, channel=Channel.SIMULATION)
    updated = publish(sim_store, WORKSPACE, sim_config, sim_slot, channel=Channel.SIMULATION.value,
                      outcome=Outcome.UPDATED.value, events=[{"eventKey": "e1", "kind": "fill", "tsMs": 1}],
                      content={"inputs": ["day-1"]})
    assert sim_store.get_snapshot(WORKSPACE, updated)["payload"]["outcome"] == Outcome.UPDATED.value


def test_decided_publish_enforces_the_equal_weight_budget(tmp_path):
    """decision + decided with the original strategy's real targets is the one combination the budget rules:
    #8's real rule is 20 × 4.75% + 5% cash, and wrong counts, weights, cash or a short position all refuse."""
    store, config, slot_id = live_store(tmp_path, config=budgeted_config(0.0475, 0.05), channel=Channel.DECISION)
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    good = decided_body(config, targets=ranked_targets(20), cash=0.05)
    snapshot_id = store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, good,
                                         manifest_id=manifest_id)
    assert store.get_snapshot(WORKSPACE, snapshot_id)["payload"]["targetCashWeight"] == 0.05

    def refused(body: dict) -> None:
        attempt = validated_attempt(store, WORKSPACE, slot_id, key)
        with pytest.raises(DomainError) as error:
            store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt, key, body,
                                   manifest_id=manifest_id)
        assert error.value.code == "weight_budget_mismatch"

    refused(decided_body(config, targets=ranked_targets(19), cash=0.05))  # wrong target count
    refused(decided_body(config, targets=ranked_targets(21), cash=0.05))
    refused(decided_body(config, targets=[row | {"weight": 0.05} for row in ranked_targets(2)], cash=0.05))
    refused(decided_body(config, targets=ranked_targets(20), cash=0.5))  # wrong cash
    refused(decided_body(config, targets=ranked_targets(20), cash=None))  # missing real cash weight
    refused(decided_body(config, targets=[row | {"direction": "short"} for row in ranked_targets(1)], cash=0.05))


def test_explicit_liquidation_passes_under_its_own_rule(tmp_path):
    """An explicit original-strategy liquidation (decided, no targets, full cash) follows the liquidation rule,
    not the everyday equal-weight rule; a partial 'liquidation' is not one and refuses."""
    store, config, slot_id = live_store(tmp_path, config=budgeted_config(0.0475, 0.05), channel=Channel.DECISION)
    snapshot_id = publish(store, WORKSPACE, config, slot_id, channel=Channel.DECISION.value,
                          outcome=Outcome.DECIDED.value, decisionId="d-liq", decisionAt=1_765_000_000_000,
                          targets=[], targetCashWeight=1.0, content={"inputs": ["day-1"]})
    stored = store.get_snapshot(WORKSPACE, snapshot_id)
    assert stored["payload"]["targetCashWeight"] == 1.0 and not stored["payload"]["targets"]
    with pytest.raises(DomainError) as partial:
        publish(store, WORKSPACE, config, slot_id, channel=Channel.DECISION.value,
                outcome=Outcome.DECIDED.value, decisionId="d-partial", decisionAt=1_765_000_000_000,
                targets=[], targetCashWeight=0.5, content={"inputs": ["day-2"]})
    assert partial.value.code == "invalid_combination"


def test_budget_applies_only_to_the_decided_decision_combination():
    """The domain rule itself: watch ranks, empty lists, no_event, skipped and simulation are outside the budget's
    scope — no cash weight demanded, no positions invented."""
    from modules.recommendation.backend.domain import validate_snapshot_payload
    rule = {"kind": "long_only_equal", "weightEach": 0.0475, "cashWeight": 0.05}
    ranks_only = [{"instrumentId": f"vi2_{index:016d}", "rank": index, "score": 0.5} for index in range(1, 21)]
    decided = payload(binding_id="b", channel=Channel.DECISION.value, outcome=Outcome.DECIDED.value,
                      targets=ranked_targets(20))
    decided.update({"decisionId": "d1", "decisionAt": 1, "targetCashWeight": 0.05})
    validate_snapshot_payload(decided, budget_rule=rule)  # the applicable combination
    for body in (
        payload(binding_id="b", targets=ranks_only),  # watch: ranks and scores only
        payload(binding_id="b", outcome=Outcome.EMPTY.value),  # watch: proven empty
        payload(binding_id="b", channel=Channel.DECISION.value, outcome=Outcome.NO_EVENT.value),
        payload(binding_id="b", channel=Channel.DECISION.value, outcome=Outcome.SKIPPED.value),
        payload(binding_id="b", channel=Channel.SIMULATION.value, outcome=Outcome.UPDATED.value,
                events=[{"eventKey": "e", "kind": "fill", "tsMs": 1}]),
    ):
        validate_snapshot_payload(body, budget_rule=rule)


# ── (三) P0: idempotent retries must not collide on runtime metadata ────────────────────────────────────────────────


def test_manifest_retry_with_runtime_noise_reuses_the_original(tmp_path):
    """Two seals of one request differing only in observedAt/generatedAt/tookMs/attempt ids reuse the original
    manifest; the first sealed content is evidence and is never overwritten."""
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    first = {"inputs": ["v1"], "dataThrough": "2026-12-03T15:00:00+08:00",
             "observedAt": "2026-12-03T20:40:00+08:00"}
    manifest_id, digest = store.save_manifest(WORKSPACE, slot_id, key, first)
    retry = {"inputs": ["v1"], "dataThrough": "2026-12-03T15:00:00+08:00",
             "observedAt": "2026-12-03T21:12:00+08:00", "generatedAt": 1_765_000_000_000, "tookMs": 4211,
             "attemptId": "a-2", "jobId": "job-2"}
    again, again_digest = store.save_manifest(WORKSPACE, slot_id, key, retry)
    assert again == manifest_id and again_digest == digest
    stored = store.get_manifest(WORKSPACE, manifest_id)
    assert stored["content"]["observedAt"] == first["observedAt"]
    with pytest.raises(DomainError) as divergent:
        store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v2"]})
    assert divergent.value.code == "nondeterministic"


def test_publish_retry_with_runtime_noise_reuses_the_original_snapshot(tmp_path):
    """A republication whose payload differs only in runtime metadata returns the original snapshot, keeps the
    first publication's evidence intact, audits the reuse on the retry's attempt — and still refuses a changed
    business result, including a changed publishedAt."""
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    body = payload(binding_id=config.binding_id, targets=ranked_targets(2))
    body["observedAt"] = "2026-12-03T20:40:00+08:00"
    first_attempt = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    snapshot_id = store.publish_snapshot(WORKSPACE, slot_id, lease.token, first_attempt, key, body,
                                         manifest_id=manifest_id, notify=True)
    retry_attempt = validated_attempt(store, WORKSPACE, slot_id, key)
    noisy = {**body, "observedAt": "2026-12-03T21:12:00+08:00", "generatedAt": 1_765_000_000_000,
             "tookMs": 4211, "attemptId": "a-2", "jobId": "job-2"}
    assert store.publish_snapshot(WORKSPACE, slot_id, lease.token, retry_attempt, key, noisy,
                                  manifest_id=manifest_id) == snapshot_id
    stored = store.get_snapshot(WORKSPACE, snapshot_id)
    assert stored["payload"]["observedAt"] == body["observedAt"]  # first evidence kept, not overwritten
    with store._lock:  # noqa: SLF001
        count = store._conn().execute("SELECT COUNT(*) AS n FROM snapshots").fetchone()["n"]
        reuses = store._conn().execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='snapshot_reused'").fetchone()["n"]
    assert count == 1 and reuses == 1
    assert store.get_attempt(WORKSPACE, retry_attempt)["job_state"] == JobState.SUCCEEDED.value
    assert len(store.pending_outbox(WORKSPACE)) == 1  # the retry did not notify twice
    with pytest.raises(DomainError) as semantic:
        changed_attempt = validated_attempt(store, WORKSPACE, slot_id, key)
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, changed_attempt, key,
                               {**body, "targets": ranked_targets(3)}, manifest_id=manifest_id)
    assert semantic.value.code == "nondeterministic"
    with pytest.raises(DomainError) as republished:
        late_attempt = validated_attempt(store, WORKSPACE, slot_id, key)
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, late_attempt, key,
                               {**body, "publishedAt": "2026-12-03T21:12:00+08:00"}, manifest_id=manifest_id)
    assert republished.value.code == "nondeterministic"  # an input's publish time is semantic, not noise


def test_evidence_digest_and_result_digest_are_distinct():
    """Three concepts stay distinct: requestKey is the request identity, the evidence digest covers the full raw
    content, the result digest covers business-output semantics only."""
    from modules.recommendation.backend.domain import evidence_digest, result_digest
    body = {"inputs": ["v1"], "observedAt": "2026-12-03T20:40:00+08:00"}
    noisy = {"inputs": ["v1"], "observedAt": "2026-12-03T21:12:00+08:00"}
    assert evidence_digest(body) != evidence_digest(noisy)
    assert result_digest(body) == result_digest(noisy)
    assert result_digest({"inputs": ["v2"]}) != result_digest({"inputs": ["v1"]})
    assert request_key(body) == request_key(noisy)


# ── (四) the live and the candidate config are distinct reads ────────────────────────────────────────────────────────


def test_active_and_latest_configs_are_distinct_and_exactly_readable(tmp_path):
    """activeRevision=1 / currentRevision=2 must read back the revision-1 config as live and the revision-2 config
    as latest, and every recorded revision must be exactly readable for historical runs."""
    store = make_store(tmp_path)
    config = binding_config()
    store.create_binding(WORKSPACE, config)
    revised = BindingConfig(**{**config.__dict__, "source_digest": "d" * 64})
    store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=1, config=revised)
    state = store.get_binding(WORKSPACE, config.binding_id)
    assert state["currentRevision"] == 2 and state["activeRevision"] is None
    assert state["activeConfig"] is None and state["activeConfigDigest"] is None
    assert state["latestConfig"]["sourceDigest"] == "d" * 64
    assert state["latestConfigDigest"] == revised.digest()
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=None)
    state = store.get_binding(WORKSPACE, config.binding_id)
    assert state["activeRevision"] == 1
    assert state["activeConfig"]["sourceDigest"] == "a" * 64  # the live config is revision 1, not the candidate
    assert state["activeConfigDigest"] == config.digest()
    assert state["latestConfig"]["sourceDigest"] == "d" * 64
    exact_one = store.get_revision_config(WORKSPACE, config.binding_id, 1)
    assert exact_one["config"] == config.to_dict() and exact_one["configDigest"] == config.digest()
    exact_two = store.get_revision_config(WORKSPACE, config.binding_id, 2)
    assert exact_two["config"]["sourceDigest"] == "d" * 64
    with pytest.raises(DomainError) as absent:
        store.get_revision_config(WORKSPACE, config.binding_id, 9)
    assert absent.value.code == "not_found"


# ── (五) register first, validate historically, then enable ─────────────────────────────────────────────────────────


def test_disabled_binding_allows_only_explicit_historical_validation(tmp_path):
    """A newly registered, unenabled binding may run its own historical validation — but only when the run is
    explicitly marked as such, never as a live run, and never with a notification."""
    store = make_store(tmp_path)
    config = binding_config()
    store.create_binding(WORKSPACE, config)
    replay_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.WATCH,
                                    Mode.REPLAY)
    forward_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.WATCH,
                                     Mode.FORWARD)
    key = request_key("slot", SESSION.isoformat(), Mode.REPLAY.value)
    with pytest.raises(DomainError) as refused:
        store.acquire_lease(WORKSPACE, replay_slot, owner="worker-a", ttl_ms=1_000)
    assert refused.value.code == "binding_not_enabled"
    attempt_id = validated_attempt(store, WORKSPACE, replay_slot, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, replay_slot, key, {"inputs": ["v1"]})
    lease = store.acquire_lease(WORKSPACE, replay_slot, owner="worker-a", ttl_ms=10_000, explicit_validation=True)
    body = payload(binding_id=config.binding_id, mode=Mode.REPLAY.value, validity=Validity.HISTORICAL.value,
                   targets=ranked_targets(2))
    snapshot_id = store.publish_snapshot(WORKSPACE, replay_slot, lease.token, attempt_id, key, body,
                                         manifest_id=manifest_id, explicit_validation=True)
    assert store.get_snapshot(WORKSPACE, snapshot_id)["payload"]["validity"] == Validity.HISTORICAL.value
    assert store.pending_outbox(WORKSPACE) == []  # validation produces no live recommendation, no notification
    with pytest.raises(DomainError) as notifying:
        store.publish_snapshot(WORKSPACE, replay_slot, lease.token, attempt_id, key, body,
                               manifest_id=manifest_id, notify=True, explicit_validation=True)
    assert notifying.value.code == "notifications_forbidden"
    with pytest.raises(DomainError) as forward:
        store.acquire_lease(WORKSPACE, forward_slot, owner="worker-a", ttl_ms=1_000, explicit_validation=True)
    assert forward.value.code == "binding_not_enabled"  # validation is never a field run


def test_paused_binding_blocks_even_explicit_validation(tmp_path):
    """Pausing stops everything — a paused binding is not a validation window."""
    store, config, slot_id = live_store(tmp_path, mode=Mode.REPLAY)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    with pytest.raises(DomainError) as paused:
        store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=1_000, explicit_validation=True)
    assert paused.value.code == "binding_paused"


def test_activation_requires_recorded_technical_validation(tmp_path):
    """A revision becomes the live version only after its technical validation is recorded as passed; a failed
    validation leaves it a candidate, and its receipt stays exactly readable."""
    store = make_store(tmp_path)
    config = binding_config()
    store.create_binding(WORKSPACE, config)
    with pytest.raises(DomainError) as unverified:
        store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=None)
    assert unverified.value.code == "revision_unverified"
    with pytest.raises(DomainError) as absent:
        store.record_revision_validation(WORKSPACE, config.binding_id, 9, {"parity": "passed"})
    assert absent.value.code == "revision_not_found"
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "failed", "note": "mismatch"})
    with pytest.raises(DomainError) as failed:
        store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=None)
    assert failed.value.code == "revision_unverified"
    exact = store.get_revision_config(WORKSPACE, config.binding_id, 1)
    assert exact["validation"] == {"parity": "failed", "note": "mismatch"} and exact["verifiedAtMs"] is None
    store.record_revision_validation(WORKSPACE, config.binding_id, 1, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=None)
    assert store.get_binding(WORKSPACE, config.binding_id)["activeRevision"] == 1
