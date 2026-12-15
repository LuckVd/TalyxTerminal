"""Recommendation's own persistence: migrations, day slots, lease locks with fencing tokens, idempotent publication.

This store belongs to this module alone (its own data directory; never a Quant or Market database). Every read and
write carries the workspace: primary keys are composite ``(workspace_id, …)``, foreign keys are composite too, and a
row of another workspace is simply not found — it can never be returned, updated or joined into a result. Times are
UTC epoch milliseconds; the wall clock is injectable so tests and recovery code can drive it.

Threading model (M1.1): one connection opened with ``check_same_thread=False`` — the same model as chart, agent,
market and quant stores in this repository — guarded by an ``RLock`` around every transaction, WAL journal and a
``busy_timeout``. All methods are synchronous and safe to call from any thread; async callers must go through
``asyncio.to_thread`` (never run this on the event loop). Separate connections (separate ``Store`` instances, i.e.
separate processes) serialize through SQLite's write lock; leases and fencing tokens are only valid across
connections because they live in the database, not in memory.

Migrations (M1.2, M1 final): every version runs in its own transaction and its integrity is checked with
``foreign_key_check`` *inside that transaction* — a violation rolls the migration and the version bump back
together. A table rebuild copies primary ids verbatim (a renumbered day slot silently re-binds every attempt,
manifest and snapshot to the wrong day) and the AUTOINCREMENT sequence keeps the historical maximum so a retired
id is never reissued — and no stage may lower a ceiling the counter already knows, even when the surviving rows
never reached it. Schema v3 adds the recorded-validation gate for activations and settles the verdict on
databases the buggy pre-M1.2 v2 already touched: proven mis-binding blocks the store for manual review — nothing
is guessed, nothing is deleted. Schema v4 completes the snapshot→manifest citation as a full database-level
foreign key over workspace, manifest id, slot and request key. The live run (M1 final) is gated on the same
evidence at every step: a forward lease, heartbeat and publication each re-read the active revision's validation
receipt in their own transaction, and a re-recorded failed validation suspends the field run in the transaction
that records it — leases revoked, tokens bumped, history kept, explicit acts to return. M2-A.1 closes the three
remaining reviewer counter-examples: the startup verification (run on every open) stops an enabled binding whose
live revision carries no trusted validation evidence — a legacy library included — and retires the legacy field
lease and its fencing token; a technical validation failure revokes the *forward* leases only, leaving an
explicitly authorized replay/backfill lease running under its own authorization while a user pause still stops
everything; and every open re-derives the known day-slot id floor from the isolation records, so a counter that
already fell below a quarantined id never reissues that id. Recovery from either stop is the same explicit user
act: re-record a passed receipt, then enable — the failed revision stays the active one, no re-activation.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .domain import (
    RECONCILIATION_TARGETS,
    Activation,
    BindingConfig,
    Channel,
    DomainError,
    JobState,
    Mode,
    ReconciliationResolution,
    Validity,
    assert_run_allowed,
    assert_transition,
    canonical_json,
    content_digest,
    is_live_notification,
    result_digest,
    snapshot_summary,
    validate_snapshot_payload,
)

SCHEMA_V1 = """
    CREATE TABLE bindings (
        workspace_id TEXT NOT NULL, binding_id TEXT NOT NULL,
        current_revision INTEGER NOT NULL, activation TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL,
        PRIMARY KEY (workspace_id, binding_id));

    CREATE TABLE binding_revisions (
        workspace_id TEXT NOT NULL, binding_id TEXT NOT NULL, revision INTEGER NOT NULL,
        config_json TEXT NOT NULL, config_digest TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (workspace_id, binding_id, revision),
        FOREIGN KEY (workspace_id, binding_id) REFERENCES bindings (workspace_id, binding_id));

    CREATE TABLE day_slots (
        slot_id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        binding_id TEXT NOT NULL, revision INTEGER NOT NULL, market TEXT NOT NULL,
        session_date TEXT NOT NULL, channel TEXT NOT NULL, mode TEXT NOT NULL,
        success_snapshot_id TEXT, last_attempt_at_ms INTEGER,
        lease_owner TEXT, lease_token INTEGER NOT NULL DEFAULT 0, lease_expires_at_ms INTEGER,
        created_at_ms INTEGER NOT NULL,
        UNIQUE (workspace_id, slot_id),
        UNIQUE (workspace_id, binding_id, revision, market, session_date, channel, mode),
        FOREIGN KEY (workspace_id, binding_id) REFERENCES bindings (workspace_id, binding_id));

    CREATE TABLE attempts (
        workspace_id TEXT NOT NULL, attempt_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
        attempt_no INTEGER NOT NULL, request_key TEXT NOT NULL, correlation_key TEXT,
        job_id TEXT, run_id TEXT, job_state TEXT NOT NULL, stage TEXT, error_json TEXT,
        cancelled INTEGER NOT NULL DEFAULT 0,
        started_at_ms INTEGER NOT NULL, ended_at_ms INTEGER,
        PRIMARY KEY (workspace_id, attempt_id),
        UNIQUE (workspace_id, slot_id, attempt_no),
        FOREIGN KEY (workspace_id, slot_id) REFERENCES day_slots (workspace_id, slot_id));

    CREATE TABLE input_manifests (
        workspace_id TEXT NOT NULL, manifest_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
        request_key TEXT NOT NULL, content_json TEXT NOT NULL, content_digest TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (workspace_id, manifest_id),
        UNIQUE (workspace_id, slot_id, request_key),
        FOREIGN KEY (workspace_id, slot_id) REFERENCES day_slots (workspace_id, slot_id));

    CREATE TABLE snapshots (
        workspace_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
        revision_no INTEGER NOT NULL, request_key TEXT NOT NULL, manifest_id TEXT,
        content_digest TEXT NOT NULL, payload_json TEXT NOT NULL, validity TEXT NOT NULL,
        published_at_ms INTEGER NOT NULL, previous_snapshot_id TEXT,
        PRIMARY KEY (workspace_id, snapshot_id),
        UNIQUE (workspace_id, slot_id, revision_no),
        UNIQUE (workspace_id, slot_id, request_key),
        FOREIGN KEY (workspace_id, slot_id) REFERENCES day_slots (workspace_id, slot_id));

    CREATE TABLE snapshot_items (
        workspace_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, instrument_id TEXT NOT NULL,
        rank INTEGER, score REAL, weight REAL, direction TEXT, reason_codes_json TEXT,
        PRIMARY KEY (workspace_id, snapshot_id, instrument_id),
        FOREIGN KEY (workspace_id, snapshot_id) REFERENCES snapshots (workspace_id, snapshot_id));

    CREATE TABLE snapshot_events (
        workspace_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, event_key TEXT NOT NULL,
        kind TEXT NOT NULL, ts_ms INTEGER NOT NULL, payload_json TEXT NOT NULL,
        PRIMARY KEY (workspace_id, snapshot_id, event_key),
        FOREIGN KEY (workspace_id, snapshot_id) REFERENCES snapshots (workspace_id, snapshot_id));

    CREATE TABLE execution_events (
        workspace_id TEXT NOT NULL, event_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
        chain_id TEXT, native_id TEXT, kind TEXT NOT NULL, at_ms INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (workspace_id, event_id),
        FOREIGN KEY (workspace_id, snapshot_id) REFERENCES snapshots (workspace_id, snapshot_id));

    CREATE TABLE outbox (
        workspace_id TEXT NOT NULL, event_id TEXT NOT NULL, topic TEXT NOT NULL,
        payload_json TEXT NOT NULL, created_at_ms INTEGER NOT NULL, delivered_at_ms INTEGER,
        PRIMARY KEY (workspace_id, event_id));

    CREATE TABLE audit_log (
        audit_id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL,
        at_ms INTEGER NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, subject_json TEXT NOT NULL);
    """

# Schema v2 rebuilds day_slots and snapshots with the composite foreign keys the M1 tables were missing: a day slot
# must reference a real binding revision, and a published snapshot must reference the sealed input manifest of its
# own slot and request key.
DAY_SLOTS_V2 = """
    CREATE TABLE day_slots_v2 (
        slot_id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL, binding_id TEXT NOT NULL, revision INTEGER NOT NULL, market TEXT NOT NULL,
        session_date TEXT NOT NULL, channel TEXT NOT NULL, mode TEXT NOT NULL,
        success_snapshot_id TEXT, last_attempt_at_ms INTEGER,
        lease_owner TEXT, lease_token INTEGER NOT NULL DEFAULT 0, lease_expires_at_ms INTEGER,
        created_at_ms INTEGER NOT NULL,
        UNIQUE (workspace_id, slot_id),
        UNIQUE (workspace_id, binding_id, revision, market, session_date, channel, mode),
        FOREIGN KEY (workspace_id, binding_id) REFERENCES bindings (workspace_id, binding_id),
        FOREIGN KEY (workspace_id, binding_id, revision)
            REFERENCES binding_revisions (workspace_id, binding_id, revision))
    """

SNAPSHOTS_V2 = """
    CREATE TABLE snapshots_v2 (
        workspace_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
        revision_no INTEGER NOT NULL, request_key TEXT NOT NULL, manifest_id TEXT NOT NULL,
        content_digest TEXT NOT NULL, payload_json TEXT NOT NULL, validity TEXT NOT NULL,
        published_at_ms INTEGER NOT NULL, previous_snapshot_id TEXT,
        PRIMARY KEY (workspace_id, snapshot_id),
        UNIQUE (workspace_id, slot_id, revision_no),
        UNIQUE (workspace_id, slot_id, request_key),
        FOREIGN KEY (workspace_id, slot_id) REFERENCES day_slots (workspace_id, slot_id),
        FOREIGN KEY (workspace_id, slot_id, request_key)
            REFERENCES input_manifests (workspace_id, slot_id, request_key))
    """

QUARANTINE_V1 = """
    CREATE TABLE IF NOT EXISTS quarantine_v1 (
        quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
        table_name TEXT NOT NULL, workspace_id TEXT NOT NULL, record_key_json TEXT NOT NULL,
        row_json TEXT NOT NULL, reason TEXT NOT NULL, quarantined_at_ms INTEGER NOT NULL)
    """

# Schema v4 completes the manifest citation (M1 final): the four citation columns of a snapshot — workspace,
# manifest id, slot and request key — become one database-level foreign key, so a snapshot can only cite the
# sealed input manifest that really belongs to its own workspace, slot and request. The parent needs a matching
# unique key, so input_manifests is rebuilt with it; rows, digests and ids are copied verbatim.
INPUT_MANIFESTS_V4 = """
    CREATE TABLE input_manifests_v4 (
        workspace_id TEXT NOT NULL, manifest_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
        request_key TEXT NOT NULL, content_json TEXT NOT NULL, content_digest TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        PRIMARY KEY (workspace_id, manifest_id),
        UNIQUE (workspace_id, slot_id, request_key),
        UNIQUE (workspace_id, manifest_id, slot_id, request_key),
        FOREIGN KEY (workspace_id, slot_id) REFERENCES day_slots (workspace_id, slot_id))
    """

SNAPSHOTS_V4 = """
    CREATE TABLE snapshots_v4 (
        workspace_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, slot_id INTEGER NOT NULL,
        revision_no INTEGER NOT NULL, request_key TEXT NOT NULL, manifest_id TEXT NOT NULL,
        content_digest TEXT NOT NULL, payload_json TEXT NOT NULL, validity TEXT NOT NULL,
        published_at_ms INTEGER NOT NULL, previous_snapshot_id TEXT,
        PRIMARY KEY (workspace_id, snapshot_id),
        UNIQUE (workspace_id, slot_id, revision_no),
        UNIQUE (workspace_id, slot_id, request_key),
        FOREIGN KEY (workspace_id, slot_id) REFERENCES day_slots (workspace_id, slot_id),
        FOREIGN KEY (workspace_id, manifest_id, slot_id, request_key)
            REFERENCES input_manifests (workspace_id, manifest_id, slot_id, request_key))
    """

ORPHAN_SLOT_REASON = "v1 day slot whose binding revision does not exist in binding_revisions"
ORPHAN_SNAPSHOT_REASON = "v1 snapshot published without a sealed input manifest"
MISSING_MANIFEST_REASON = "v1 snapshot citing an input manifest that does not exist"
MISBOUND_MANIFEST_REASON = "v1 snapshot citing an input manifest of another slot or request key"
IDENTITY_REASON = "v1 snapshot whose payload cannot prove its day-slot identity"

# The payload keys that name the day slot a snapshot belongs to; the publish path enforces them, so they are what
# a mis-bound history betrays itself with.
_IDENTITY_FIELDS = ("bindingId", "bindingRevision", "market", "sessionDate", "channel", "mode")


@dataclass(frozen=True)
class Migration:
    """One schema version: either SQL statements or a Python function run inside one transaction."""

    version: int
    script: str | None = None
    apply: Callable[[sqlite3.Connection], None] | None = None


def _fix_sequence(connection: sqlite3.Connection, table: str, column: str, *, floor: int = 0) -> None:
    """Keep AUTOINCREMENT monotonic across a table rebuild: the new sequence is the maximum of the highest id
    still visible in the table, the ``floor`` the caller proved (quarantined rows included), and the ceiling the
    ``sqlite_sequence`` counter itself still carries — no stage of any migration may lower an already-known
    historical maximum, even when the surviving rows never reached it."""
    top = int(connection.execute(f"SELECT COALESCE(MAX({column}), 0) FROM {table}").fetchone()[0])
    counter = connection.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
    sequence = max(top, int(counter["seq"]) if counter else 0, floor)
    updated = connection.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?", (sequence, table)).rowcount
    if not updated:
        connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, sequence))


def _quarantine_rows(connection: sqlite3.Connection, table: str, rows: list[sqlite3.Row],
                     key_columns: list[str], reason: str, now: int) -> None:
    for row in rows:
        record = {column: row[column] for column in row.keys()}
        connection.execute(
            "INSERT INTO quarantine_v1 (table_name, workspace_id, record_key_json, row_json, reason,"
            " quarantined_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
            (table, str(record.get("workspace_id") or ""),
             json.dumps({column: record.get(column) for column in key_columns}, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":")),
             json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")), reason, now))


def _quarantine_snapshot(connection: sqlite3.Connection, snapshot: sqlite3.Row, reason: str, now: int) -> None:
    """Archive one snapshot with everything hanging off it, then remove it: old data is protected, never dropped."""
    workspace_id, snapshot_id = snapshot["workspace_id"], snapshot["snapshot_id"]
    for table in ("snapshot_items", "snapshot_events", "execution_events"):
        rows = connection.execute(f"SELECT * FROM {table} WHERE workspace_id=? AND snapshot_id=?",
                                  (workspace_id, snapshot_id)).fetchall()
        _quarantine_rows(connection, table, rows, ["workspace_id", "snapshot_id"], reason, now)
        connection.execute(f"DELETE FROM {table} WHERE workspace_id=? AND snapshot_id=?", (workspace_id, snapshot_id))
    _quarantine_rows(connection, "snapshots", [snapshot], ["workspace_id", "snapshot_id"], reason, now)
    connection.execute("DELETE FROM snapshots WHERE workspace_id=? AND snapshot_id=?", (workspace_id, snapshot_id))


def _quarantine_slot(connection: sqlite3.Connection, slot: sqlite3.Row, reason: str, now: int) -> None:
    workspace_id, slot_id = slot["workspace_id"], slot["slot_id"]
    for snapshot in connection.execute("SELECT * FROM snapshots WHERE workspace_id=? AND slot_id=?",
                                       (workspace_id, slot_id)).fetchall():
        _quarantine_snapshot(connection, snapshot, reason, now)
    for table in ("attempts", "input_manifests"):
        rows = connection.execute(f"SELECT * FROM {table} WHERE workspace_id=? AND slot_id=?",
                                  (workspace_id, slot_id)).fetchall()
        _quarantine_rows(connection, table, rows, ["workspace_id", "slot_id"], reason, now)
        connection.execute(f"DELETE FROM {table} WHERE workspace_id=? AND slot_id=?", (workspace_id, slot_id))
    _quarantine_rows(connection, "day_slots", [slot], ["workspace_id", "slot_id"], reason, now)
    connection.execute("DELETE FROM day_slots WHERE workspace_id=? AND slot_id=?", (workspace_id, slot_id))


def _snapshot_citation_reason(connection: sqlite3.Connection, snapshot: sqlite3.Row) -> str | None:
    """Why a snapshot cannot stay in the migrated tables, or ``None`` when its citation and identity hold: the
    manifest must exist and be the sealed manifest of this slot and request key, and the payload must prove the
    day slot it sits on."""
    manifest_id = snapshot["manifest_id"]
    if manifest_id is None:
        return ORPHAN_SNAPSHOT_REASON
    manifest = connection.execute(
        "SELECT slot_id, request_key FROM input_manifests WHERE workspace_id=? AND manifest_id=?",
        (snapshot["workspace_id"], manifest_id)).fetchone()
    if manifest is None:
        return MISSING_MANIFEST_REASON
    if int(manifest["slot_id"]) != int(snapshot["slot_id"]) or manifest["request_key"] != snapshot["request_key"]:
        return MISBOUND_MANIFEST_REASON
    slot = connection.execute(
        "SELECT binding_id, revision, market, session_date, channel, mode FROM day_slots WHERE workspace_id=?"
        " AND slot_id=?", (snapshot["workspace_id"], snapshot["slot_id"])).fetchone()
    if slot is None:
        return IDENTITY_REASON
    try:
        payload = json.loads(snapshot["payload_json"])
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return IDENTITY_REASON
    carried = {field: payload.get(field) for field in _IDENTITY_FIELDS}
    expected = {"bindingId": slot["binding_id"], "bindingRevision": slot["revision"], "market": slot["market"],
                "sessionDate": slot["session_date"], "channel": slot["channel"], "mode": slot["mode"]}
    if carried != expected:
        return IDENTITY_REASON
    return None


def _migrate_v2(connection: sqlite3.Connection) -> None:
    """v1 → v2: explicit active revisions, real revision references, mandatory manifest citations. Anything the new
    keys cannot accept is quarantined (kept row for row), never silently deleted. The rebuild copies every original
    ``slot_id`` verbatim (M1.2: a renumbered slot re-binds all child records to the wrong day) and the sequence
    keeps the historical maximum, so retired ids are never reissued."""
    now = int(time.time() * 1000)
    # The ids the old table has already handed out — quarantined slots included — must never be handed out again.
    sequence_row = connection.execute("SELECT seq FROM sqlite_sequence WHERE name='day_slots'").fetchone()
    sequence_floor = max(int(sequence_row["seq"]) if sequence_row else 0,
                         int(connection.execute("SELECT COALESCE(MAX(slot_id), 0) FROM day_slots").fetchone()[0]))
    connection.execute(QUARANTINE_V1)
    # 1. The active revision becomes an explicit act. v1 treated current_revision as the effective one, so existing
    #    rows keep running on what already ran; new candidates never activate themselves.
    columns = {row[1] for row in connection.execute("PRAGMA table_info(bindings)").fetchall()}
    if "active_revision" not in columns:
        connection.execute("ALTER TABLE bindings ADD COLUMN active_revision INTEGER")
    connection.execute("UPDATE bindings SET active_revision=current_revision WHERE active_revision IS NULL")
    # 2. Slots pointing at revisions that do not exist: quarantine the slot and everything hanging off it.
    doomed_slots = connection.execute(
        "SELECT * FROM day_slots WHERE NOT EXISTS (SELECT 1 FROM binding_revisions br WHERE"
        " br.workspace_id = day_slots.workspace_id AND br.binding_id = day_slots.binding_id"
        " AND br.revision = day_slots.revision)").fetchall()
    for slot in doomed_slots:
        _quarantine_slot(connection, slot, ORPHAN_SLOT_REASON, now)
    # 3. Rebuild day_slots with the composite foreign key (SQLite's documented rebuild procedure; the migration
    #    runner has disabled foreign keys around this transaction). The original slot ids are copied explicitly.
    slot_identity_before = {(row["workspace_id"], row["slot_id"]):
                            (row["binding_id"], row["revision"], row["market"], row["session_date"], row["channel"],
                             row["mode"]) for row in connection.execute("SELECT * FROM day_slots").fetchall()}
    connection.execute(DAY_SLOTS_V2)
    connection.execute(
        "INSERT INTO day_slots_v2 (slot_id, workspace_id, binding_id, revision, market, session_date, channel,"
        " mode, success_snapshot_id, last_attempt_at_ms, lease_owner, lease_token, lease_expires_at_ms,"
        " created_at_ms) SELECT slot_id, workspace_id, binding_id, revision, market, session_date, channel, mode,"
        " success_snapshot_id, last_attempt_at_ms, lease_owner, lease_token, lease_expires_at_ms, created_at_ms"
        " FROM day_slots")
    connection.execute("DROP TABLE day_slots")
    connection.execute("ALTER TABLE day_slots_v2 RENAME TO day_slots")
    _fix_sequence(connection, "day_slots", "slot_id", floor=sequence_floor)
    slot_identity_after = {(row["workspace_id"], row["slot_id"]):
                           (row["binding_id"], row["revision"], row["market"], row["session_date"], row["channel"],
                            row["mode"]) for row in connection.execute("SELECT * FROM day_slots").fetchall()}
    if slot_identity_before != slot_identity_after:
        raise DomainError(code="migration_identity_changed", message="the migration changed a day slot's business"
                              " identity", details={"slots": len(slot_identity_before)})
    # 4. Snapshots whose citation or identity does not hold are untraceable history: quarantine them, children
    #    included. This covers no manifest at all, a manifest that does not exist, a manifest of another slot or
    #    request key, and a payload that does not prove the slot it sits on.
    for snapshot in connection.execute("SELECT * FROM snapshots").fetchall():
        reason = _snapshot_citation_reason(connection, snapshot)
        if reason:
            _quarantine_snapshot(connection, snapshot, reason, now)
    # 5. Rebuild snapshots with manifest_id NOT NULL and the composite key into input_manifests.
    connection.execute(SNAPSHOTS_V2)
    connection.execute(
        "INSERT INTO snapshots_v2 (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id,"
        " content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
        " SELECT workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id, content_digest,"
        " payload_json, validity, published_at_ms, previous_snapshot_id FROM snapshots")
    connection.execute("DROP TABLE snapshots")
    connection.execute("ALTER TABLE snapshots_v2 RENAME TO snapshots")
    # 6. Quarantining leaves dangling pointers behind: clear them — a pointer is repaired by clearing, never by
    #    guessing a replacement target.
    repaired_pointers = {}
    repaired_pointers["successSnapshot"] = connection.execute(
        "UPDATE day_slots SET success_snapshot_id=NULL WHERE success_snapshot_id IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM snapshots s WHERE s.workspace_id = day_slots.workspace_id AND"
        " s.snapshot_id = day_slots.success_snapshot_id)").rowcount
    repaired_pointers["previousSnapshot"] = connection.execute(
        "UPDATE snapshots SET previous_snapshot_id=NULL WHERE previous_snapshot_id IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM snapshots s WHERE s.workspace_id = snapshots.workspace_id AND"
        " s.snapshot_id = snapshots.previous_snapshot_id)").rowcount
    counts = {row["table_name"]: row["n"] for row in connection.execute(
        "SELECT table_name, COUNT(*) AS n FROM quarantine_v1 GROUP BY table_name").fetchall()}
    connection.execute(
        "INSERT INTO audit_log (workspace_id, at_ms, actor, action, subject_json) VALUES ('', ?, 'migration',"
        " 'migrate_v2', ?)", (now, json.dumps({"quarantined": counts, "repairedPointers": repaired_pointers},
                                              ensure_ascii=False, sort_keys=True)))


def _migrate_v3(connection: sqlite3.Connection) -> None:
    """v2 → v3: the recorded-validation gate for activations, and the verdict on databases the buggy pre-M1.2 v2
    already migrated. Proven mis-binding blocks the store for manual review — no guessing, no deletion; the only
    automatic repairs are pointer clears and the sequence floor, both audited."""
    now = int(time.time() * 1000)
    connection.execute(QUARANTINE_V1)  # self-sufficient: v3 also runs on a database that never saw the fixed v2
    columns = {row[1] for row in connection.execute("PRAGMA table_info(binding_revisions)").fetchall()}
    if "validation_json" not in columns:
        connection.execute("ALTER TABLE binding_revisions ADD COLUMN validation_json TEXT")
    if "verified_at_ms" not in columns:
        connection.execute("ALTER TABLE binding_revisions ADD COLUMN verified_at_ms INTEGER")
    # 1. Verify every snapshot against its day slot and its manifest. A database migrated by the buggy v2 has its
    #    day slots renumbered while children kept the old ids: history is provably mis-bound and cannot be
    #    auto-repaired, so opening it is blocked.
    issues = []
    for snapshot in connection.execute(
            "SELECT workspace_id, snapshot_id, slot_id, request_key, manifest_id, payload_json FROM snapshots"
            ).fetchall():
        label = f"{snapshot['workspace_id']}/{snapshot['snapshot_id']}"
        slot = connection.execute(
            "SELECT binding_id, revision, market, session_date, channel, mode FROM day_slots WHERE workspace_id=?"
            " AND slot_id=?", (snapshot["workspace_id"], snapshot["slot_id"])).fetchone()
        try:
            payload = json.loads(snapshot["payload_json"])
        except ValueError:
            payload = None
        expected = ({"bindingId": slot["binding_id"], "bindingRevision": slot["revision"], "market": slot["market"],
                     "sessionDate": slot["session_date"], "channel": slot["channel"], "mode": slot["mode"]}
                    if slot is not None else None)
        carried = ({field: payload.get(field) for field in _IDENTITY_FIELDS} if isinstance(payload, dict) else None)
        if carried is not None and expected is not None and carried != expected:
            issues.append({"snapshot": label, "problem": "its payload names another day slot than the one it sits on"})
            continue
        manifest = connection.execute(
            "SELECT slot_id, request_key FROM input_manifests WHERE workspace_id=? AND manifest_id=?",
            (snapshot["workspace_id"], snapshot["manifest_id"])).fetchone()
        if manifest is None or int(manifest["slot_id"]) != int(snapshot["slot_id"]) \
                or manifest["request_key"] != snapshot["request_key"]:
            issues.append({"snapshot": label, "problem": "its input manifest cites another slot or request key"})
    if issues:
        raise DomainError(code="migration_corruption",
                          message="this database was migrated by the previous schema v2, whose rebuild renumbered"
                                  " day slots and mis-bound history; it is blocked for manual review — nothing was"
                                  " changed and nothing was deleted",
                          details={"issues": issues[:20], "total": len(issues)})
    # 2. Safe repairs only: clear pointers that name a missing or a foreign snapshot, and restore the sequence
    #    floor so ids of quarantined slots are never reissued.
    repairs = {}
    repairs["missingSuccessSnapshot"] = connection.execute(
        "UPDATE day_slots SET success_snapshot_id=NULL WHERE success_snapshot_id IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM snapshots s WHERE s.workspace_id = day_slots.workspace_id AND"
        " s.snapshot_id = day_slots.success_snapshot_id)").rowcount
    repairs["foreignSuccessSnapshot"] = connection.execute(
        "UPDATE day_slots SET success_snapshot_id=NULL WHERE success_snapshot_id IS NOT NULL AND EXISTS"
        " (SELECT 1 FROM snapshots s WHERE s.workspace_id = day_slots.workspace_id AND"
        " s.snapshot_id = day_slots.success_snapshot_id AND s.slot_id <> day_slots.slot_id)").rowcount
    repairs["previousSnapshot"] = connection.execute(
        "UPDATE snapshots SET previous_snapshot_id=NULL WHERE previous_snapshot_id IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM snapshots s WHERE s.workspace_id = snapshots.workspace_id AND"
        " s.snapshot_id = snapshots.previous_snapshot_id)").rowcount
    floor = 0
    for row in connection.execute("SELECT row_json FROM quarantine_v1 WHERE table_name='day_slots'").fetchall():
        try:
            floor = max(floor, int(json.loads(row["row_json"]).get("slot_id") or 0))
        except (ValueError, TypeError):
            continue
    _fix_sequence(connection, "day_slots", "slot_id", floor=floor)
    connection.execute(
        "INSERT INTO audit_log (workspace_id, at_ms, actor, action, subject_json) VALUES ('', ?, 'migration',"
        " 'migrate_v3', ?)", (now, json.dumps({"repairs": repairs, "sequenceFloor": floor},
                                              ensure_ascii=False, sort_keys=True)))


def _migrate_v4(connection: sqlite3.Connection) -> None:
    """v3 → v4: the manifest citation becomes a complete database-level foreign key. Until now a snapshot's
    ``(workspace_id, slot_id, request_key)`` reference proved only that some matching manifest exists — its
    ``manifest_id`` column itself was unconstrained, so a tampered or mis-bound citation read back as if it were
    true. The rebuilt tables bind all four citation columns together; neither table carries an AUTOINCREMENT id,
    so no sequence is at stake — and the known id floor is re-derived from the isolation records anyway, because
    a v3 database may carry a counter that already fell below a quarantined id (M2-A.1 problem C). A database
    whose stored citations do not hold (e.g. a snapshot citing a manifest of another slot or request key) refuses
    to migrate: the failure rolls back with the version bump, every row stays as it entered — history is never
    guessed into repair."""
    now = int(time.time() * 1000)
    floor = _recall_sequence_floor(connection)
    manifests = connection.execute("SELECT COUNT(*) AS n FROM input_manifests").fetchone()["n"]
    snapshots = connection.execute("SELECT COUNT(*) AS n FROM snapshots").fetchone()["n"]
    connection.execute(INPUT_MANIFESTS_V4)
    connection.execute(
        "INSERT INTO input_manifests_v4 (workspace_id, manifest_id, slot_id, request_key, content_json,"
        " content_digest, created_at_ms) SELECT workspace_id, manifest_id, slot_id, request_key, content_json,"
        " content_digest, created_at_ms FROM input_manifests")
    connection.execute("DROP TABLE input_manifests")
    connection.execute("ALTER TABLE input_manifests_v4 RENAME TO input_manifests")
    connection.execute(SNAPSHOTS_V4)
    connection.execute(
        "INSERT INTO snapshots_v4 (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id,"
        " content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
        " SELECT workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id, content_digest,"
        " payload_json, validity, published_at_ms, previous_snapshot_id FROM snapshots")
    connection.execute("DROP TABLE snapshots")
    connection.execute("ALTER TABLE snapshots_v4 RENAME TO snapshots")
    connection.execute(
        "INSERT INTO audit_log (workspace_id, at_ms, actor, action, subject_json) VALUES ('', ?, 'migration',"
        " 'migrate_v4', ?)", (now, json.dumps({"manifests": manifests, "snapshots": snapshots,
                                               "sequenceFloor": floor}, ensure_ascii=False, sort_keys=True)))


def _known_sequence_floor(connection: sqlite3.Connection) -> int:
    """The highest ``day_slots`` id this database can still *prove* was handed out: the ids recorded in the
    isolation (quarantine) archive count, because a quarantined row was a real row before it was archived. No
    evidence, no claim — a lost ceiling that nothing records is not invented here."""
    floor = 0
    try:
        rows = connection.execute("SELECT row_json FROM quarantine_v1 WHERE table_name='day_slots'").fetchall()
    except sqlite3.Error:
        return 0  # no isolation archive in this database: nothing is provable from it
    for row in rows:
        try:
            floor = max(floor, int(json.loads(row["row_json"]).get("slot_id") or 0))
        except (ValueError, TypeError):
            continue
    return floor


def _recall_sequence_floor(connection: sqlite3.Connection) -> int:
    """Re-derive the known ``day_slots`` id floor and raise the counter to it (never lower it): the maximum of the
    current ``sqlite_sequence`` value, the highest surviving primary key, and the provable floor from the isolation
    records. ``_fix_sequence`` is monotonic, so this is safe to repeat — a database upgraded by an earlier stage
    that had already lost the counter, and one damaged afterwards, are both repaired by the same code path."""
    floor = _known_sequence_floor(connection)
    _fix_sequence(connection, "day_slots", "slot_id", floor=floor)
    return floor


def _stop_unverified_live_bindings(connection: sqlite3.Connection, now: int) -> tuple[list[dict], int]:
    """Stop every binding that is enabled while its live revision's validation evidence is missing or
    self-inconsistent, and retire its forward leases and fencing tokens in the same transaction. A schema that
    does not carry the state yet (a v1/v2 database has no ``active_revision`` or evidence columns) has nothing
    to check."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(bindings)").fetchall()}
    revision_columns = {row[1] for row in connection.execute("PRAGMA table_info(binding_revisions)").fetchall()}
    if "active_revision" not in columns or "validation_json" not in revision_columns:
        return [], 0
    stopped: list[dict] = []
    revoked_total = 0
    rows = connection.execute(
        "SELECT b.workspace_id AS workspace_id, b.binding_id AS binding_id, b.active_revision AS revision,"
        " r.validation_json AS validation_json, r.verified_at_ms AS verified_at_ms FROM bindings b"
        " JOIN binding_revisions r ON r.workspace_id = b.workspace_id AND r.binding_id = b.binding_id"
        " AND r.revision = b.active_revision"
        " WHERE b.activation = ? AND b.active_revision IS NOT NULL", (Activation.ENABLED.value,)).fetchall()
    for row in rows:
        if _validation_passed(row["validation_json"], row["verified_at_ms"]):
            continue
        revoked = connection.execute(
            "UPDATE day_slots SET lease_token = lease_token + 1, lease_owner = NULL, lease_expires_at_ms = NULL"
            " WHERE workspace_id=? AND binding_id=? AND lease_owner IS NOT NULL AND mode=?",
            (row["workspace_id"], row["binding_id"], Mode.FORWARD.value)).rowcount
        connection.execute(
            "UPDATE bindings SET activation=?, updated_at_ms=? WHERE workspace_id=? AND binding_id=?",
            (Activation.DISABLED.value, now, row["workspace_id"], row["binding_id"]))
        stopped.append({"workspaceId": row["workspace_id"], "bindingId": row["binding_id"],
                        "revision": int(row["revision"]), "revokedForwardLeases": revoked})
        revoked_total += revoked
    return stopped, revoked_total


