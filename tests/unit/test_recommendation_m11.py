"""M1.1 regression tests: one test per review defect, written to fail on the M1 code and pass after the fix.

Defect numbers in the comments map to the M1 review list. Everything runs on synthetic data against a real SQLite
store; APIs added by M1.1 are imported inside the test that needs them, so the file still runs against the unfixed
M1 code and every test fails on its own there.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
import threading

import pytest

from modules.recommendation.backend.domain import (
    Activation,
    BindingConfig,
    Channel,
    CoverageClass,
    DomainError,
    JobState,
    Mode,
    Outcome,
    Validity,
    canonical_json,
    classify_coverage,
    content_digest,
    diff_watch,
    request_key,
    validate_snapshot_payload,
)
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_fakes import (
    OTHER_WORKSPACE,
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
    """A store with one binding: revision 1 validated, activated and the binding enabled; a day slot for it."""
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


def publish(store: Store, workspace: str, config: BindingConfig, slot_id: int, *, mode: Mode = Mode.FORWARD,
            validity: str = Validity.CURRENT.value, notify: bool = False, targets: list[dict] | None = None,
            content: dict | None = None, **payload_changes) -> str:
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


def manual_publish(store: Store, workspace: str, config: BindingConfig, slot_id: int, *, key: str,
                   body: dict, manifest_id: str | None, attempt_id: str | None = None, token: int | None = None,
                   notify: bool = False) -> str:
    if attempt_id is None:
        attempt_id = validated_attempt(store, workspace, slot_id, key)
    if token is None:
        token = store.acquire_lease(workspace, slot_id, owner="worker-a", ttl_ms=10_000).token
    return store.publish_snapshot(workspace, slot_id, token, attempt_id, key, body, manifest_id=manifest_id,
                                  notify=notify)


def simple_body(config: BindingConfig) -> dict:
    return payload(binding_id=config.binding_id, targets=ranked_targets(2))


# ── defect 1: full serialization vs request fingerprint vs business summary ────────────────────────────────────────


def test_persistence_keeps_every_evidence_field_round_trip(tmp_path):
    """observedAt, publishedAt and runId survive storage: history is evidence, not a fingerprint."""
    store, config, slot_id = live_store(tmp_path)
    body = simple_body(config)
    body.update({"observedAt": "2026-12-03T20:40:00+08:00", "publishedAt": "2026-12-03T20:52:00+08:00",
                 "sourceRunId": "run-demo", "decisionAt": "2026-12-03T15:00:00+08:00"})
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key,
                                         {"inputs": [{"versionId": "ver-1", "publishedAt": "2026-12-09T02:06:07Z",
                                                      "runId": "run-source", "observedAt": "2026-12-03T20:40:00+08:00"}]})
    snapshot_id = manual_publish(store, WORKSPACE, config, slot_id, key=key, body=body, manifest_id=manifest_id)
    stored = store.get_snapshot(WORKSPACE, snapshot_id)
    for field in ("observedAt", "publishedAt", "sourceRunId", "decisionAt"):
        assert stored["payload"][field] == body[field]
    manifest = store.get_manifest(WORKSPACE, manifest_id)
    manifest_inputs = manifest["content"]["inputs"][0]
    assert manifest_inputs["publishedAt"] == "2026-12-09T02:06:07Z"
    assert manifest_inputs["runId"] == "run-source"
    assert manifest_inputs["observedAt"] == "2026-12-03T20:40:00+08:00"


def test_canonical_json_no_longer_drops_fields():
    """The full serializer keeps every field; only the fingerprint projection drops runtime keys."""
    evidence = {"observedAt": 1, "publishedAt": 2, "runId": "r", "tookMs": 3}
    assert "observedAt" in canonical_json(evidence) and "runId" in canonical_json(evidence)
    assert content_digest(evidence) == content_digest({"tookMs": 3, "runId": "r", "publishedAt": 2, "observedAt": 1})


def test_request_fingerprint_excludes_only_runtime_fields():
    key = request_key({"inputs": {"versionId": "ver-1"}}, "slot")
    noisy = request_key({"inputs": {"versionId": "ver-1"}, "observedAt": 1, "tookMs": 5, "attemptId": "a",
                         "jobId": "j"}, "slot")
    assert key == noisy  # runtime bookkeeping stays out of the fingerprint
    assert key != request_key({"inputs": {"versionId": "ver-1", "publishedAt": "2026-12-09T02:06:07Z"}}, "slot")
    assert key != request_key({"inputs": {"versionId": "ver-1", "runId": "run-source"}}, "slot")


def test_snapshot_summary_is_the_business_summary():
    from modules.recommendation.backend.domain import snapshot_summary
    body = payload(binding_id="b", targets=ranked_targets(2), events=[{"eventKey": "e", "kind": "k", "tsMs": 1}])
    summary = snapshot_summary(body)
    assert summary["outcome"] == Outcome.SELECTED.value and summary["channel"] == Channel.WATCH.value
    assert summary["targetCounts"] == 2 and summary["eventCounts"] == 1
    assert "targets" not in summary and "events" not in summary  # a summary, not the payload


# ── defect 2: pause/disable/revision switch revoke leases; the final transaction rechecks everything ────────────────


def test_pause_revokes_the_lease_and_old_lease_publish_fails(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    with pytest.raises(DomainError) as stale:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, simple_body(config),
                               manifest_id=manifest_id)
    assert stale.value.code == "lease_stale"


def test_resume_after_pause_leaves_old_tokens_invalid(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    key = request_key("slot", SESSION.isoformat())
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    body = simple_body(config)
    with pytest.raises(DomainError) as stale:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, body, manifest_id=manifest_id)
    assert stale.value.code == "lease_stale"
    fresh = store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    assert fresh.token > lease.token
    assert store.publish_snapshot(WORKSPACE, slot_id, fresh.token, attempt_id, key, body, manifest_id=manifest_id)


def test_publish_final_transaction_rechecks_binding_channel_and_cancel_state(tmp_path):
    narrow = BindingConfig(**{**binding_config().__dict__, "channels": frozenset({Channel.WATCH})})
    store, config, slot_id = live_store(tmp_path, config=narrow)
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    body = simple_body(config)
    # a cancelled attempt must never publish
    cancelled = store.record_attempt(WORKSPACE, slot_id, request_key=key)
    for state in (JobState.CHECKING, JobState.RUNNING, JobState.VALIDATING):
        store.update_attempt(WORKSPACE, cancelled["attemptId"], job_state=state)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    store.update_attempt(WORKSPACE, cancelled["attemptId"], cancelled=True)
    with pytest.raises(DomainError) as cancelled_error:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, cancelled["attemptId"], key, body,
                               manifest_id=manifest_id)
    assert cancelled_error.value.code == "attempt_cancelled"
    # the binding must still be enabled inside the final transaction
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    fresh = store.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=10_000)
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.DISABLED)
    with pytest.raises(DomainError) as disabled_error:
        store.publish_snapshot(WORKSPACE, slot_id, fresh.token, attempt_id, key, body, manifest_id=manifest_id)
    assert disabled_error.value.code in {"binding_not_enabled", "binding_paused", "lease_stale"}
    # a channel the revision does not enable may not even start
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    decision_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.DECISION,
                                      Mode.FORWARD)
    with pytest.raises(DomainError) as channel_error:
        store.acquire_lease(WORKSPACE, decision_slot, owner="worker-a", ttl_ms=1_000)
    assert channel_error.value.code == "channel_not_enabled"


def test_heartbeat_rechecks_the_binding_state_and_cancel_flag(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    store.update_attempt(WORKSPACE, attempt_id, cancelled=True)
    with pytest.raises(DomainError) as cancelled_error:
        store.heartbeat_lease(WORKSPACE, slot_id, lease.token, ttl_ms=10_000, attempt_id=attempt_id)
    assert cancelled_error.value.code == "attempt_cancelled"
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.PAUSED)
    with pytest.raises(DomainError):
        store.heartbeat_lease(WORKSPACE, slot_id, lease.token, ttl_ms=10_000, attempt_id=attempt_id)


# ── defect 3: candidate vs active revision, real revision references ────────────────────────────────────────────────


def test_slot_for_missing_revision_is_refused(tmp_path):
    store, config, _ = live_store(tmp_path)
    with pytest.raises(DomainError) as missing:
        store.ensure_slot(WORKSPACE, config.binding_id, 99, config.market, SESSION, Channel.WATCH, Mode.FORWARD)
    assert missing.value.code == "revision_not_found"


def test_new_candidate_revision_does_not_activate_itself(tmp_path):
    store, config, _ = live_store(tmp_path)
    revised = BindingConfig(**{**config.__dict__, "source_digest": "d" * 64})
    store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=1, config=revised)
    state = store.get_binding(WORKSPACE, config.binding_id)
    assert state["currentRevision"] == 2 and state["activeRevision"] == 1  # the candidate is not live
    candidate_slot = store.ensure_slot(WORKSPACE, config.binding_id, 2, config.market, SESSION, Channel.WATCH,
                                       Mode.FORWARD)
    with pytest.raises(DomainError) as not_active:
        store.acquire_lease(WORKSPACE, candidate_slot, owner="worker-a", ttl_ms=1_000)
    assert not_active.value.code == "revision_not_active"
    # an unverified candidate may still be replayed as history
    replay_slot = store.ensure_slot(WORKSPACE, config.binding_id, 2, config.market, SESSION, Channel.WATCH,
                                    Mode.REPLAY)
    store.acquire_lease(WORKSPACE, replay_slot, owner="worker-a", ttl_ms=1_000)


def test_enable_requires_an_explicit_active_revision(tmp_path):
    store = make_store(tmp_path)
    config = binding_config()
    store.create_binding(WORKSPACE, config)
    with pytest.raises(DomainError) as none_active:
        store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    assert none_active.value.code == "no_active_revision"
    activate_live(store, WORKSPACE, config.binding_id, 1)
    store.set_activation(WORKSPACE, config.binding_id, expected_current_revision=1, activation=Activation.ENABLED)
    assert store.get_binding(WORKSPACE, config.binding_id)["activeRevision"] == 1


def test_switching_the_active_revision_revokes_leases_and_rejects_the_old_revision(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    revised = BindingConfig(**{**config.__dict__, "source_digest": "d" * 64})
    store.add_binding_revision(WORKSPACE, config.binding_id, expected_current_revision=1, config=revised)
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    store.record_revision_validation(WORKSPACE, config.binding_id, 2, {"parity": "passed"})
    store.activate_revision(WORKSPACE, config.binding_id, 2, expected_active_revision=1)
    with pytest.raises(DomainError) as stale:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, simple_body(config),
                               manifest_id=manifest_id)
    assert stale.value.code == "lease_stale"
    new_slot = store.ensure_slot(WORKSPACE, config.binding_id, 2, config.market, SESSION, Channel.WATCH,
                                 Mode.FORWARD)
    new_key = request_key("slot", SESSION.isoformat(), "v2")
    new_attempt = validated_attempt(store, WORKSPACE, new_slot, new_key)
    new_manifest, _ = store.save_manifest(WORKSPACE, new_slot, new_key, {"inputs": ["v2"]})
    new_lease = store.acquire_lease(WORKSPACE, new_slot, owner="worker-b", ttl_ms=10_000)
    new_body = payload(binding_id=config.binding_id, revision=2, targets=ranked_targets(2))
    assert store.publish_snapshot(WORKSPACE, new_slot, new_lease.token, new_attempt, new_key, new_body,
                                  manifest_id=new_manifest)
    with pytest.raises(DomainError) as cas:
        store.activate_revision(WORKSPACE, config.binding_id, 1, expected_active_revision=1)
    assert cas.value.code == "stale_revision"


# ── defect 4: a reliable threading model, lifecycle close, restart recovery ─────────────────────────────────────────


def test_store_works_from_worker_threads_and_to_thread(tmp_path):
    store, enabled, _ = live_store(tmp_path)
    results: list[str] = []

    def worker() -> None:
        fresh = binding_config("9a1b2c3d-4e5f-4a6b-8c7d-0e1f2a3b4c5d")
        store.create_binding(WORKSPACE, fresh)
        results.append(store.get_binding(WORKSPACE, fresh.binding_id)["activation"])

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert results == [Activation.DISABLED.value]

    async def offloop() -> list[dict]:
        return await asyncio.to_thread(store.list_bindings, WORKSPACE)

    assert {entry["bindingId"] for entry in asyncio.run(offloop())} >= {enabled.binding_id}


def test_two_connections_race_for_one_lease(tmp_path):
    clock = FakeClock()
    store_a, _, slot_id = live_store(tmp_path, clock)
    store_b = Store(store_a._path, now=clock)  # noqa: SLF001  (a second process-like connection)
    store_b.migrate()
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, int | str]] = []
    contenders = {"worker-a": store_a, "worker-b": store_b}

    def contender(owner: str) -> None:
        barrier.wait()
        try:
            lease = contenders[owner].acquire_lease(WORKSPACE, slot_id, owner=owner, ttl_ms=10_000)
            outcomes.append((owner, lease.token))
        except DomainError as error:
            outcomes.append((owner, error.code))

    last_winner_token = 0
    for _ in range(10):
        outcomes.clear()
        threads = [threading.Thread(target=contender, args=(owner,)) for owner in ("worker-a", "worker-b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [outcome for outcome in outcomes if outcome[1] != "lease_busy"]
        assert len(winners) == 1
        last_winner_token = int(winners[0][1])
        contenders[winners[0][0]].release_lease(WORKSPACE, slot_id, last_winner_token)  # free the slot for the next
    assert last_winner_token >= 10  # the fencing token strictly increased across the rounds


def test_process_restart_recovery(tmp_path):
    clock = FakeClock()
    store, config, slot_id = live_store(tmp_path, clock)
    snapshot_id = publish(store, WORKSPACE, config, slot_id)
    store.close()  # a graceful stop; the crash path leaves exactly the same durable state
    reopened = Store(store._path, now=clock)  # noqa: SLF001
    assert reopened.migrate() >= 1
    assert reopened.get_binding(WORKSPACE, config.binding_id)["latestConfigDigest"]
    assert reopened.get_snapshot(WORKSPACE, snapshot_id)["payload"]["bindingId"] == config.binding_id
    clock.advance(20_000)  # the previous worker died holding its lease; it has expired now
    lease = reopened.acquire_lease(WORKSPACE, slot_id, owner="worker-b", ttl_ms=1_000)
    assert lease.token >= 1  # a crashed worker's lease is taken over with a strictly larger token
    with pytest.raises(DomainError):
        reopened.release_lease(WORKSPACE, slot_id, 99_999)
    reopened.close()


def test_close_is_idempotent_and_a_closed_store_refuses_work(tmp_path):
    store = make_store(tmp_path)
    with store:
        assert store.list_bindings(WORKSPACE) == []
    with pytest.raises(DomainError) as closed:
        store.list_bindings(WORKSPACE)
    assert closed.value.code == "store_closed"
    store.close()  # idempotent


# ── defect 5: run modes and validity ────────────────────────────────────────────────────────────────────────────────


def test_replay_and_backfill_are_historical_and_never_notify(tmp_path):
    store, config, slot_id = live_store(tmp_path, mode=Mode.REPLAY)
    with pytest.raises(DomainError) as live_replay:
        publish(store, WORKSPACE, config, slot_id, mode=Mode.REPLAY, validity=Validity.CURRENT.value)
    assert live_replay.value.code == "invalid_combination"
    snapshot_id = publish(store, WORKSPACE, config, slot_id, mode=Mode.REPLAY,
                          validity=Validity.HISTORICAL.value)
    stored = store.get_snapshot(WORKSPACE, snapshot_id)
    assert stored["validity"] == Validity.HISTORICAL.value  # database and payload agree
    assert stored["payload"]["validity"] == Validity.HISTORICAL.value
    assert store.pending_outbox(WORKSPACE) == []
    with pytest.raises(DomainError) as notifying:
        publish(store, WORKSPACE, config, slot_id, mode=Mode.REPLAY, validity=Validity.HISTORICAL.value, notify=True)
    assert notifying.value.code == "notifications_forbidden"


def test_expired_forward_results_are_not_live_recommendations(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    with pytest.raises(DomainError) as notifying:
        publish(store, WORKSPACE, config, slot_id, validity=Validity.EXPIRED.value, notify=True)
    assert notifying.value.code == "notifications_forbidden"
    snapshot_id = publish(store, WORKSPACE, config, slot_id, validity=Validity.EXPIRED.value)
    assert store.get_snapshot(WORKSPACE, snapshot_id)["validity"] == Validity.EXPIRED.value
    assert store.pending_outbox(WORKSPACE) == []


def test_current_results_publish_and_notify_through_the_outbox(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    snapshot_id = publish(store, WORKSPACE, config, slot_id, notify=True)
    pending = store.pending_outbox(WORKSPACE)
    assert len(pending) == 1 and pending[0]["topic"] == "recommendation.published"
    assert pending[0]["payload"]["snapshotId"] == snapshot_id
    assert pending[0]["payload"]["outcome"] == Outcome.SELECTED.value


# ── defect 6: snapshot ↔ manifest association ───────────────────────────────────────────────────────────────────────


def test_snapshot_requires_a_real_manifest_of_the_same_slot_and_key(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    body = simple_body(config)
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    with pytest.raises(DomainError) as required:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, body, manifest_id=None)
    assert required.value.code == "manifest_required"
    with pytest.raises(DomainError) as absent:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, body, manifest_id="no-such")
    assert absent.value.code == "manifest_not_found"
    foreign_slot = store.ensure_slot(WORKSPACE, config.binding_id, 1, config.market, SESSION, Channel.DECISION,
                                     Mode.REPLAY)
    foreign_key = request_key("slot", SESSION.isoformat(), "decision")
    foreign_manifest, _ = store.save_manifest(WORKSPACE, foreign_slot, foreign_key, {"inputs": ["x"]})
    with pytest.raises(DomainError) as mismatch:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, body,
                               manifest_id=foreign_manifest)
    assert mismatch.value.code == "manifest_mismatch"


def test_manifest_reference_is_workspace_scoped(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    store.create_binding(OTHER_WORKSPACE, config)  # same binding id, another workspace
    foreign_slot = store.ensure_slot(OTHER_WORKSPACE, config.binding_id, 1, config.market, SESSION,
                                     Channel.WATCH, Mode.FORWARD)
    key = request_key("slot", SESSION.isoformat())
    foreign_manifest, _ = store.save_manifest(OTHER_WORKSPACE, foreign_slot, key, {"inputs": ["foreign"]})
    body = simple_body(config)
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    with pytest.raises(DomainError) as foreign:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, body,
                               manifest_id=foreign_manifest)
    assert foreign.value.code == "manifest_not_found"


def test_database_foreign_keys_reject_a_foreign_manifest(tmp_path):
    """The composite foreign keys themselves refuse the bad rows, not only the store's checks."""
    store, _, slot_id = live_store(tmp_path)
    with store._lock, store._conn() as connection:  # noqa: SLF001
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key, manifest_id,"
                " content_digest, payload_json, validity, published_at_ms)"
                " VALUES (?, 'ghost', ?, 1, 'k', 'no-such-manifest', 'd', '{}', 'current', 1)", (WORKSPACE, slot_id))


