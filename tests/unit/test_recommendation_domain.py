"""Recommendation domain logic on synthetic data: states, fingerprints, validation, classification, comparison.
G09 (payload refusal) and G10 (state semantics) subsets that belong to M1."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from modules.recommendation.backend import domain
from modules.recommendation.backend.domain import (
    Activation,
    BindingConfig,
    Channel,
    CoverageClass,
    DomainError,
    JobState,
    Mode,
    Outcome,
    ReasonCode,
    Validity,
    assert_transition,
    canonical_json,
    classify_coverage,
    classify_decision,
    content_digest,
    diff_watch,
    request_key,
    validate_snapshot_payload,
)
from tests.unit.recommendation_fakes import aware, binding_config, payload, ranked_targets

# ── binding configuration ──────────────────────────────────────────────────────────────────────────────────────────


def test_binding_config_roundtrip_and_digest_is_stable():
    config = binding_config()
    restored = BindingConfig.from_dict(config.to_dict())
    assert restored == config
    assert config.digest() == restored.digest()
    assert len(config.digest()) == 64


def test_binding_config_refuses_incomplete_frozen_evidence():
    with pytest.raises(DomainError, match="bindingId"):
        binding_config(binding_id="not-a-uuid")
    stripped = binding_config().__dict__.copy()
    stripped.pop("binding_id")
    with pytest.raises(DomainError) as incomplete:
        BindingConfig(**{**stripped, "binding_id": binding_config().binding_id, "source_digest": ""})
    assert incomplete.value.code == "invalid_source"
    assert "source_digest" in incomplete.value.details["missing"]
    with pytest.raises(DomainError, match="adapter version"):
        BindingConfig(**{**binding_config().__dict__, "adapter_version": 0})


def test_activation_defaults_to_disabled_and_only_enabled_runs():
    domain.assert_task_allowed(Activation.ENABLED)
    for blocked in (Activation.DISABLED, Activation.PAUSED):
        with pytest.raises(DomainError):
            domain.assert_task_allowed(blocked)


# ── canonical representation and requestKey ────────────────────────────────────────────────────────────────────────


def test_request_key_ignores_key_order_and_non_semantic_fields():
    semantic = {"slot": {"binding": "b", "day": "2026-12-03"}, "inputs": {"versionId": "ver-1"}}
    other_order = {"inputs": {"versionId": "ver-1"}, "slot": {"day": "2026-12-03", "binding": "b"}}
    with_noise = {"slot": {"binding": "b", "day": "2026-12-03"}, "inputs": {"versionId": "ver-1"},
                  "observedAt": "2026-12-03T20:40:00+08:00", "tookMs": 4211, "attemptId": "x"}
    assert request_key(semantic) == request_key(other_order) == request_key(with_noise)
    assert request_key(semantic) != request_key({**semantic, "inputs": {"versionId": "ver-2"}})


def test_request_key_keeps_semantic_clocks_and_refuses_bad_values():
    base = {"dataThrough": "2026-12-03T07:00:00Z"}
    assert request_key(base) != request_key({**base, "dataThrough": "2026-12-04T07:00:00Z"})
    with pytest.raises(DomainError, match="NaN"):
        canonical_json({"score": float("nan")})
    with pytest.raises(DomainError, match="timezone"):
        canonical_json({"at": domain.datetime(2026, 12, 3)})
    assert content_digest({"at": aware(2026, 12, 3, 7)}) == content_digest(
        {"at": datetime(2026, 12, 3, 15, tzinfo=timezone(timedelta(hours=8)))})


# ── job state machine ──────────────────────────────────────────────────────────────────────────────────────────────


def test_happy_path_walks_the_documented_pipeline():
    path = [JobState.QUEUED, JobState.CHECKING, JobState.WAITING_DATA, JobState.CHECKING, JobState.RUNNING,
            JobState.VALIDATING, JobState.SUCCEEDED]
    for current, following in zip(path, path[1:]):
        assert_transition(current, following)


@pytest.mark.parametrize("current,following", [
    (JobState.QUEUED, JobState.RUNNING),
    (JobState.RUNNING, JobState.CHECKING),
    (JobState.WAITING_MARKET, JobState.RUNNING),
    (JobState.VALIDATING, JobState.RUNNING),
    (JobState.SUCCEEDED, JobState.CHECKING),
    (JobState.FAILED, JobState.QUEUED),
])
def test_illegal_transitions_are_refused(current, following):
    with pytest.raises(DomainError):
        assert_transition(current, following)


def test_waiting_states_may_return_to_checking_and_any_active_state_may_fail():
    assert_transition(JobState.WAITING_DATA, JobState.CHECKING)
    for state in JobState:
        if state in domain._TERMINAL_JOB_STATES:
            if state is JobState.FAILED:
                continue  # the idempotent stay is allowed; a terminal state refuses everything else
            with pytest.raises(DomainError):
                assert_transition(state, JobState.CHECKING)
        elif state is JobState.UNKNOWN:
            with pytest.raises(DomainError):
                assert_transition(state, JobState.FAILED)  # only an evidenced reconciliation moves unknown onward
        else:
            assert_transition(state, JobState.FAILED)


def test_success_is_only_reachable_from_validating():
    for state in (JobState.QUEUED, JobState.CHECKING, JobState.WAITING_MARKET, JobState.WAITING_DATA,
                  JobState.RUNNING, JobState.UNKNOWN):
        with pytest.raises(DomainError):
            assert_transition(state, JobState.SUCCEEDED)
    assert_transition(JobState.VALIDATING, JobState.SUCCEEDED)  # and only from there


# ── payload validation: the G09 subset ─────────────────────────────────────────────────────────────────────────────


def base_payload() -> dict:
    return payload(binding_id="3f7a6c1e-8b21-4c5d-9e0f-1a2b3c4d5e6f", targets=ranked_targets(2))


def decided_payload() -> dict:
    """A decision-channel decided payload: the one combination the long-only-equal budget speaks to."""
    body = payload(binding_id="3f7a6c1e-8b21-4c5d-9e0f-1a2b3c4d5e6f", channel=Channel.DECISION.value,
                   outcome=Outcome.DECIDED.value, targets=ranked_targets(20))
    body.update({"decisionId": "d1", "decisionAt": 1_765_000_000_000, "targetCashWeight": 0.05})
    return body


def test_valid_payload_passes_including_budget_rule():
    checked = {**base_payload(), "targets": ranked_targets(20), "targetCashWeight": 0.05}
    validate_snapshot_payload(checked)
    validate_snapshot_payload(checked, budget_rule={"kind": "long_only_equal", "weightEach": 0.0475,
                                                    "cashWeight": 0.05})
    # the budget applies to the decided decision, whose targets are the original strategy's own
    validate_snapshot_payload(decided_payload(), budget_rule={"kind": "long_only_equal", "weightEach": 0.0475,
                                                              "cashWeight": 0.05})


@pytest.mark.parametrize("mutate,code", [
    (lambda p: {**p, "schemaVersion": 1}, "invalid_payload"),
    (lambda p: {**p, "outcome": "profitable"}, "invalid_payload"),
    (lambda p: {**p, "publication": "endorsed"}, "invalid_payload"),
    (lambda p: {**p, "targets": [{**ranked_targets(1)[0], "score": float("nan")}]}, "invalid_payload"),
    (lambda p: {**p, "targets": ranked_targets(2) + ranked_targets(1)}, "invalid_payload"),
    (lambda p: {**p, "targets": [row | {"rank": 1} for row in ranked_targets(2)]}, "invalid_payload"),
    (lambda p: {**p, "targets": [row | {"weight": 1.5} for row in ranked_targets(1)]}, "invalid_payload"),
    (lambda p: {**p, "targets": [row | {"reasonCodes": ["made_up"]} for row in ranked_targets(1)]},
     "invalid_payload"),
    (lambda p: {**p, "targets": [row | {"direction": "both"} for row in ranked_targets(1)]}, "invalid_payload"),
    (lambda p: {**p, "sessionDate": "not-a-date"}, "invalid_payload"),
])
def test_payload_rejections(mutate, code):
    with pytest.raises(DomainError) as failure:
        validate_snapshot_payload(mutate(base_payload()))
    assert failure.value.code == code


def test_budget_mismatches_are_refused_with_their_reason():
    checked = decided_payload()
    with pytest.raises(DomainError, match="weight each"):
        validate_snapshot_payload(checked, budget_rule={"kind": "long_only_equal", "weightEach": 0.05,
                                                        "cashWeight": 0.05})
    with pytest.raises(DomainError) as failure:
        validate_snapshot_payload(
            {**checked, "targets": ranked_targets(19)},
            budget_rule={"kind": "long_only_equal", "weightEach": 0.0475, "cashWeight": 0.05})
    assert failure.value.code == "weight_budget_mismatch"
    with pytest.raises(DomainError) as cash_failure:
        validate_snapshot_payload(
            {**checked, "targetCashWeight": 0.5},
            budget_rule={"kind": "long_only_equal", "weightEach": 0.0475, "cashWeight": 0.05})
    assert cash_failure.value.code == "weight_budget_mismatch"  # the payload's real cash weight is what counts
    with pytest.raises(DomainError) as no_cash:
        validate_snapshot_payload(
            {**checked, "targetCashWeight": None},
            budget_rule={"kind": "long_only_equal", "weightEach": 0.0475, "cashWeight": 0.05})
    assert no_cash.value.code == "weight_budget_mismatch"
    with pytest.raises(DomainError) as short:
        validate_snapshot_payload(
            {**checked, "targets": [row | {"direction": "short"} for row in ranked_targets(20)]},
            budget_rule={"kind": "long_only_equal", "weightEach": 0.0475, "cashWeight": 0.05})
    assert short.value.code == "weight_budget_mismatch"  # a long-only budget carries no short positions


def test_explicit_zero_targets_are_allowed_and_cash_closes_the_budget():
    rows = ranked_targets(2)
    rows.append({"instrumentId": "vi2_zero", "rank": 3, "score": 0.0, "weight": 0.0, "direction": "long",
                 "reasonCodes": [ReasonCode.STRATEGY_SKIPPED.value]})
    body = payload(binding_id="3f7a6c1e-8b21-4c5d-9e0f-1a2b3c4d5e6f", channel=Channel.DECISION.value,
                   outcome=Outcome.DECIDED.value, targets=rows)
    body.update({"decisionId": "d1", "decisionAt": 1_765_000_000_000,
                 "targetCashWeight": 1 - 2 * 0.0475})
    validate_snapshot_payload(body, budget_rule={"kind": "long_only_equal", "weightEach": 0.0475,
                                                 "cashWeight": 1 - 2 * 0.0475})


# ── outcome classification and coverage classes: the G10 subset ────────────────────────────────────────────────────


def test_decision_classification_separates_no_event_decided_skipped_and_cash():
    assert classify_decision([])["outcome"] is Outcome.NO_EVENT
    decided = classify_decision([{"tsMs": 1, "state": "rebalanced", "decisionId": "d1", "cashWeight": 0.05}])
    assert decided["outcome"] is Outcome.DECIDED and decided["decisionId"] == "d1"
    assert decided["explicitCash"] is False
    liquidated = classify_decision([{"tsMs": 2, "state": "rebalanced", "decisionId": "d2", "cashWeight": 1.0}])
    assert liquidated["outcome"] is Outcome.DECIDED and liquidated["explicitCash"] is True
    skipped = classify_decision([{"tsMs": 3, "state": "skipped", "reason": "Earlier orders are still open"}])
    assert skipped["outcome"] is Outcome.SKIPPED and skipped["decisionId"] is None
    with pytest.raises(DomainError, match="timestamp"):
        classify_decision([{"tsMs": 4, "state": "rebalanced"}, {"tsMs": 4, "state": "skipped"}])


def test_coverage_never_infers_suspension_from_absence():
    from modules.recommendation.backend import domain
    assert classify_coverage(None) is CoverageClass.UNKNOWN_MISSING
    assert classify_coverage({}) is CoverageClass.UNKNOWN_MISSING
    assert classify_coverage({"missingBars": True}) is CoverageClass.UNKNOWN_MISSING
    assert classify_coverage({"calendarDay": False}) is CoverageClass.UNKNOWN_MISSING
    assert classify_coverage({"stText": "… (ST)"}) is CoverageClass.UNKNOWN_MISSING
    assert classify_coverage({"suspended": True}) is CoverageClass.UNKNOWN_MISSING
    assert classify_coverage({"suspended": True, "evidence": {"jobId": "job_1"}}) is CoverageClass.UNKNOWN_MISSING
    trusted = {"suspended": True, "evidence": {"source": "market.read_research.suspensions", "from": "2026-12-03",
                                               "to": "2026-12-03", "receipt": {"jobId": "job_1"}}}
    domain.SUSPENSION_EVIDENCE_SOURCES = frozenset({"market.read_research.suspensions"})
    try:
        assert classify_coverage(trusted) is CoverageClass.CONFIRMED_SUSPENDED  # only a registered source confirms
    finally:
        domain.SUSPENSION_EVIDENCE_SOURCES = frozenset()
    assert classify_coverage(trusted) is CoverageClass.UNKNOWN_MISSING  # unregistered again: blocked, not inferred
    assert classify_coverage({"status": "valid"}) is CoverageClass.VALID
    assert classify_coverage({"status": "invalid"}) is CoverageClass.INVALID
    assert classify_coverage({"status": "not_applicable"}) is CoverageClass.NOT_APPLICABLE
    assert classify_coverage({"insufficientHistory": True}) is CoverageClass.INSUFFICIENT_HISTORY


def test_watch_diff_reports_first_observation_and_changes_by_instrument_id():
    identity = {"bindingId": "b", "bindingRevision": 1, "channel": Channel.WATCH.value, "mode": Mode.FORWARD.value,
                "recipeId": "lowvol-daily-v1"}
    def snapshot(snapshot_id, session, ranks):
        return {**identity, "snapshotId": snapshot_id, "sessionDate": session, "outcome": Outcome.SELECTED.value,
                "validity": Validity.CURRENT.value,
                "targets": [{"instrumentId": name, "rank": rank} for name, rank in ranks.items()]}
    first = diff_watch(None, snapshot("s1", "2026-12-03", {"a": 1, "b": 2}))
    assert first == {"first": True, "added": [], "removed": [], "retained": [], "rankChanges": {}}
    second = diff_watch(snapshot("s1", "2026-12-03", {"a": 1, "b": 2, "c": 3}),
                        snapshot("s2", "2026-12-04", {"b": 1, "d": 2, "a": 3}))
    assert second["added"] == ["d"] and second["removed"] == ["c"]
    assert sorted(second["retained"]) == ["a", "b"]
    assert second["rankChanges"] == {"a": -2, "b": 1}


def test_watch_diff_refuses_cross_version_and_failed_bases():
    identity = {"bindingId": "b", "bindingRevision": 1, "channel": Channel.WATCH.value, "mode": Mode.FORWARD.value,
                "recipeId": "lowvol-daily-v1"}
    current = {**identity, "snapshotId": "s2", "sessionDate": "2026-12-04", "outcome": Outcome.SELECTED.value,
               "validity": Validity.CURRENT.value, "targets": []}
    other_version = {**identity, "bindingRevision": 2, "snapshotId": "s1", "sessionDate": "2026-12-03",
                     "outcome": Outcome.SELECTED.value, "validity": Validity.CURRENT.value, "targets": []}
    with pytest.raises(DomainError, match="one binding revision"):
        diff_watch(other_version, current)
    failed = {**current, "outcome": Outcome.UNSUPPORTED.value}
    with pytest.raises(DomainError, match="comparison endpoint"):
        diff_watch(None, failed)
    expired_base = {**other_version, "bindingRevision": 1, "validity": Validity.EXPIRED.value}
    with pytest.raises(DomainError, match="comparison base"):
        diff_watch(expired_base, current)