def _verify_persistent_state(connection: sqlite3.Connection, now: int) -> dict:
    """The startup verification, run on every open after the migrations (M2-A.1 problem A): a binding that is
    *enabled* while its live revision's validation evidence is missing or self-inconsistent is put into the
    explicit disabled state in the same transaction, and its forward leases are revoked with their fencing tokens
    retired — a legacy library (whose v3 activation predates recorded evidence) and a database that reached v4
    under earlier code get the same treatment, because both carry the same state. Re-recording a passed receipt
    afterwards revives nothing by itself: coming back is the explicit user act of enabling, and a fresh field run
    then takes a new, strictly larger token. The known sequence floor is re-checked by the same pass (problem C).
    Everything here is idempotent and audited only when it actually acts."""
    stopped, revoked_total = _stop_unverified_live_bindings(connection, now)
    floor = _recall_sequence_floor(connection)
    if not stopped:
        return {"disabledBindings": 0, "revokedForwardLeases": 0, "sequenceFloor": floor, "acted": False}
    connection.execute(
        "INSERT INTO audit_log (workspace_id, at_ms, actor, action, subject_json) VALUES ('', ?, 'migration',"
        " 'startup_verification', ?)",
        (now, json.dumps({"disabledBindings": len(stopped), "revokedForwardLeases": revoked_total,
                          "bindings": stopped, "sequenceFloor": floor},
                         ensure_ascii=False, sort_keys=True)))
    return {"disabledBindings": len(stopped), "revokedForwardLeases": revoked_total,
            "sequenceFloor": floor, "acted": True}