# ── defect 7: diff_watch on published snapshots ─────────────────────────────────────────────────────────────────────


def test_diff_watch_runs_on_published_snapshots_read_back(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    first_rows = ranked_targets(3)
    first = publish(store, WORKSPACE, config, slot_id, targets=first_rows, content={"inputs": ["day-1"]})
    second_rows = [row for row in ranked_targets(3) if row["instrumentId"] != first_rows[0]["instrumentId"]]
    second_rows.append({"instrumentId": "vi2_new_instrument__", "rank": 4, "score": 0.3, "weight": 0.0475,
                        "direction": "long", "reasonCodes": []})
    second = publish(store, WORKSPACE, config, slot_id, targets=second_rows, content={"inputs": ["day-2"]})
    previous = store.get_snapshot(WORKSPACE, first)["payload"]
    current = store.get_snapshot(WORKSPACE, second)["payload"]
    diff = diff_watch(previous, current)
    assert diff["removed"] == [first_rows[0]["instrumentId"]]
    assert sorted(diff["retained"]) == sorted(row["instrumentId"] for row in first_rows[1:])
    items = store.list_items(WORKSPACE, second)
    assert {row["instrumentId"] for row in items} == {row["instrumentId"] for row in current["targets"]}


# ── defect 8: the state machine and unknown reconciliation ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("current", [JobState.QUEUED, JobState.CHECKING, JobState.WAITING_MARKET,
                                     JobState.WAITING_DATA, JobState.RUNNING])
def test_success_is_only_reachable_from_validating(tmp_path, current):
    store, _, slot_id = live_store(tmp_path)
    attempt = store.record_attempt(WORKSPACE, slot_id, request_key="key")
    store.update_attempt(WORKSPACE, attempt["attemptId"], job_state=JobState.CHECKING)
    if current is not JobState.QUEUED:
        store.update_attempt(WORKSPACE, attempt["attemptId"], job_state=current)
    with pytest.raises(DomainError) as jump:
        store.update_attempt(WORKSPACE, attempt["attemptId"], job_state=JobState.SUCCEEDED)
    assert jump.value.code == "job_state_invalid"


def test_unknown_requires_reconciliation_and_never_a_blind_retry(tmp_path):
    store, _, slot_id = live_store(tmp_path)
    attempt = store.record_attempt(WORKSPACE, slot_id, request_key="key")
    store.update_attempt(WORKSPACE, attempt["attemptId"], job_state=JobState.CHECKING)
    store.update_attempt(WORKSPACE, attempt["attemptId"], job_state=JobState.UNKNOWN)
    with pytest.raises(DomainError) as blind:
        store.update_attempt(WORKSPACE, attempt["attemptId"], job_state=JobState.CHECKING)
    assert blind.value.code == "job_state_invalid"
    with pytest.raises(DomainError) as no_evidence:
        store.resolve_unknown(WORKSPACE, attempt["attemptId"], "found_completed", run_ref=None)
    assert no_evidence.value.code == "reconciliation_evidence_required"
    store.resolve_unknown(WORKSPACE, attempt["attemptId"], "not_found")
    stored = store.get_attempt(WORKSPACE, attempt["attemptId"])
    assert stored["job_state"] == JobState.BLOCKED.value
    assert json.loads(stored["error_json"])["code"] == "submission_unknown"

    second = store.record_attempt(WORKSPACE, slot_id, request_key="key-2")
    store.update_attempt(WORKSPACE, second["attemptId"], job_state=JobState.UNKNOWN)
    store.resolve_unknown(WORKSPACE, second["attemptId"], "found_completed", run_ref="run-native")
    assert store.get_attempt(WORKSPACE, second["attemptId"])["job_state"] == JobState.VALIDATING.value

    third = store.record_attempt(WORKSPACE, slot_id, request_key="key-3")
    store.update_attempt(WORKSPACE, third["attemptId"], job_state=JobState.UNKNOWN)
    store.resolve_unknown(WORKSPACE, third["attemptId"], "found_running", run_ref="run-native")
    assert store.get_attempt(WORKSPACE, third["attemptId"])["job_state"] == JobState.RUNNING.value