MIGRATIONS: dict[int, Migration] = {
    1: Migration(version=1, script=SCHEMA_V1),
    2: Migration(version=2, apply=_migrate_v2),
    3: Migration(version=3, apply=_migrate_v3),
    4: Migration(version=4, apply=_migrate_v4),
}


@dataclass(frozen=True)
class Lease:
    slot_id: int
    token: int
    expires_at_ms: int


def _default_now() -> int:
    return int(time.time() * 1000)


def _validation_passed(validation_json: str | None, verified_at_ms: int | None) -> bool:
    """Whether a revision's recorded validation evidence is *trusted*: the receipt and the stamp must agree. A
    stamp without a readable receipt, a receipt that is not a ``passed`` one, or a stamp on a failed receipt is
    treated exactly like absent evidence (M2-A.1: the state and the receipt must be self-consistent, and anything
    else fails safe). ``record_revision_validation`` writes both columns in one statement, so rows it wrote always
    agree; disagreeing rows are legacy or tampered data."""
    if verified_at_ms is None or not validation_json:
        return False
    try:
        receipt = json.loads(validation_json)
    except ValueError:
        return False
    return isinstance(receipt, dict) and receipt.get("parity") == "passed"


class Store:
    """Synchronous and thread-safe (one connection, ``check_same_thread=False``, an ``RLock`` per transaction);
    callers move blocking work off their event loop with ``asyncio.to_thread``."""

    def __init__(self, path: Path | str, *, now=None):
        self._path = Path(path)
        self._now = now or _default_now
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None
        self._closed = False

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exception) -> bool:
        self.close()
        return False

    # ── connection, migrations and lifecycle ───────────────────────────────────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        with self._lock:
            if self._closed:
                raise DomainError(code="store_closed", message="this store is closed")
            if self._connection is None:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(self._path, isolation_level=None, check_same_thread=False)
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")  # WAL stays consistent; writes stop waiting on disk
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA busy_timeout=5000")
                self._connection = connection
            return self._connection

    def close(self) -> None:
        """Close the connection idempotently. The module process exits without running cleanup (the SDK process
        ends with ``os._exit``), which is safe: WAL makes the on-disk state consistent across such exits."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._connection is not None:
                try:
                    self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass  # another live connection holds the WAL; closing is still correct
                self._connection.close()
                self._connection = None

    def migrate(self) -> int:
        """Apply pending migrations in order, each inside its own transaction (a failed version rolls back alone,
        everything already applied stays); returns the schema version in place. Foreign keys are disabled only
        around the migration transactions (SQLite's documented procedure for table rebuilds). Each version's
        integrity is checked with ``foreign_key_check`` *inside its own transaction*, before the version bump
        commits (M1.2): a violation raises, rolls the migration and the version back together, and the database
        stays at its previous version, untouched and retryable. After the migrations — on every open, whether or
        not any migration ran — the startup verification re-checks the state no schema version can vouch for: an
        enabled binding whose live revision lacks trusted validation evidence is stopped (legacy libraries,
        M2-A.1), and the known day-slot id floor is re-derived from the isolation records (M2-A.1)."""
        with self._lock:
            connection = self._conn()
            connection.execute("PRAGMA foreign_keys=OFF")
            try:
                with self._tx() as tx:
                    tx.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    row = tx.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                    current = int(row["value"]) if row else 0
                for migration in sorted(MIGRATIONS.values(), key=lambda item: item.version):
                    if migration.version <= current:
                        continue
                    with self._tx() as tx:
                        if migration.script is not None:
                            for statement in migration.script.split(";"):
                                if statement.strip():
                                    tx.execute(statement)
                        elif migration.apply is not None:
                            migration.apply(tx)
                        else:
                            raise DomainError(code="invalid_input", message="a migration has neither script nor"
                                                  " apply", details={"version": migration.version})
                        violations = tx.execute("PRAGMA foreign_key_check").fetchall()
                        if violations:
                            sample = [{"table": row[0], "row": row[1], "referredTable": row[2], "referredRow": row[3]}
                                      for row in violations[:5]]
                            raise DomainError(code="migration_fk_violation", message="the migration left broken"
                                                  " foreign keys; it rolled back with the version bump",
                                                  details={"violations": len(violations), "sample": sample})
                        tx.execute(
                            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(migration.version),))
                    current = migration.version
                if current >= 3:  # v3 introduced the evidence columns the verification reads; earlier schemas
                    # cannot carry the state it looks for (a v1/v2 database has no validation columns at all)
                    with self._tx() as tx:  # the startup verification: idempotent, audited when it acts
                        _verify_persistent_state(tx, self._now())
            finally:
                connection.execute("PRAGMA foreign_keys=ON")
            return current

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        connection = self._conn()
        with self._lock:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    # ── row helpers ────────────────────────────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _row(row: sqlite3.Row | None, *, code: str, what: str) -> sqlite3.Row:
        if row is None:
            raise DomainError(code=code, message="no such record in this workspace", details={"what": what})
        return row

    def _binding(self, connection: sqlite3.Connection, workspace_id: str, binding_id: str) -> sqlite3.Row:
        return self._row(
            connection.execute("SELECT * FROM bindings WHERE workspace_id=? AND binding_id=?",
                               (workspace_id, binding_id)).fetchone(),
            code="not_found", what="binding")

    def _slot(self, connection: sqlite3.Connection, workspace_id: str, slot_id: int) -> sqlite3.Row:
        return self._row(
            connection.execute("SELECT * FROM day_slots WHERE workspace_id=? AND slot_id=?",
                               (workspace_id, slot_id)).fetchone(),
            code="not_found", what="day slot")

    def _assert_revision_runnable(self, connection: sqlite3.Connection, workspace_id: str,
                                  slot: sqlite3.Row, *, explicit_validation: bool = False) -> \
            tuple[sqlite3.Row, BindingConfig]:
        """The gate every lease, heartbeat and publication passes inside its own transaction: the run kind is
        allowed for the binding's activation (a live forward run needs an enabled binding; on a disabled binding
        only an explicitly authorized historical validation may run a replay or backfill), a forward slot runs
        only on the binding's active revision whose technical validation is still recorded as passed, and the
        channel is enabled there. The validation evidence is re-read here — an activation-time check alone cannot
        keep a live run honest after its revision's validation was later re-recorded as failed."""
        binding = self._binding(connection, workspace_id, slot["binding_id"])
        assert_run_allowed(Activation(binding["activation"]), Mode(slot["mode"]),
                           explicit_validation=explicit_validation)
        mode = Mode(slot["mode"])
        if mode is Mode.FORWARD and not explicit_validation:
            active = binding["active_revision"]
            if active is None or int(active) != int(slot["revision"]):
                raise DomainError(code="revision_not_active",
                                  message="forward runs only on the binding's active revision; candidates run as"
                                          " replay or backfill",
                                  details={"slotRevision": slot["revision"], "activeRevision": active})
        revision_row = connection.execute(
            "SELECT config_json, validation_json, verified_at_ms FROM binding_revisions WHERE workspace_id=?"
            " AND binding_id=? AND revision=?",
            (workspace_id, slot["binding_id"], slot["revision"])).fetchone()
        if revision_row is None:  # belt and braces: the composite foreign key already refuses this
            raise DomainError(code="revision_not_found", message="the slot's revision does not exist")
        config = BindingConfig.from_dict(json.loads(revision_row["config_json"]))
        if Channel(slot["channel"]) not in config.channels:
            raise DomainError(code="channel_not_enabled", message="this revision does not enable this channel",
                              details={"channel": slot["channel"]})
        if mode is Mode.FORWARD and not _validation_passed(revision_row["validation_json"],
                                                           revision_row["verified_at_ms"]):
            if explicit_validation and binding["activation"] != Activation.ENABLED.value:
                code = ("binding_not_enabled" if binding["activation"] == Activation.DISABLED.value
                        else "revision_unverified")
                raise DomainError(code=code,
                                  message="an unverified revision has no one-off manual forward permission")
            raise DomainError(code="revision_unverified",
                              message="the live revision's technical validation is not recorded as passed;"
                                      " forward runs are suspended until it is re-validated and explicitly"
                                      " restored",
                              details={"revision": slot["revision"]})
        return binding, config

    def _revoke_binding_leases(self, connection: sqlite3.Connection, workspace_id: str, binding_id: str, *,
                               modes: frozenset[str] | None = None) -> int:
        """Revoke a binding's live leases and bump the fencing tokens, so an in-flight worker's heartbeat and
        publication fail even if the binding is enabled again immediately afterwards. ``modes`` narrows the
        revocation to specific run kinds: a *technical* loss of the live revision's validation revokes the forward
        (field) leases only (M2-A.1 problem B) — an explicitly authorized replay or backfill lease is a historical
        task the user asked for, and it is not collateral damage of a validation failure. The unconditional forms
        keep their semantics: a user pause or disable, and a live-version switch, stop everything.
        """
        where = " WHERE workspace_id=? AND binding_id=? AND lease_owner IS NOT NULL"
        parameters: list = [workspace_id, binding_id]
        if modes is not None:
            marks = ", ".join("?" for _ in modes)
            where += f" AND mode IN ({marks})"
            parameters.extend(sorted(modes))
        cursor = connection.execute(
            "UPDATE day_slots SET lease_token = lease_token + 1, lease_owner = NULL, lease_expires_at_ms = NULL"
            + where, parameters)
        return cursor.rowcount

    # ── bindings, immutable revisions, activation ──────────────────────────────────────────────────────────────────

    def create_binding(self, workspace_id: str, config: BindingConfig) -> int:
        """Register a binding at revision 1, always disabled and with no active revision: enabling and activating
        are explicit later acts."""
        digest = config.digest()
        now = self._now()
        with self._tx() as connection:
            found = connection.execute("SELECT 1 FROM bindings WHERE workspace_id=? AND binding_id=?",
                                       (workspace_id, config.binding_id)).fetchone()
            if found:
                raise DomainError(code="conflict", message="this binding id already exists in the workspace",
                                  details={"bindingId": config.binding_id})
            connection.execute(
                "INSERT INTO bindings (workspace_id, binding_id, current_revision, activation, created_at_ms,"
                " updated_at_ms) VALUES (?, ?, 1, ?, ?, ?)",
                (workspace_id, config.binding_id, Activation.DISABLED.value, now, now))
            connection.execute(
                "INSERT INTO binding_revisions (workspace_id, binding_id, revision, config_json, config_digest,"
                " created_at_ms) VALUES (?, ?, 1, ?, ?, ?)",
                (workspace_id, config.binding_id, canonical_json(config.to_dict()), digest, now))
            self._audit(connection, workspace_id, "create_binding", {"bindingId": config.binding_id, "revision": 1})
        return 1

    def add_binding_revision(self, workspace_id: str, binding_id: str, expected_current_revision: int,
                             config: BindingConfig) -> int:
        """Append the next immutable candidate revision behind a CAS on the binding's newest revision. The candidate
        never activates itself: the previously active revision keeps running until ``activate_revision`` switches."""
        if config.binding_id != binding_id:
            raise DomainError(code="invalid_input", message="config belongs to another bindingId")
        now = self._now()
        with self._tx() as connection:
            binding = self._binding(connection, workspace_id, binding_id)
            if binding["current_revision"] != expected_current_revision:
                raise DomainError(code="stale_revision",
                                  message="current revision changed; base the candidate on the newest one",
                                  details={"expected": expected_current_revision,
                                           "current": binding["current_revision"]})
            revision = expected_current_revision + 1
            connection.execute(
                "INSERT INTO binding_revisions (workspace_id, binding_id, revision, config_json, config_digest,"
                " created_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
                (workspace_id, binding_id, revision, canonical_json(config.to_dict()), config.digest(), now))
            connection.execute(
                "UPDATE bindings SET current_revision=?, updated_at_ms=? WHERE workspace_id=? AND binding_id=?",
                (revision, now, workspace_id, binding_id))
            self._audit(connection, workspace_id, "add_binding_revision",
                        {"bindingId": binding_id, "revision": revision})
        return revision

    def record_revision_validation(self, workspace_id: str, binding_id: str, revision: int, receipt: dict, *,
                                   actor: str = "recommendation") -> dict:
        """Record a revision's technical validation receipt (M1.2 provides the storage gate; M2 computes the real
        receipt from historical parity runs). Only a receipt whose ``parity`` is ``passed`` marks the revision
        eligible to become the binding's live version; recording again replaces the receipt and is audited.

        A failing receipt for the revision that is currently the binding's live version suspends the field run in
        the same transaction: the live (forward) leases are revoked and their fencing tokens retired, the binding
        is set back to disabled, and no new forward run starts. An explicitly authorized replay/backfill lease is a
        historical task and is not collateral damage (M2-A.1 problem B); a user pause or disable still stops
        everything. This deletes no history — published snapshots stay exactly as they are — and it does not touch
        a failing candidate revision that is not live. Coming back requires the explicit acts of re-validating as
        passed and enabling the binding; the failed revision is still the active one, so re-activation is not part
        of the requirement (M2-A.1: the recovery acts are stated here, in the audit trail and in the report, and
        they are the same for the legacy-upgrade path)."""
        if not isinstance(receipt, dict) or not receipt:
            raise DomainError(code="invalid_input", message="a validation receipt is a non-empty object")
        now = self._now()
        with self._tx() as connection:
            found = connection.execute(
                "SELECT verified_at_ms FROM binding_revisions WHERE workspace_id=? AND binding_id=? AND revision=?",
                (workspace_id, binding_id, revision)).fetchone()
            if found is None:
                raise DomainError(code="revision_not_found", message="cannot validate a revision that does not"
                                      " exist", details={"revision": revision})
            verified_at = now if receipt.get("parity") == "passed" else None
            connection.execute(
                "UPDATE binding_revisions SET validation_json=?, verified_at_ms=? WHERE workspace_id=? AND"
                " binding_id=? AND revision=?",
                (canonical_json(receipt), verified_at, workspace_id, binding_id, revision))
            live_suspension: dict = {}
            binding = connection.execute("SELECT active_revision FROM bindings WHERE workspace_id=? AND"
                                         " binding_id=?", (workspace_id, binding_id)).fetchone()
            active = int(binding["active_revision"]) if binding["active_revision"] is not None else None
            if verified_at is None and active == revision:
                # The live revision's evidence is gone: the field run stops in this same transaction — forward
                # leases revoked and their tokens retired, the binding back to disabled. Only the field run is
                # revoked: an explicitly authorized replay/backfill lease is a historical task the user asked for
                # (M2-A.1 problem B) and keeps running under its own authorization. History is untouched; a failing
                # candidate that is not live changes nothing. Returning to live is an explicit enable (the live
                # revision is still the active one — no re-activation is needed).
                revoked = self._revoke_binding_leases(connection, workspace_id, binding_id,
                                                      modes=frozenset({Mode.FORWARD.value}))
                connection.execute(
                    "UPDATE bindings SET activation=?, updated_at_ms=? WHERE workspace_id=? AND binding_id=?",
                    (Activation.DISABLED.value, now, workspace_id, binding_id))
                live_suspension = {"liveLeasesRevoked": revoked, "liveSuspended": True,
                                   "activation": Activation.DISABLED.value,
                                   "revokedModes": [Mode.FORWARD.value]}
            self._audit(connection, workspace_id, "record_revision_validation",
                        {"bindingId": binding_id, "revision": revision, "parity": receipt.get("parity"),
                         "verified": verified_at is not None, **live_suspension}, actor=actor)
        return {"revision": revision, "verifiedAtMs": verified_at, **live_suspension}

    def activate_revision(self, workspace_id: str, binding_id: str, revision: int, *,
                          expected_active_revision: int | None) -> int:
        """Make one existing, technically validated revision the binding's active (live) revision behind a CAS,
        revoking every live lease of the binding: switching versions kills in-flight workers' tokens. An
        unverified revision stays a candidate — it can never become the live version."""
        now = self._now()
        with self._tx() as connection:
            binding = self._binding(connection, workspace_id, binding_id)
            current_active = int(binding["active_revision"]) if binding["active_revision"] is not None else None
            if current_active != expected_active_revision:
                raise DomainError(code="stale_revision", message="the active revision changed; read it again",
                                  details={"expected": expected_active_revision, "current": current_active})
            revision_row = connection.execute(
                "SELECT validation_json, verified_at_ms FROM binding_revisions WHERE workspace_id=? AND"
                " binding_id=? AND revision=?",
                (workspace_id, binding_id, revision)).fetchone()
            if revision_row is None:
                raise DomainError(code="revision_not_found", message="cannot activate a revision that does not"
                                      " exist", details={"revision": revision})
            if revision_row["verified_at_ms"] is None or not _validation_passed(revision_row["validation_json"],
                                                                                revision_row["verified_at_ms"]):
                raise DomainError(code="revision_unverified",
                                  message="a revision becomes the live version only after its technical"
                                          " validation is recorded as passed",
                                  details={"revision": revision})
            connection.execute(
                "UPDATE bindings SET active_revision=?, updated_at_ms=? WHERE workspace_id=? AND binding_id=?",
                (revision, now, workspace_id, binding_id))
            revoked = self._revoke_binding_leases(connection, workspace_id, binding_id)
            self._audit(connection, workspace_id, "activate_revision",
                        {"bindingId": binding_id, "revision": revision, "revokedLeases": revoked})
        return revision

    def set_activation(self, workspace_id: str, binding_id: str, expected_current_revision: int,
                       activation: Activation) -> None:
        """Start or stop the binding. Enabling needs an active revision; pausing or disabling revokes every live
        lease and bumps the fencing tokens, so nothing already in flight can publish."""
        now = self._now()
        with self._tx() as connection:
            binding = self._binding(connection, workspace_id, binding_id)
            if binding["current_revision"] != expected_current_revision:
                raise DomainError(code="stale_revision", message="current revision changed; read it again",
                                  details={"expected": expected_current_revision,
                                           "current": binding["current_revision"]})
            if activation is Activation.ENABLED:
                if binding["active_revision"] is None:
                    raise DomainError(code="no_active_revision",
                                      message="enabling needs an active revision; activate one first")
                active_row = connection.execute(
                    "SELECT validation_json, verified_at_ms FROM binding_revisions WHERE workspace_id=? AND"
                    " binding_id=? AND revision=?",
                    (workspace_id, binding_id, binding["active_revision"])).fetchone()
                if active_row is None or not _validation_passed(active_row["validation_json"],
                                                                active_row["verified_at_ms"]):
                    raise DomainError(code="revision_unverified",
                                      message="enabling re-checks the live revision's technical validation;"
                                              " it is not recorded as passed, so the binding stays stopped",
                                      details={"revision": binding["active_revision"]})
            connection.execute(
                "UPDATE bindings SET activation=?, updated_at_ms=? WHERE workspace_id=? AND binding_id=?",
                (activation.value, now, workspace_id, binding_id))
            revoked = 0
            if activation is not Activation.ENABLED:
                revoked = self._revoke_binding_leases(connection, workspace_id, binding_id)
            self._audit(connection, workspace_id, "set_activation",
                        {"bindingId": binding_id, "activation": activation.value, "revokedLeases": revoked})

    def get_binding(self, workspace_id: str, binding_id: str) -> dict:
        """The binding's state with its two configs kept strictly apart (M1.2): ``activeConfig`` is the one live
        version's config — the only one a field run may act on — and ``latestConfig`` is the newest candidate's.
        An immutable revision is read exactly with ``get_revision_config``."""
        with self._lock:
            connection = self._conn()
            binding = self._binding(connection, workspace_id, binding_id)
            latest = connection.execute(
                "SELECT config_json, config_digest FROM binding_revisions WHERE workspace_id=? AND binding_id=?"
                " AND revision=?", (workspace_id, binding_id, binding["current_revision"])).fetchone()
            active_revision = binding["active_revision"]
            active = None
            if active_revision is not None:
                active = connection.execute(
                    "SELECT config_json, config_digest FROM binding_revisions WHERE workspace_id=? AND binding_id=?"
                    " AND revision=?", (workspace_id, binding_id, active_revision)).fetchone()
            return {"bindingId": binding_id, "activation": binding["activation"],
                    "currentRevision": int(binding["current_revision"]),
                    "activeRevision": int(active_revision) if active_revision is not None else None,
                    "latestConfig": json.loads(latest["config_json"]),
                    "latestConfigDigest": latest["config_digest"],
                    "activeConfig": json.loads(active["config_json"]) if active else None,
                    "activeConfigDigest": active["config_digest"] if active else None}

    def get_revision_config(self, workspace_id: str, binding_id: str, revision: int) -> dict:
        """Read one immutable revision exactly — the historical run path: config, digest, validation receipt."""
        with self._lock:
            row = self._row(
                self._conn().execute(
                    "SELECT revision, config_json, config_digest, validation_json, verified_at_ms FROM"
                    " binding_revisions WHERE workspace_id=? AND binding_id=? AND revision=?",
                    (workspace_id, binding_id, revision)).fetchone(),
                code="not_found", what="binding revision")
            return {"bindingId": binding_id, "revision": int(row["revision"]),
                    "config": json.loads(row["config_json"]), "configDigest": row["config_digest"],
                    "validation": json.loads(row["validation_json"]) if row["validation_json"] else None,
                    "verifiedAtMs": row["verified_at_ms"]}

    def list_bindings(self, workspace_id: str) -> list[dict]:
        with self._lock:
            connection = self._conn()
            rows = connection.execute(
                "SELECT binding_id, current_revision, active_revision, activation FROM bindings WHERE"
                " workspace_id=? ORDER BY created_at_ms, binding_id", (workspace_id,)).fetchall()
            return [{"bindingId": row["binding_id"], "currentRevision": row["current_revision"],
                     "activeRevision": row["active_revision"], "activation": row["activation"]} for row in rows]

    # ── day slots, leases and fencing ──────────────────────────────────────────────────────────────────────────────

    def ensure_slot(self, workspace_id: str, binding_id: str, revision: int, market: str, session_date: date,
                    channel: Channel, mode: Mode) -> int:
        """The slot for one (binding, revision, market, day, channel, mode); creating it is idempotent and starts
        nothing. The slot's revision must be a real binding revision — the composite foreign key refuses the rest."""
        identity = (binding_id, revision, market, session_date.isoformat(), channel.value, mode.value)
        now = self._now()
        with self._tx() as connection:
            self._binding(connection, workspace_id, binding_id)
            found = connection.execute(
                "SELECT slot_id FROM day_slots WHERE workspace_id=? AND binding_id=? AND revision=? AND market=?"
                " AND session_date=? AND channel=? AND mode=?", (workspace_id, *identity)).fetchone()
            if found:
                return int(found["slot_id"])
            try:
                cursor = connection.execute(
                    "INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                    " mode, created_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (workspace_id, *identity, now))
            except sqlite3.IntegrityError as error:
                raise DomainError(code="revision_not_found",
                                  message="the slot's revision does not exist in binding_revisions",
                                  details={"revision": identity[1]}) from error
            slot_id = int(cursor.lastrowid)
            self._audit(connection, workspace_id, "ensure_slot",
                        {"bindingId": binding_id, "sessionDate": identity[3], "channel": identity[4]})
            return slot_id

    def acquire_lease(self, workspace_id: str, slot_id: int, owner: str, ttl_ms: int, *,
                      explicit_validation: bool = False) -> Lease:
        """Take the slot's short-term lease and bump its fencing token. A live lease held by someone else refuses;
        an expired one (a crashed worker) is taken over with a strictly larger token. The run kind must be allowed
        for the binding's activation, a forward slot must run on the active revision, and the channel must be
        enabled there. ``explicit_validation`` is the manual authorization that lets an unenabled binding run its
        own historical validation (replay/backfill only); automatic schedulers never pass it."""
        if ttl_ms <= 0:
            raise DomainError(code="invalid_input", message="lease ttl must be positive")
        now = self._now()
        with self._tx() as connection:
            slot = self._slot(connection, workspace_id, slot_id)
            self._assert_revision_runnable(connection, workspace_id, slot, explicit_validation=explicit_validation)
            if slot["lease_owner"] and slot["lease_expires_at_ms"] is not None and slot["lease_expires_at_ms"] > now:
                raise DomainError(code="lease_busy", message="another worker holds a live lease on this slot",
                                  details={"owner": slot["lease_owner"], "expiresAt": slot["lease_expires_at_ms"]})
            token = int(slot["lease_token"] or 0) + 1
            expires = now + ttl_ms
            connection.execute(
                "UPDATE day_slots SET lease_owner=?, lease_token=?, lease_expires_at_ms=?, last_attempt_at_ms=?"
                " WHERE workspace_id=? AND slot_id=?", (owner, token, expires, now, workspace_id, slot_id))
            return Lease(slot_id=slot_id, token=token, expires_at_ms=expires)

    def heartbeat_lease(self, workspace_id: str, slot_id: int, token: int, ttl_ms: int, *, attempt_id: str,
                        explicit_validation: bool = False) -> Lease:
        """Renew a lease. The final gate rechecks the binding state, the active revision, the channel, the fencing
        token and the attempt's cancel flag — a paused or switched binding cannot be heartbeated past its
        revocation, and the validation authorization must still be present."""
        now = self._now()
        with self._tx() as connection:
            slot = self._fenced_slot(connection, workspace_id, slot_id, token)
            self._assert_revision_runnable(connection, workspace_id, slot, explicit_validation=explicit_validation)
            self._assert_attempt_not_cancelled(connection, workspace_id, slot_id, attempt_id)
            expires = now + ttl_ms
            connection.execute(
                "UPDATE day_slots SET lease_expires_at_ms=? WHERE workspace_id=? AND slot_id=?",
                (expires, workspace_id, slot_id))
            return Lease(slot_id=slot_id, token=token, expires_at_ms=expires)

    def release_lease(self, workspace_id: str, slot_id: int, token: int) -> None:
        with self._tx() as connection:
            self._fenced_slot(connection, workspace_id, slot_id, token)
            connection.execute(
                "UPDATE day_slots SET lease_owner=NULL, lease_expires_at_ms=NULL WHERE workspace_id=? AND slot_id=?",
                (workspace_id, slot_id))

    def _fenced_slot(self, connection: sqlite3.Connection, workspace_id: str, slot_id: int,
                     token: int) -> sqlite3.Row:
        slot = self._slot(connection, workspace_id, slot_id)
        if int(slot["lease_token"] or 0) != token or not slot["lease_owner"]:
            raise DomainError(code="lease_stale", message="this lease token is not the slot's current one",
                              details={"token": token})
        if slot["lease_expires_at_ms"] is None or slot["lease_expires_at_ms"] <= self._now():
            raise DomainError(code="lease_expired", message="this lease has expired",
                              details={"expiresAt": slot["lease_expires_at_ms"]})
        return slot

    def _assert_attempt_not_cancelled(self, connection: sqlite3.Connection, workspace_id: str, slot_id: int,
                                      attempt_id: str) -> None:
        attempt = self._row(
            connection.execute("SELECT * FROM attempts WHERE workspace_id=? AND attempt_id=?",
                               (workspace_id, attempt_id)).fetchone(), code="not_found", what="attempt")
        if int(attempt["slot_id"]) != int(slot_id):
            raise DomainError(code="attempt_mismatch", message="this attempt belongs to another slot")
        if int(attempt["cancelled"] or 0):
            raise DomainError(code="attempt_cancelled", message="this attempt was cancelled")

    # ── attempts ───────────────────────────────────────────────────────────────────────────────────────────────────

    def record_attempt(self, workspace_id: str, slot_id: int, request_key: str,
                       correlation_key: str | None = None) -> dict:
        """Append one attempt; the attempt number is the slot's next one, and no attempt is ever overwritten."""
        now = self._now()
        attempt_id = uuid.uuid4().hex
        with self._tx() as connection:
            self._slot(connection, workspace_id, slot_id)
            row = connection.execute("SELECT COALESCE(MAX(attempt_no), 0) AS top FROM attempts"
                                     " WHERE workspace_id=? AND slot_id=?", (workspace_id, slot_id)).fetchone()
            attempt_no = int(row["top"]) + 1
            connection.execute(
                "INSERT INTO attempts (workspace_id, attempt_id, slot_id, attempt_no, request_key, correlation_key,"
                " job_state, started_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (workspace_id, attempt_id, slot_id, attempt_no, request_key, correlation_key,
                 JobState.QUEUED.value, now))
            return {"attemptId": attempt_id, "attemptNo": attempt_no}

    def update_attempt(self, workspace_id: str, attempt_id: str, *, job_state: JobState | None = None,
                       stage: str | None = None, job_id: str | None = None, run_id: str | None = None,
                       error: dict | None = None, cancelled: bool | None = None) -> None:
        with self._tx() as connection:
            attempt = self._row(
                connection.execute("SELECT * FROM attempts WHERE workspace_id=? AND attempt_id=?",
                                   (workspace_id, attempt_id)).fetchone(), code="not_found", what="attempt")
            if job_state is not None:
                assert_transition(JobState(attempt["job_state"]), job_state)
            sets, values = [], []
            if job_state is not None:
                sets.append("job_state=?")
                values.append(job_state.value)
            if stage is not None:
                sets.append("stage=?")
                values.append(stage)
            if job_id is not None:
                sets.append("job_id=?")
                values.append(job_id)
            if run_id is not None:
                sets.append("run_id=?")
                values.append(run_id)
            if error is not None:
                sets.append("error_json=?")
                values.append(json.dumps(error, ensure_ascii=False))
            if cancelled is not None:
                sets.append("cancelled=?")
                values.append(1 if cancelled else 0)
            if JobState(job_state or attempt["job_state"]) in {JobState.SUCCEEDED, JobState.BLOCKED,
                                                               JobState.FAILED, JobState.CANCELLED}:
                sets.append("ended_at_ms=?")
                values.append(self._now())
            if sets:
                values.extend([workspace_id, attempt_id])
                connection.execute(f"UPDATE attempts SET {', '.join(sets)} WHERE workspace_id=? AND attempt_id=?",
                                   values)

    def resolve_unknown(self, workspace_id: str, attempt_id: str, resolution: str | ReconciliationResolution, *,
                        run_ref: str | None = None) -> dict:
        """Move an ``unknown`` attempt onward — only with evidence. The provider is looked up by correlation key
        first; a found run is adopted (running → poll again, completed → validate again); nothing found blocks for
        manual reconciliation. There is no blind retry."""
        try:
            resolution = ReconciliationResolution(resolution)
        except ValueError as error:
            raise DomainError(code="invalid_input", message="unknown reconciliation resolution",
                              details={"resolution": resolution}) from error
        target = RECONCILIATION_TARGETS[resolution]
        if resolution is not ReconciliationResolution.NOT_FOUND and not run_ref:
            raise DomainError(code="reconciliation_evidence_required",
                              message="resolving unknown requires the provider evidence found by correlation key;"
                                      " never a blind retry")
        now = self._now()
        with self._tx() as connection:
            attempt = self._row(
                connection.execute("SELECT * FROM attempts WHERE workspace_id=? AND attempt_id=?",
                                   (workspace_id, attempt_id)).fetchone(), code="not_found", what="attempt")
            if JobState(attempt["job_state"]) is not JobState.UNKNOWN:
                raise DomainError(code="not_reconcilable", message="only an unknown attempt is reconciled",
                                  details={"jobState": attempt["job_state"]})
            error = ({"code": "submission_unknown"}
                     if resolution is ReconciliationResolution.NOT_FOUND else
                     {"code": "reconciled_from_provider", "resolution": resolution.value, "runRef": run_ref})
            sets, values = ["job_state=?", "error_json=?"], [target.value, json.dumps(error, ensure_ascii=False)]
            if run_ref:
                sets.append("run_id=?")
                values.append(run_ref)
            if target in {JobState.FAILED, JobState.CANCELLED, JobState.BLOCKED}:
                sets.append("ended_at_ms=?")
                values.append(now)
            values.extend([workspace_id, attempt_id])
            connection.execute(f"UPDATE attempts SET {', '.join(sets)} WHERE workspace_id=? AND attempt_id=?",
                               values)
        return {"jobState": target.value}

    def get_attempt(self, workspace_id: str, attempt_id: str) -> dict:
        with self._lock:
            connection = self._conn()
            attempt = self._row(
                connection.execute("SELECT * FROM attempts WHERE workspace_id=? AND attempt_id=?",
                                   (workspace_id, attempt_id)).fetchone(), code="not_found", what="attempt")
            return {key: attempt[key] for key in attempt.keys()}

    # ── manifests ──────────────────────────────────────────────────────────────────────────────────────────────────

    def save_manifest(self, workspace_id: str, slot_id: int, request_key: str, content: dict) -> tuple[str, str]:
        """Freeze the sealed input manifest for a request. The stored ``content_digest`` is the evidence digest:
        the full content, kept byte-exact as first sealed. Idempotency is judged on the semantic result digest
        (M1.2): a retry whose content differs only in observedAt, generation time, task duration or attempt
        bookkeeping reuses the original manifest untouched; a semantic input change is a ``nondeterministic``
        failure. Returns the manifest id and the original evidence digest."""
        digest = content_digest(content)
        semantic = result_digest(content)
        now = self._now()
        manifest_id = uuid.uuid4().hex
        with self._tx() as connection:
            self._slot(connection, workspace_id, slot_id)
            found = connection.execute(
                "SELECT manifest_id, content_digest, content_json FROM input_manifests WHERE workspace_id=? AND"
                " slot_id=? AND request_key=?", (workspace_id, slot_id, request_key)).fetchone()
            if found:
                if result_digest(json.loads(found["content_json"])) != semantic:
                    raise DomainError(code="nondeterministic",
                                      message="the same request key sealed different input manifests")
                self._audit(connection, workspace_id, "manifest_reused",
                            {"manifestId": found["manifest_id"], "slotId": slot_id, "requestKey": request_key})
                return str(found["manifest_id"]), str(found["content_digest"])
            connection.execute(
                "INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                " content_digest, created_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (workspace_id, manifest_id, slot_id, request_key, canonical_json(content), digest, now))
            return manifest_id, digest

    def get_manifest(self, workspace_id: str, manifest_id: str) -> dict:
        with self._lock:
            row = self._row(
                self._conn().execute("SELECT * FROM input_manifests WHERE workspace_id=? AND manifest_id=?",
                                     (workspace_id, manifest_id)).fetchone(),
                code="not_found", what="input manifest")
            content = json.loads(row["content_json"])
            return {"manifestId": manifest_id, "slotId": row["slot_id"], "requestKey": row["request_key"],
                    "contentDigest": row["content_digest"], "resultDigest": result_digest(content),
                    "content": content, "createdAtMs": row["created_at_ms"]}

    # ── snapshots: idempotent, fenced, manifest-cited publication ──────────────────────────────────────────────────

    def publish_snapshot(self, workspace_id: str, slot_id: int, token: int, attempt_id: str, request_key: str,
                         payload: dict, *, manifest_id: str, notify: bool = False,
                         actor: str = "recommendation", explicit_validation: bool = False,
                         extra_audit: tuple[str, dict] | None = None, valid_until_ms: int | None = None) -> str:
        """Publish one day result under a live lease. The final transaction rechecks, in order: the fencing token,
        the run kind against the binding state (an unenabled binding publishes only through an explicitly
        authorized historical validation), the active revision, the enabled channel, the attempt (its slot, its
        request key, its cancel flag, and that it walked through ``validating``), and that the sealed input
        manifest of the same slot and request key exists. The snapshot id is assigned here — the trusted storage
        layer — and written back into the payload, so database and payload carry one id. Idempotency compares the
        semantic result digest (M1.2): a retry whose payload differs only in observedAt, generation time, task
        duration or attempt bookkeeping reproduces the original snapshot, whose evidence stays untouched; the same
        request key with a changed business result is a nondeterminism failure, never a silent replace."""
        if not isinstance(payload, dict):
            raise DomainError(code="invalid_payload", message="a payload is an object")
        validate_snapshot_payload(payload)
        if notify and not is_live_notification(payload):
            raise DomainError(code="notifications_forbidden",
                              message="only a current forward result may notify; replay, backfill and expired"
                                      " results are records, never live recommendations")
        business_payload = {key: value for key, value in payload.items() if key != "snapshotId"}
        digest = content_digest(business_payload)
        semantic = result_digest(business_payload)
        with self._tx() as connection:
            now = self._now()
            if valid_until_ms is not None and now >= valid_until_ms:
                raise DomainError(code="publication_expired", message="The publication window has closed")
            slot = self._fenced_slot(connection, workspace_id, slot_id, token)
            _, config = self._assert_revision_runnable(connection, workspace_id, slot,
                                                       explicit_validation=explicit_validation)
            if config.budget is not None:
                # The binding revision's own budget rule, enforced here on the real publish path against the
                # payload's real cash weight — not only in pure-function tests.
                validate_snapshot_payload(payload, budget_rule=config.budget.as_rule())
            self._assert_payload_matches_slot(connection, slot, payload)
            attempt = self._row(
                connection.execute("SELECT * FROM attempts WHERE workspace_id=? AND attempt_id=?",
                                   (workspace_id, attempt_id)).fetchone(), code="not_found", what="attempt")
            if int(attempt["slot_id"]) != int(slot_id) or attempt["request_key"] != request_key:
                raise DomainError(code="attempt_mismatch", message="this attempt belongs to another slot or"
                                      " request key")
            if int(attempt["cancelled"] or 0):
                raise DomainError(code="attempt_cancelled", message="this attempt was cancelled; it publishes"
                                      " nothing")
            if JobState(attempt["job_state"]) not in {JobState.VALIDATING, JobState.SUCCEEDED}:
                raise DomainError(code="attempt_not_validating",
                                  message="a publication succeeds only from validating; walk the attempt through"
                                          " validating first")
            if not manifest_id:
                raise DomainError(code="manifest_required", message="every published result cites its sealed input"
                                      " manifest")
            manifest = connection.execute(
                "SELECT * FROM input_manifests WHERE workspace_id=? AND manifest_id=?",
                (workspace_id, manifest_id)).fetchone()
            if manifest is None:
                raise DomainError(code="manifest_not_found", message="no such input manifest in this workspace")
            if int(manifest["slot_id"]) != int(slot_id) or manifest["request_key"] != request_key:
                raise DomainError(code="manifest_mismatch", message="the manifest belongs to another slot or"
                                      " request key")
            found = connection.execute(
                "SELECT snapshot_id, revision_no, payload_json FROM snapshots WHERE workspace_id=? AND slot_id=?"
                " AND request_key=?", (workspace_id, slot_id, request_key)).fetchone()
            if found:
                stored_payload = json.loads(found["payload_json"])
                stored_payload.pop("snapshotId", None)
                if result_digest(stored_payload) != semantic:
                    raise DomainError(code="nondeterministic",
                                      message="the same request key produced different results", details={
                                          "snapshotId": found["snapshot_id"], "requestKey": request_key})
                # a retry of the same business result: the original publication stands, the retry attempt's own
                # walk is recorded as succeeded, and the reuse itself is audited
                self._finish_attempt(connection, workspace_id, attempt_id)
                self._audit(connection, workspace_id, "snapshot_reused",
                            {"slotId": slot_id, "snapshotId": found["snapshot_id"], "requestKey": request_key},
                            actor=actor)
                if extra_audit is not None:
                    audit_action, audit_subject = extra_audit
                    self._audit(
                        connection, workspace_id, audit_action,
                        {
                            "slotId": slot_id,
                            "attemptId": attempt_id,
                            "snapshotId": str(found["snapshot_id"]),
                            "revisionNo": int(found["revision_no"]),
                            "manifestId": manifest_id,
                            "requestKey": request_key,
                            "reused": True,
                            **audit_subject,
                        },
                        actor=actor,
                    )
                return str(found["snapshot_id"])
            revision_no = int(connection.execute(
                "SELECT COALESCE(MAX(revision_no), 0) AS top FROM snapshots WHERE workspace_id=? AND slot_id=?",
                (workspace_id, slot_id)).fetchone()["top"]) + 1
            snapshot_id = uuid.uuid4().hex
            final_payload = {**payload, "snapshotId": snapshot_id}
            connection.execute(
                "INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id,"
                " content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id, digest,
                 canonical_json(final_payload), Validity(payload["validity"]).value, now,
                 slot["success_snapshot_id"]))
            for row in payload.get("targets") or []:
                connection.execute(
                    "INSERT INTO snapshot_items (workspace_id, snapshot_id, instrument_id, rank, score, weight,"
                    " direction, reason_codes_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (workspace_id, snapshot_id, row["instrumentId"], row.get("rank"), row.get("score"),
                     row.get("weight"), row.get("direction"),
                     json.dumps(row.get("reasonCodes") or [], ensure_ascii=False)))
            for event in payload.get("events") or []:
                connection.execute(
                    "INSERT INTO snapshot_events (workspace_id, snapshot_id, event_key, kind, ts_ms, payload_json)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (workspace_id, snapshot_id, event["eventKey"], event["kind"], event["tsMs"],
                     canonical_json(event)))
            if notify:
                note = {**snapshot_summary(final_payload), "workspaceId": workspace_id}
                connection.execute(
                    "INSERT INTO outbox (workspace_id, event_id, topic, payload_json, created_at_ms)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (workspace_id, uuid.uuid4().hex, "recommendation.published", canonical_json(note), now))
            connection.execute(
                "UPDATE day_slots SET success_snapshot_id=?, last_attempt_at_ms=? WHERE workspace_id=? AND slot_id=?",
                (snapshot_id, now, workspace_id, slot_id))
            self._finish_attempt(connection, workspace_id, attempt_id)
            self._audit(connection, workspace_id, "publish_snapshot",
                        {"slotId": slot_id, "snapshotId": snapshot_id, "requestKey": request_key,
                         "revisionNo": revision_no}, actor=actor)
            if extra_audit is not None:
                audit_action, audit_subject = extra_audit
                self._audit(
                    connection, workspace_id, audit_action,
                    {
                        "slotId": slot_id,
                        "attemptId": attempt_id,
                        "snapshotId": snapshot_id,
                        "revisionNo": revision_no,
                        "manifestId": manifest_id,
                        "requestKey": request_key,
                        "reused": False,
                        **audit_subject,
                    },
                    actor=actor,
                )
        return snapshot_id

    def _finish_attempt(self, connection: sqlite3.Connection, workspace_id: str, attempt_id: str) -> None:
        connection.execute(
            "UPDATE attempts SET job_state=?, ended_at_ms=? WHERE workspace_id=? AND attempt_id=? AND"
            " job_state='validating'", (JobState.SUCCEEDED.value, self._now(), workspace_id, attempt_id))

    def _assert_payload_matches_slot(self, connection: sqlite3.Connection, slot: sqlite3.Row,
                                     payload: dict) -> None:
        expected = {"bindingId": slot["binding_id"], "revision": slot["revision"], "market": slot["market"],
                    "sessionDate": slot["session_date"], "channel": slot["channel"], "mode": slot["mode"]}
        carried = {"bindingId": payload.get("bindingId"), "revision": payload.get("bindingRevision"),
                   "market": payload.get("market"), "sessionDate": payload.get("sessionDate"),
                   "channel": payload.get("channel"), "mode": payload.get("mode")}
        if carried != expected:
            raise DomainError(code="invalid_payload", message="payload identity does not match its day slot",
                              details={"expected": expected, "carried": carried})

    # ── history batches: one replay recording commits as one atomic transaction (M2-B.1) ───────────────────────────

    def publish_history_batch(self, workspace_id: str, entries: list[dict], *, actor: str = "recommendation",
                              explicit_validation: bool = True,
                              lease_ttl_ms: int = 600_000) -> list[dict]:
        """Publish a whole history recording — every section × channel of one verified evidence pass — as a
        *single atomic transaction*. Each entry walks the same gates a single publication walks (slot, revision
        runnability with the explicit-validation authorization, payload validation including the revision's own
        budget rule, payload/slot identity, a fenced lease with a fresh token, the attempt walk through
        validating, the sealed input manifest, idempotent publication by request key + result digest) — and all
        entries commit together or not at all: a gate refusal, a budget mismatch or a nondeterministic conflict
        anywhere rolls the entire batch back, so history is never left half-written (M2-B.1). A retry of the same
        input reproduces the original publications exactly as ``publish_snapshot`` does. The M1 forward path and
        its fences are untouched; this method only runs explicitly authorized replay history."""
        if not isinstance(entries, list) or not entries:
            raise DomainError(code="invalid_input", message="a history batch is a non-empty list of entries")
        now = self._now()
        with self._tx() as connection:
            return [self._publish_history_entry(connection, workspace_id, entry, now=now, actor=actor,
                                                explicit_validation=explicit_validation,
                                                lease_ttl_ms=lease_ttl_ms)
                    for entry in entries]

    def _publish_history_entry(self, connection: sqlite3.Connection, workspace_id: str, entry: dict, *,
                               now: int, actor: str, explicit_validation: bool, lease_ttl_ms: int) -> dict:
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            raise DomainError(code="invalid_payload", message="a payload is an object")
        validate_snapshot_payload(payload)
        if is_live_notification(payload):
            raise DomainError(code="notifications_forbidden",
                              message="history is never a live notification")
        slot_id = self._ensure_history_slot(connection, workspace_id, entry, now)
        slot = self._slot(connection, workspace_id, slot_id)
        _, config = self._assert_revision_runnable(connection, workspace_id, slot,
                                                   explicit_validation=explicit_validation)
        if config.budget is not None:
            validate_snapshot_payload(payload, budget_rule=config.budget.as_rule())
        self._assert_payload_matches_slot(connection, slot, payload)
        if slot["lease_owner"] and slot["lease_expires_at_ms"] is not None and slot["lease_expires_at_ms"] > now:
            raise DomainError(code="lease_busy", message="another worker holds a live lease on this slot",
                              details={"owner": slot["lease_owner"], "expiresAt": slot["lease_expires_at_ms"]})
        token = int(slot["lease_token"] or 0) + 1
        connection.execute(
            "UPDATE day_slots SET lease_owner=?, lease_token=?, lease_expires_at_ms=?, last_attempt_at_ms=?"
            " WHERE workspace_id=? AND slot_id=?",
            (actor, token, now + lease_ttl_ms, now, workspace_id, slot_id))
        attempt_id = self._walk_history_attempt(connection, workspace_id, slot_id, entry["requestKey"],
                                                entry.get("runId"), now)
        try:
            manifest_id, _ = self._save_history_manifest(connection, workspace_id, slot_id, entry["requestKey"],
                                                         entry.get("manifest"), now)
            final_payload = {**payload, "inputManifestId": manifest_id}
            business = final_payload
            digest = content_digest(business)
            semantic = result_digest(business)
            snapshot_id, reused = self._publish_history_snapshot(connection, workspace_id, slot, slot_id,
                                                                 entry["requestKey"], final_payload, business,
                                                                 digest, semantic, attempt_id, actor, now)
        finally:
            connection.execute(
                "UPDATE day_slots SET lease_owner=NULL, lease_expires_at_ms=NULL WHERE workspace_id=? AND slot_id=?",
                (workspace_id, slot_id))
        return {"slotId": slot_id, "requestKey": entry["requestKey"], "snapshotId": snapshot_id, "reused": reused}

    def _ensure_history_slot(self, connection: sqlite3.Connection, workspace_id: str, entry: dict,
                             now: int) -> int:
        binding_id, revision = entry["bindingId"], int(entry["revision"])
        identity = (binding_id, revision, entry["market"], entry["sessionDate"].isoformat(),
                    entry["channel"].value, entry["mode"].value)
        self._binding(connection, workspace_id, binding_id)
        found = connection.execute(
            "SELECT slot_id FROM day_slots WHERE workspace_id=? AND binding_id=? AND revision=? AND market=?"
            " AND session_date=? AND channel=? AND mode=?", (workspace_id, *identity)).fetchone()
        if found:
            return int(found["slot_id"])
        try:
            cursor = connection.execute(
                "INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                " mode, created_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (workspace_id, *identity, now))
        except sqlite3.IntegrityError as error:
            raise DomainError(code="revision_not_found",
                              message="the slot's revision does not exist in binding_revisions",
                              details={"revision": revision}) from error
        slot_id = int(cursor.lastrowid)
        self._audit(connection, workspace_id, "ensure_slot",
                    {"bindingId": binding_id, "sessionDate": identity[3], "channel": identity[4]}, actor="history")
        return slot_id

    def _walk_history_attempt(self, connection: sqlite3.Connection, workspace_id: str, slot_id: int,
                              request_key: str, run_id: str | None, now: int) -> str:
        attempt_id = uuid.uuid4().hex
        row = connection.execute("SELECT COALESCE(MAX(attempt_no), 0) AS top FROM attempts"
                                 " WHERE workspace_id=? AND slot_id=?", (workspace_id, slot_id)).fetchone()
        connection.execute(
            "INSERT INTO attempts (workspace_id, attempt_id, slot_id, attempt_no, request_key, correlation_key,"
            " job_state, started_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (workspace_id, attempt_id, slot_id, int(row["top"]) + 1, request_key, request_key,
             JobState.QUEUED.value, now))
        for following in (JobState.CHECKING, JobState.RUNNING, JobState.VALIDATING):
            current = JobState(connection.execute("SELECT job_state FROM attempts WHERE workspace_id=? AND"
                                                  " attempt_id=?", (workspace_id, attempt_id)).fetchone()["job_state"])
            assert_transition(current, following)
            if following is JobState.RUNNING and run_id:
                connection.execute("UPDATE attempts SET job_state=?, run_id=? WHERE workspace_id=? AND attempt_id=?",
                                   (following.value, run_id, workspace_id, attempt_id))
            else:
                connection.execute("UPDATE attempts SET job_state=? WHERE workspace_id=? AND attempt_id=?",
                                   (following.value, workspace_id, attempt_id))
        return attempt_id

    def _save_history_manifest(self, connection: sqlite3.Connection, workspace_id: str, slot_id: int,
                               request_key: str, content: dict | None, now: int) -> tuple[str, str]:
        """Seal the batch entry's input manifest with exactly ``save_manifest``'s semantics: the stored digest is
        the evidence digest, a retry whose content differs only in runtime fields reuses the original manifest,
        and a semantic input change under the same request key is a ``nondeterministic`` refusal."""
        if not isinstance(content, dict) or not content:
            raise DomainError(code="manifest_required", message="every published result cites its sealed input"
                                  " manifest")
        digest = content_digest(content)
        semantic = result_digest(content)
        found = connection.execute(
            "SELECT manifest_id, content_digest, content_json FROM input_manifests WHERE workspace_id=? AND"
            " slot_id=? AND request_key=?", (workspace_id, slot_id, request_key)).fetchone()
        if found:
            if result_digest(json.loads(found["content_json"])) != semantic:
                raise DomainError(code="nondeterministic",
                                  message="the same request key sealed different input manifests")
            self._audit(connection, workspace_id, "manifest_reused",
                        {"manifestId": found["manifest_id"], "slotId": slot_id, "requestKey": request_key},
                        actor="history")
            return str(found["manifest_id"]), str(found["content_digest"])
        manifest_id = uuid.uuid4().hex
        connection.execute(
            "INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
            " content_digest, created_at_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (workspace_id, manifest_id, slot_id, request_key, canonical_json(content), digest, now))
        return manifest_id, digest

    def _publish_history_snapshot(self, connection: sqlite3.Connection, workspace_id: str, slot: sqlite3.Row,
                                  slot_id: int, request_key: str, payload: dict, business: dict, digest: str,
                                  semantic: str, attempt_id: str, actor: str, now: int) -> tuple[str, bool]:
        attempt = connection.execute("SELECT slot_id, request_key, cancelled, job_state FROM attempts"
                                     " WHERE workspace_id=? AND attempt_id=?",
                                     (workspace_id, attempt_id)).fetchone()
        if int(attempt["slot_id"]) != int(slot_id) or attempt["request_key"] != request_key:
            raise DomainError(code="attempt_mismatch", message="this attempt belongs to another slot or request"
                                  " key")
        if int(attempt["cancelled"] or 0):
            raise DomainError(code="attempt_cancelled", message="this attempt was cancelled; it publishes nothing")
        if JobState(attempt["job_state"]) is not JobState.VALIDATING:
            raise DomainError(code="attempt_not_validating", message="a publication succeeds only from validating")
        found = connection.execute(
            "SELECT snapshot_id, payload_json FROM snapshots WHERE workspace_id=? AND slot_id=?"
            " AND request_key=?", (workspace_id, slot_id, request_key)).fetchone()
        if found:
            stored_payload = json.loads(found["payload_json"])
            stored_payload.pop("snapshotId", None)
            if result_digest(stored_payload) != semantic:
                raise DomainError(code="nondeterministic",
                                  message="the same request key produced different results", details={
                                      "snapshotId": found["snapshot_id"], "requestKey": request_key})
            self._finish_attempt(connection, workspace_id, attempt_id)
            self._audit(connection, workspace_id, "snapshot_reused",
                        {"slotId": slot_id, "snapshotId": found["snapshot_id"], "requestKey": request_key},
                        actor=actor)
            return str(found["snapshot_id"]), True
        revision_no = int(connection.execute(
            "SELECT COALESCE(MAX(revision_no), 0) AS top FROM snapshots WHERE workspace_id=? AND slot_id=?",
            (workspace_id, slot_id)).fetchone()["top"]) + 1
        snapshot_id = uuid.uuid4().hex
        final_payload = {**payload, "snapshotId": snapshot_id}
        connection.execute(
            "INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id,"
            " content_digest, payload_json, validity, published_at_ms, previous_snapshot_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (workspace_id, snapshot_id, slot_id, revision_no, request_key, payload["inputManifestId"], digest,
             canonical_json(final_payload), Validity(payload["validity"]).value, now,
             slot["success_snapshot_id"]))
        for row in payload.get("targets") or []:
            connection.execute(
                "INSERT INTO snapshot_items (workspace_id, snapshot_id, instrument_id, rank, score, weight,"
                " direction, reason_codes_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (workspace_id, snapshot_id, row["instrumentId"], row.get("rank"), row.get("score"),
                 row.get("weight"), row.get("direction"),
                 json.dumps(row.get("reasonCodes") or [], ensure_ascii=False)))
        for event in payload.get("events") or []:
            connection.execute(
                "INSERT INTO snapshot_events (workspace_id, snapshot_id, event_key, kind, ts_ms, payload_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (workspace_id, snapshot_id, event["eventKey"], event["kind"], event["tsMs"],
                 canonical_json(event)))
        connection.execute(
            "UPDATE day_slots SET success_snapshot_id=?, last_attempt_at_ms=? WHERE workspace_id=? AND slot_id=?",
            (snapshot_id, now, workspace_id, slot_id))
        self._finish_attempt(connection, workspace_id, attempt_id)
        self._audit(connection, workspace_id, "publish_snapshot",
                    {"slotId": slot_id, "snapshotId": snapshot_id, "requestKey": request_key,
                     "revisionNo": revision_no}, actor=actor)
        return snapshot_id, False

    def audit_event(self, workspace_id: str, action: str, subject: dict, *, actor: str = "recommendation") -> None:
        """One audit record in its own transaction — the recorder's post-rollback trace of a failed history
        batch (the batch itself rolled back with everything it carried)."""
        with self._tx() as connection:
            self._audit(connection, workspace_id, action, subject, actor=actor)

    def get_snapshot(self, workspace_id: str, snapshot_id: str) -> dict:
        with self._lock:
            connection = self._conn()
            snapshot = self._row(
                connection.execute("SELECT * FROM snapshots WHERE workspace_id=? AND snapshot_id=?",
                                   (workspace_id, snapshot_id)).fetchone(), code="not_found", what="snapshot")
            payload = json.loads(snapshot["payload_json"])
            business = {key: value for key, value in payload.items() if key != "snapshotId"}
            result = {"snapshotId": snapshot_id, "slotId": snapshot["slot_id"], "revisionNo": snapshot["revision_no"],
                      "requestKey": snapshot["request_key"], "manifestId": snapshot["manifest_id"],
                      "contentDigest": snapshot["content_digest"], "resultDigest": result_digest(business),
                      "validity": snapshot["validity"], "publishedAtMs": snapshot["published_at_ms"],
                      "previousSnapshotId": snapshot["previous_snapshot_id"], "payload": payload}
        revision_comparisons = self.get_revision_comparisons(workspace_id, snapshot_id)
        if revision_comparisons:
            result["revisionComparisons"] = revision_comparisons
        return result

    def list_items(self, workspace_id: str, snapshot_id: str) -> list[dict]:
        with self._lock:
            connection = self._conn()
            self._row(connection.execute("SELECT 1 FROM snapshots WHERE workspace_id=? AND snapshot_id=?",
                                         (workspace_id, snapshot_id)).fetchone(), code="not_found", what="snapshot")
            rows = connection.execute(
                "SELECT * FROM snapshot_items WHERE workspace_id=? AND snapshot_id=? ORDER BY rank, instrument_id",
                (workspace_id, snapshot_id)).fetchall()
            return [{"instrumentId": row["instrument_id"], "rank": row["rank"], "score": row["score"],
                     "weight": row["weight"], "direction": row["direction"],
                     "reasonCodes": json.loads(row["reason_codes_json"])} for row in rows]

    def query_history(self, workspace_id: str, *, binding_id: str | None = None, run_id: str | None = None,
                      date_from=None, date_to=None, channel: str | None = None, mode: str | None = None,
                      outcome: str | None = None, limit: int = 500) -> list[dict]:
        """Workspace-isolated history lookup (M2-B): every snapshot of this workspace, optionally narrowed by its
        binding (strategy), its original run (via the attempt that recorded it), a decision-date range and the
        channel/mode/outcome. Every filter — outcome included (M2-B.1) — is applied inside the query, before
        ``LIMIT``; the order is stable (session date, channel, revision number, publication time, snapshot id).
        Read-only; the caller's workspace is always part of the key, so a foreign id finds nothing rather than
        someone else's history."""
        sql = ["SELECT s.snapshot_id, s.slot_id, s.revision_no, s.request_key, s.manifest_id, s.content_digest,"
               " s.payload_json, s.validity, s.published_at_ms, s.previous_snapshot_id,"
               " d.binding_id, d.revision, d.market, d.session_date, d.channel, d.mode"
               " FROM snapshots s JOIN day_slots d ON d.workspace_id = s.workspace_id AND d.slot_id = s.slot_id"
               " WHERE s.workspace_id=?"]
        parameters: list = [workspace_id]
        if binding_id is not None:
            sql.append(" AND d.binding_id=?")
            parameters.append(binding_id)
        if run_id is not None:
            sql.append(" AND EXISTS (SELECT 1 FROM attempts a WHERE a.workspace_id=s.workspace_id"
                       " AND a.slot_id=s.slot_id AND a.request_key=s.request_key AND a.run_id=?)")
            parameters.append(run_id)
        if date_from is not None:
            sql.append(" AND d.session_date>=?")
            parameters.append(date_from.isoformat() if isinstance(date_from, date) else str(date_from))
        if date_to is not None:
            sql.append(" AND d.session_date<=?")
            parameters.append(date_to.isoformat() if isinstance(date_to, date) else str(date_to))
        if channel is not None:
            sql.append(" AND d.channel=?")
            parameters.append(channel)
        if mode is not None:
            sql.append(" AND d.mode=?")
            parameters.append(mode)
        if outcome is not None:
            sql.append(" AND json_extract(s.payload_json,'$.outcome')=?")
            parameters.append(outcome)
        sql.append(" ORDER BY d.session_date, d.channel, s.revision_no, s.published_at_ms, s.snapshot_id LIMIT ?")
        parameters.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn().execute(" ".join(sql), parameters).fetchall()
        results = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            results.append({
                "snapshotId": row["snapshot_id"], "slotId": row["slot_id"], "revisionNo": row["revision_no"],
                "requestKey": row["request_key"], "manifestId": row["manifest_id"],
                "contentDigest": row["content_digest"], "validity": row["validity"],
                "publishedAtMs": row["published_at_ms"], "previousSnapshotId": row["previous_snapshot_id"],
                "bindingId": row["binding_id"], "bindingRevision": row["revision"], "market": row["market"],
                "sessionDate": row["session_date"], "channel": row["channel"], "mode": row["mode"],
                "outcome": payload.get("outcome"), "decisionId": payload.get("decisionId"),
                "decisionAt": payload.get("decisionAt"), "sourceRunId": payload.get("sourceRunId"),
                "targetCounts": len(payload.get("targets") or []),
                "rankingCount": len(payload.get("ranking") or []),
                "eventCounts": len(payload.get("events") or []),
            })
        return results

    def latest_watch_snapshot_before(
        self, workspace_id: str, *, binding_id: str, revision: int, market: str, channel: Channel, mode: Mode,
        before_date: date, recipe_id: str, recipe_digest: str,
    ) -> dict | None:
        """Most recent valid watch snapshot strictly earlier than ``before_date`` within the exact same workspace,
        binding revision, market, channel, mode and recipe. Failed/blocked days have no snapshot rows, so they are
        never mistaken for empty lists."""
        expected_validity = Validity.CURRENT.value if mode is Mode.FORWARD else Validity.HISTORICAL.value
        with self._lock:
            row = self._conn().execute(
                "SELECT s.snapshot_id, s.slot_id, s.revision_no, s.request_key, s.manifest_id, s.content_digest,"
                " s.payload_json, s.validity, s.published_at_ms, s.previous_snapshot_id, d.session_date"
                " FROM snapshots s JOIN day_slots d ON d.workspace_id = s.workspace_id AND d.slot_id = s.slot_id"
                " WHERE s.workspace_id=? AND d.binding_id=? AND d.revision=? AND d.market=?"
                " AND d.channel=? AND d.mode=? AND d.session_date<?"
                " AND s.validity=?"
                " AND json_extract(s.payload_json,'$.recipeId')=?"
                " AND json_extract(s.payload_json,'$.recipeDigest')=?"
                " AND json_extract(s.payload_json,'$.outcome') IN ('selected','empty')"
                " AND COALESCE(json_extract(s.payload_json,'$.tentative'), 0)=0"
                " ORDER BY d.session_date DESC, s.revision_no DESC, s.published_at_ms DESC LIMIT 1",
                (workspace_id, binding_id, int(revision), market, channel.value, mode.value,
                 before_date.isoformat(), expected_validity, recipe_id, recipe_digest),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        business = {key: value for key, value in payload.items() if key != "snapshotId"}
        return {
            "snapshotId": row["snapshot_id"], "slotId": row["slot_id"], "revisionNo": row["revision_no"],
            "requestKey": row["request_key"], "manifestId": row["manifest_id"],
            "contentDigest": row["content_digest"], "resultDigest": result_digest(business),
            "validity": row["validity"], "publishedAtMs": row["published_at_ms"],
            "previousSnapshotId": row["previous_snapshot_id"], "sessionDate": row["session_date"],
            "payload": payload,
        }

    def latest_watch_snapshot_on_day(
        self, workspace_id: str, *, binding_id: str, revision: int, market: str, channel: Channel, mode: Mode,
        session_date: date, recipe_id: str, recipe_digest: str,
    ) -> dict | None:
        """Latest published watch snapshot for the exact same trading day (previous revision), if any."""
        expected_validity = Validity.CURRENT.value if mode is Mode.FORWARD else Validity.HISTORICAL.value
        with self._lock:
            row = self._conn().execute(
                "SELECT s.snapshot_id, s.slot_id, s.revision_no, s.request_key, s.manifest_id, s.content_digest,"
                " s.payload_json, s.validity, s.published_at_ms, s.previous_snapshot_id, d.session_date"
                " FROM snapshots s JOIN day_slots d ON d.workspace_id = s.workspace_id AND d.slot_id = s.slot_id"
                " WHERE s.workspace_id=? AND d.binding_id=? AND d.revision=? AND d.market=?"
                " AND d.channel=? AND d.mode=? AND d.session_date=?"
                " AND s.validity=?"
                " AND json_extract(s.payload_json,'$.recipeId')=?"
                " AND json_extract(s.payload_json,'$.recipeDigest')=?"
                " AND json_extract(s.payload_json,'$.outcome') IN ('selected','empty')"
                " ORDER BY s.revision_no DESC, s.published_at_ms DESC LIMIT 1",
                (workspace_id, binding_id, int(revision), market, channel.value, mode.value,
                 session_date.isoformat(), expected_validity, recipe_id, recipe_digest),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        business = {key: value for key, value in payload.items() if key != "snapshotId"}
        return {
            "snapshotId": row["snapshot_id"], "slotId": row["slot_id"], "revisionNo": row["revision_no"],
            "requestKey": row["request_key"], "manifestId": row["manifest_id"],
            "contentDigest": row["content_digest"], "resultDigest": result_digest(business),
            "validity": row["validity"], "publishedAtMs": row["published_at_ms"],
            "previousSnapshotId": row["previous_snapshot_id"], "sessionDate": row["session_date"],
            "payload": payload,
        }

    def latest_watch_snapshot_on_day_any_mode(
        self, workspace_id: str, *, binding_id: str, revision: int, market: str,
        session_date: date, recipe_id: str, recipe_digest: str,
    ) -> dict | None:
        """Latest published watch snapshot of the same day across modes (for same-day revision diff)."""
        with self._lock:
            row = self._conn().execute(
                "SELECT s.snapshot_id, s.slot_id, s.revision_no, s.request_key, s.manifest_id, s.content_digest,"
                " s.payload_json, s.validity, s.published_at_ms, s.previous_snapshot_id, d.session_date, d.mode"
                " FROM snapshots s JOIN day_slots d ON d.workspace_id = s.workspace_id AND d.slot_id = s.slot_id"
                " WHERE s.workspace_id=? AND d.binding_id=? AND d.revision=? AND d.market=?"
                " AND d.channel='watch' AND d.session_date=?"
                " AND json_extract(s.payload_json,'$.recipeId')=?"
                " AND json_extract(s.payload_json,'$.recipeDigest')=?"
                " AND json_extract(s.payload_json,'$.outcome') IN ('selected','empty')"
                " ORDER BY s.published_at_ms DESC, s.revision_no DESC LIMIT 1",
                (workspace_id, binding_id, int(revision), market, session_date.isoformat(),
                 recipe_id, recipe_digest),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        return {
            "snapshotId": row["snapshot_id"], "revisionNo": row["revision_no"], "requestKey": row["request_key"],
            "mode": row["mode"], "payload": payload,
        }

    def forward_snapshot_dates_after(self, workspace_id: str, binding_id: str, revision: int,
                                    after_date: str, recipe_id: str, recipe_digest: str) -> list[str]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT DISTINCT d.session_date FROM day_slots d JOIN snapshots s"
                " ON s.workspace_id=d.workspace_id AND s.slot_id=d.slot_id"
                " WHERE d.workspace_id=? AND d.binding_id=? AND d.revision=? AND d.mode='forward'"
                " AND d.channel='watch' AND d.session_date>? AND s.snapshot_id=d.success_snapshot_id"
                " AND json_extract(s.payload_json,'$.recipeId')=?"
                " AND json_extract(s.payload_json,'$.recipeDigest')=?"
                " ORDER BY d.session_date ASC", (workspace_id, binding_id, int(revision), after_date,
                                                 recipe_id, recipe_digest)).fetchall()
        return [str(r["session_date"]) for r in rows]

    def downstream_forward_snapshots_for_base(self, workspace_id: str, binding_id: str, revision: int,
                                              recipe_id: str, recipe_digest: str, base_date: str,
                                              old_base_snapshot_id: str | None) -> list[dict]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT s.snapshot_id, s.revision_no, s.payload_json, d.session_date"
                " FROM snapshots s JOIN day_slots d ON d.workspace_id=s.workspace_id AND d.slot_id=s.slot_id"
                " WHERE s.workspace_id=? AND d.binding_id=? AND d.revision=? AND d.mode='forward'"
                " AND d.channel='watch' AND d.session_date>? AND s.snapshot_id=d.success_snapshot_id"
                " AND json_extract(s.payload_json,'$.recipeId')=?"
                " AND json_extract(s.payload_json,'$.recipeDigest')=?"
                " ORDER BY d.session_date ASC", (workspace_id, binding_id, int(revision), base_date,
                                                 recipe_id, recipe_digest)).fetchall()
        out = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            diff = payload.get("diff") or {}
            if diff.get("previousSessionDate") != base_date:
                continue
            if old_base_snapshot_id and diff.get("previousSnapshotId") not in {old_base_snapshot_id, None}:
                # still consider when the downstream was published against another snapshot of the same base date
                pass
            out.append({"snapshotId": row["snapshot_id"], "sessionDate": row["session_date"],
                        "revisionNo": row["revision_no"], "payload": payload})
        return out

    def record_revision_comparison(self, workspace_id: str, *, downstream_snapshot_id: str,
                                   base_session_date: str, old_base_snapshot_id: str | None,
                                   new_base_snapshot_id: str, comparison: dict) -> None:
        now = self._now()
        with self._tx() as tx:
            tx.execute("""CREATE TABLE IF NOT EXISTS snapshot_revision_comparisons (
                workspace_id TEXT NOT NULL, downstream_snapshot_id TEXT NOT NULL,
                base_session_date TEXT NOT NULL, old_base_snapshot_id TEXT, new_base_snapshot_id TEXT NOT NULL,
                comparison_json TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
                PRIMARY KEY(workspace_id, downstream_snapshot_id, new_base_snapshot_id))""")
            tx.execute("INSERT OR REPLACE INTO snapshot_revision_comparisons VALUES (?,?,?,?,?,?,?)",
                       (workspace_id, downstream_snapshot_id, base_session_date, old_base_snapshot_id,
                        new_base_snapshot_id, canonical_json(comparison), now))

    def get_revision_comparisons(self, workspace_id: str, snapshot_id: str) -> list[dict]:
        with self._lock:
            try:
                rows = self._conn().execute(
                    "SELECT * FROM snapshot_revision_comparisons WHERE workspace_id=? AND downstream_snapshot_id=?"
                    " ORDER BY created_at_ms DESC, new_base_snapshot_id DESC",
                    (workspace_id, snapshot_id)).fetchall()
            except sqlite3.OperationalError:
                return []
        return [{"baseSessionDate": r["base_session_date"], "oldBaseSnapshotId": r["old_base_snapshot_id"],
                 "newBaseSnapshotId": r["new_base_snapshot_id"],
                 "comparison": json.loads(r["comparison_json"]),
                 "createdAtMs": r["created_at_ms"]} for r in rows]

    def list_slot_attempts(self, workspace_id: str, slot_id: int) -> list[dict]:
        """All recorded attempts on one day slot in chronological attempt order."""
        with self._lock:
            self._slot(self._conn(), workspace_id, slot_id)
            rows = self._conn().execute(
                "SELECT * FROM attempts WHERE workspace_id=? AND slot_id=? ORDER BY attempt_no",
                (workspace_id, slot_id),
            ).fetchall()
            return [{key: row[key] for key in row.keys()} for row in rows]

    # ── outbox ─────────────────────────────────────────────────────────────────────────────────────────────────────

    def pending_outbox(self, workspace_id: str, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn().execute(
                "SELECT event_id, topic, payload_json, created_at_ms FROM outbox"
                " WHERE workspace_id=? AND delivered_at_ms IS NULL ORDER BY created_at_ms, event_id LIMIT ?",
                (workspace_id, limit)).fetchall()
            return [{"eventId": row["event_id"], "topic": row["topic"], "payload": json.loads(row["payload_json"]),
                     "createdAtMs": row["created_at_ms"]} for row in rows]

    def mark_outbox_delivered(self, workspace_id: str, event_id: str) -> None:
        with self._tx() as connection:
            updated = connection.execute(
                "UPDATE outbox SET delivered_at_ms=? WHERE workspace_id=? AND event_id=? AND delivered_at_ms IS NULL",
                (self._now(), workspace_id, event_id)).rowcount
            if not updated:
                raise DomainError(code="not_found", message="no pending outbox event with this id")

    def _audit(self, connection: sqlite3.Connection, workspace_id: str, action: str, subject: dict, *,
               actor: str = "recommendation") -> None:
        connection.execute(
            "INSERT INTO audit_log (workspace_id, at_ms, actor, action, subject_json) VALUES (?, ?, ?, ?, ?)",
            (workspace_id, self._now(), actor, action, canonical_json(subject)))