# ── defect 9: one snapshot id, assigned by the store ────────────────────────────────────────────────────────────────


def test_snapshot_id_is_assigned_by_the_store(tmp_path):
    store, config, slot_id = live_store(tmp_path)
    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    body = simple_body(config)
    body["snapshotId"] = "caller-chosen-id"
    snapshot_id = manual_publish(store, WORKSPACE, config, slot_id, key=key, body=body, manifest_id=manifest_id)
    stored = store.get_snapshot(WORKSPACE, snapshot_id)
    assert snapshot_id != "caller-chosen-id"
    assert stored["payload"]["snapshotId"] == snapshot_id  # database and payload carry the same trusted id
    stored_body = dict(stored["payload"])
    stored_body.pop("snapshotId")
    assert content_digest(stored_body) == stored["contentDigest"]


# ── defect 10: instrumentId ─────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("instrument_id", [None, "", "   ", 123])
def test_instrument_id_must_be_a_nonempty_string(instrument_id):
    rows = ranked_targets(2)
    rows[0]["instrumentId"] = instrument_id
    with pytest.raises(DomainError):
        validate_snapshot_payload(payload(binding_id="b", targets=rows))


# ── defect 11: channel / outcome / mode / validity combinations ─────────────────────────────────────────────────────


def combination(channel: str, mode: str, outcome: str, validity: str, **changes) -> dict:
    body = payload(binding_id="b", channel=channel, mode=mode, outcome=outcome, validity=validity,
                   targets=ranked_targets(2) if outcome in (Outcome.SELECTED.value, Outcome.DECIDED.value) else [])
    body.update(changes)
    return body


def test_valid_combinations_are_accepted():
    from modules.recommendation.backend.domain import validate_combination
    assert validate_combination(combination("watch", "forward", "selected", "current")) is None
    assert validate_combination(combination("watch", "forward", "empty", "current")) is None
    assert validate_combination(combination("watch", "replay", "selected", "historical")) is None
    assert validate_combination(combination("decision", "forward", "decided", "current",
                                            decisionId="d1", decisionAt=1765000000000)) is None
    assert validate_combination(combination("decision", "forward", "decided", "current", decisionId="d1",
                                            decisionAt=1765000000000, targets=[], targetCashWeight=1.0)) is None
    assert validate_combination(combination("decision", "forward", "no_event", "current")) is None
    assert validate_combination(combination("decision", "forward", "skipped", "current")) is None
    assert validate_combination(combination("simulation", "forward", "updated", "current",
                                            events=[{"eventKey": "e", "kind": "fill", "tsMs": 1}])) is None
    assert validate_combination(combination("decision", "backfill", "no_event", "historical")) is None


@pytest.mark.parametrize("body", [
    combination("watch", "replay", "selected", "current"),  # a replay is never current
    combination("watch", "backfill", "selected", "expired"),  # backfill is never expired either
    combination("watch", "forward", "selected", "historical"),  # forward is never historical
    combination("watch", "decision", "selected", "current"),
    combination("watch", "forward", "updated", "current"),
    combination("decision", "forward", "selected", "current"),
    combination("simulation", "forward", "decided", "current", decisionId="d1", decisionAt=1),
    combination("simulation", "forward", "no_event", "current"),
    combination("decision", "forward", "updated", "current"),
    combination("decision", "forward", "decided", "current"),  # a decision without its native decision id
    combination("decision", "forward", "decided", "current", decisionId="d1", decisionAt=1, targets=[],
                targetCashWeight=0.5),  # not an explicit full-cash decision
    combination("decision", "forward", "no_event", "current", events=[{"eventKey": "e", "kind": "k", "tsMs": 1}]),
    combination("watch", "forward", "empty", "current", targets=ranked_targets(1)),  # an empty set carries no rows
    combination("watch", "forward", "selected", "current", targets=[]),  # a selected list is never empty
    combination("simulation", "forward", "updated", "current"),  # an execution snapshot needs execution events
])
def test_invalid_combinations_are_refused(body):
    from modules.recommendation.backend.domain import validate_combination
    with pytest.raises(DomainError) as failure:
        validate_combination(body)
    assert failure.value.code == "invalid_combination"


# ── defect 12: budget enforcement in the real publish path ──────────────────────────────────────────────────────────


def budgeted_config(weight_each: float, cash: float) -> BindingConfig:
    from modules.recommendation.backend.domain import LongOnlyEqualBudget
    return BindingConfig(**{**binding_config().__dict__,
                            "budget": LongOnlyEqualBudget(weight_each=weight_each, cash_weight=cash)})


def test_budget_rule_applies_in_the_publish_path(tmp_path):
    """M1.2 correction: the budget speaks to decision + decided — the combination the original strategy's real
    targets carry — not to the watch channel; the enforced rule here is #8's real one, 20 × 4.75% + 5% cash."""
    store, config, slot_id = live_store(tmp_path, config=budgeted_config(0.0475, 0.05), channel=Channel.DECISION)
    assert publish(store, WORKSPACE, config, slot_id, channel=Channel.DECISION.value, outcome=Outcome.DECIDED.value,
                   targets=ranked_targets(20), decisionId="d1", decisionAt=1_765_000_000_000,
                   targetCashWeight=0.05)  # the real path enforces the budget where it applies

    key = request_key("slot", SESSION.isoformat())
    manifest_id, _ = store.save_manifest(WORKSPACE, slot_id, key, {"inputs": ["v1"]})
    attempt_id = validated_attempt(store, WORKSPACE, slot_id, key)
    lease = store.acquire_lease(WORKSPACE, slot_id, owner="worker-a", ttl_ms=10_000)
    wrong_each = payload(binding_id=config.binding_id, channel=Channel.DECISION.value, outcome=Outcome.DECIDED.value,
                         targets=[row | {"weight": 0.05} for row in ranked_targets(20)])
    wrong_each.update({"decisionId": "d1", "decisionAt": 1_765_000_000_000, "targetCashWeight": 0.05})
    with pytest.raises(DomainError) as each_error:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, wrong_each, manifest_id=manifest_id)
    assert each_error.value.code == "weight_budget_mismatch"

    wrong_cash = payload(binding_id=config.binding_id, channel=Channel.DECISION.value, outcome=Outcome.DECIDED.value,
                         targets=ranked_targets(20))
    wrong_cash.update({"decisionId": "d1", "decisionAt": 1_765_000_000_000, "targetCashWeight": 0.5})
    with pytest.raises(DomainError) as cash_error:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, wrong_cash, manifest_id=manifest_id)
    assert cash_error.value.code == "weight_budget_mismatch"

    no_cash = payload(binding_id=config.binding_id, channel=Channel.DECISION.value, outcome=Outcome.DECIDED.value,
                      targets=ranked_targets(20))
    no_cash.update({"decisionId": "d1", "decisionAt": 1_765_000_000_000})
    with pytest.raises(DomainError) as missing_cash:
        store.publish_snapshot(WORKSPACE, slot_id, lease.token, attempt_id, key, no_cash, manifest_id=manifest_id)
    assert missing_cash.value.code == "weight_budget_mismatch"


def test_binding_config_carries_the_budget_rule():
    from modules.recommendation.backend.domain import LongOnlyEqualBudget
    config = budgeted_config(0.0475, 0.05)
    restored = BindingConfig.from_dict(config.to_dict())
    assert restored.budget == LongOnlyEqualBudget(weight_each=0.0475, cash_weight=0.05)
    assert config.digest() == restored.digest()


# ── defect 13: suspension evidence ──────────────────────────────────────────────────────────────────────────────────


def test_suspension_needs_a_trusted_structured_source(monkeypatch):
    from modules.recommendation.backend import domain
    assert classify_coverage({"suspended": True, "evidence": {"jobId": "job_1"}}) is CoverageClass.UNKNOWN_MISSING
    structured = {"suspended": True, "evidence": {"source": "some.unregistered.source", "from": "2026-12-03",
                                                  "to": "2026-12-03", "receipt": {"jobId": "job_1"}}}
    assert classify_coverage(structured) is CoverageClass.UNKNOWN_MISSING  # the source itself is not trusted
    monkeypatch.setattr(domain, "SUSPENSION_EVIDENCE_SOURCES", frozenset({"market.read_research.suspensions"}))
    trusted = {"suspended": True, "evidence": {"source": "market.read_research.suspensions", "from": "2026-12-03",
                                               "to": "2026-12-03", "receipt": {"jobId": "job_1"}}}
    assert classify_coverage(trusted) is CoverageClass.CONFIRMED_SUSPENDED
    incomplete = {"suspended": True, "evidence": {"source": "market.read_research.suspensions"}}
    assert classify_coverage(incomplete) is CoverageClass.UNKNOWN_MISSING  # no span, no receipt


# ── defect 14: async provider protocols, sync store off the event loop ──────────────────────────────────────────────


def test_provider_protocols_are_async_like_the_real_sdk():
    from modules.recommendation.backend.providers import MarketPort, QuantPort
    for name in ("describe", "prepare", "submit", "lookup", "evidence"):
        assert inspect.iscoroutinefunction(getattr(QuantPort, name)), name
    assert inspect.iscoroutinefunction(MarketPort.inspect)


def test_store_calls_are_synchronous_offloads(tmp_path):
    """The store stays synchronous (callers wrap it in asyncio.to_thread); it never hides a coroutine."""
    store = make_store(tmp_path)
    assert not inspect.iscoroutinefunction(store.acquire_lease)
    assert not inspect.iscoroutinefunction(store.publish_snapshot)
    store.close()


# ── migration: schema v1 → v2 with old-data protection ──────────────────────────────────────────────────────────────


def build_v1_database(path) -> None:
    from modules.recommendation.backend.store import MIGRATIONS
    script = MIGRATIONS[1] if isinstance(MIGRATIONS[1], str) else MIGRATIONS[1].script
    connection = sqlite3.connect(path, isolation_level=None)
    connection.executescript(script)
    connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '1')")
    connection.execute("INSERT INTO bindings (workspace_id, binding_id, current_revision, activation,"
                       " created_at_ms, updated_at_ms) VALUES ('w', 'b', 1, 'disabled', 1, 1)")
    connection.execute("INSERT INTO binding_revisions (workspace_id, binding_id, revision, config_json,"
                       " config_digest, created_at_ms) VALUES ('w', 'b', 1, '{}', 'digest', 1)")
    connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                       " mode, created_at_ms) VALUES ('w', 'b', 1, 'CN', '2026-12-03', 'watch', 'forward', 1)")
    # a v1 slot pointing at a revision that does not exist: exactly the defect the composite key fixes
    connection.execute("INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel,"
                       " mode, created_at_ms) VALUES ('w', 'b', 9, 'CN', '2026-12-04', 'watch', 'forward', 2)")
    connection.execute("INSERT INTO attempts (workspace_id, attempt_id, slot_id, attempt_no, request_key,"
                       " job_state, started_at_ms) SELECT 'w', 'a-orphan', slot_id, 1, 'k', 'queued', 1"
                       " FROM day_slots WHERE session_date='2026-12-04'")
    connection.execute("INSERT INTO input_manifests (workspace_id, manifest_id, slot_id, request_key, content_json,"
                       " content_digest, created_at_ms) VALUES ('w', 'm-1', (SELECT slot_id FROM day_slots WHERE"
                       " session_date='2026-12-03'), 'k1', '{}', 'd', 1)")
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms)"
                       " VALUES ('w', 's-good', (SELECT slot_id FROM day_slots WHERE session_date='2026-12-03'),"
                       " 1, 'k1', 'm-1', 'd1', ?, 'current', 1)",
                       (json.dumps({"schemaVersion": 2, "bindingId": "b", "bindingRevision": 1, "market": "CN",
                                    "sessionDate": "2026-12-03", "channel": "watch", "mode": "forward"},
                                   sort_keys=True),))
    connection.execute("INSERT INTO snapshots (workspace_id, snapshot_id, slot_id, revision_no, request_key,"
                       " manifest_id, content_digest, payload_json, validity, published_at_ms)"
                       " VALUES ('w', 's-nomanifest', (SELECT slot_id FROM day_slots WHERE"
                       " session_date='2026-12-03'), 2, 'k2', NULL, 'd2', '{}', 'current', 2)")
    connection.execute("INSERT INTO snapshot_items (workspace_id, snapshot_id, instrument_id, rank)"
                       " VALUES ('w', 's-nomanifest', 'i1', 1)")
    connection.commit()
    connection.close()


def test_migration_to_v2_preserves_data_and_quarantines_orphans(tmp_path):
    from modules.recommendation.backend.store import MIGRATIONS
    if 2 not in MIGRATIONS:
        pytest.fail("the schema v2 migration is missing")
    path = tmp_path / "v1.sqlite3"
    build_v1_database(path)
    store = Store(path)
    assert store.migrate() >= 2
    rows = store._conn().execute(  # noqa: SLF001
        "SELECT snapshot_id FROM snapshots WHERE workspace_id='w'").fetchall()
    assert [row["snapshot_id"] for row in rows] == ["s-good"]  # traceable history survives
    quarantined = {row["table_name"] for row in store._conn().execute(  # noqa: SLF001
        "SELECT DISTINCT table_name FROM quarantine_v1").fetchall()}
    assert {"day_slots", "attempts", "snapshots", "snapshot_items"} <= quarantined
    with pytest.raises(sqlite3.IntegrityError):
        store._conn().execute(  # noqa: SLF001
            "INSERT INTO day_slots (workspace_id, binding_id, revision, market, session_date, channel, mode,"
            " created_at_ms) VALUES ('w', 'b', 42, 'CN', '2026-12-05', 'watch', 'forward', 3)")
    binding = store._conn().execute(  # noqa: SLF001
        "SELECT active_revision FROM bindings WHERE workspace_id='w'").fetchone()
    assert binding["active_revision"] == 1  # v1's effective revision is preserved, not silently re-decided
    assert store.get_manifest("w", "m-1")["content"] == {}  # the preserved manifest reads back
    store.close()


def test_failed_migration_rolls_back_and_stays_retryable(tmp_path):
    import modules.recommendation.backend.store as store_module
    original = dict(store_module.MIGRATIONS)

    def broken(connection) -> None:
        connection.execute("CREATE TABLE broken_v2 (x TEXT)")
        raise RuntimeError("disk exploded mid-migration")

    if hasattr(store_module, "Migration"):
        store_module.MIGRATIONS[2] = store_module.Migration(version=2, apply=broken)
    else:
        store_module.MIGRATIONS[2] = broken
    try:
        store = Store(tmp_path / "recommendation" / "store.sqlite3")
        with pytest.raises(RuntimeError):
            store.migrate()  # v1 lands, the broken v2 rolls back
        tables = {row["name"] for row in store._conn().execute(  # noqa: SLF001
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "broken_v2" not in tables  # the failed version rolled back completely
        version = int(store._conn().execute(  # noqa: SLF001
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"])
        assert version == 1
        del store_module.MIGRATIONS[2]
        assert store.migrate() >= 1  # the store stays usable and retryable
        store.close()
    finally:
        store_module.MIGRATIONS.clear()
        store_module.MIGRATIONS.update(original)
