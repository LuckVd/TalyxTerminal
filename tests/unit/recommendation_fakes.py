"""Synthetic fixtures and fakes for the recommendation module's unit tests. No real data, no network, no Host."""
from __future__ import annotations

from datetime import UTC, date, datetime

from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    JobState,
    Outcome,
    Publication,
    SignalPin,
    Validity,
)

WORKSPACE = "11111111-1111-4111-8111-111111111111"
OTHER_WORKSPACE = "22222222-2222-4222-8222-222222222222"
SESSION = date(2026, 12, 3)


class FakeClock:
    """A controllable trusted clock for lease expiry and takeover tests."""

    def __init__(self, start_ms: int = 1_765_000_000_000):
        self.now_ms = start_ms

    def advance(self, milliseconds: int) -> None:
        self.now_ms += milliseconds

    def __call__(self) -> int:
        return self.now_ms


def activate_live(store, workspace_id: str, binding_id: str, revision: int = 1) -> None:
    """Record the revision's technical validation, then make it the binding's live version. M1.2 gates activation
    on recorded validation evidence; the receipt here is the unit-test stand-in for M2's real parity evidence."""
    if hasattr(store, "record_revision_validation"):
        store.record_revision_validation(workspace_id, binding_id, revision,
                                         {"parity": "passed", "kind": "unit_historical_validation"})
    store.activate_revision(workspace_id, binding_id, revision, expected_active_revision=None)


def activating_a_binding(store, workspace_id: str, binding_id: str, *, revision: int = 1,
                         activation: str = "enabled") -> None:
    """The explicit acts M1.1/M1.2 require: validate, activate one real revision, then set the binding's activation."""
    from modules.recommendation.backend.domain import Activation

    activate_live(store, workspace_id, binding_id, revision)
    store.set_activation(workspace_id, binding_id, expected_current_revision=revision,
                         activation=Activation(activation))


def validating_attempt(store, workspace_id: str, slot_id: int, key: str) -> str:
    """One attempt walked to ``validating``: the only state a publication may succeed from."""
    attempt = store.record_attempt(workspace_id, slot_id, request_key=key)
    for state in (JobState.CHECKING, JobState.RUNNING, JobState.VALIDATING):
        store.update_attempt(workspace_id, attempt["attemptId"], job_state=state)
    return attempt["attemptId"]


def binding_config(binding_id: str = "3f7a6c1e-8b21-4c5d-9e0f-1a2b3c4d5e6f",
                   channels: frozenset[Channel] = frozenset({Channel.WATCH, Channel.DECISION})) -> BindingConfig:
    return BindingConfig(
        binding_id=binding_id,
        object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
        baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
        source_digest="a" * 64,
        params_digest="b" * 64,
        settings_digest="c" * 64,
        engine_identity="python 3.13 / engine 2.0.0rc8",
        adapter_kind=AdapterKind.RANKED_TARGETS,
        signal_pins=(SignalPin(parameter="signal", version_id="ver-5165bcf4042e"),),
        channels=channels,
    )


def payload(*, binding_id: str, revision: int = 1, session_date: date = SESSION,
            channel: str = Channel.WATCH.value, mode: str = "forward", outcome: str = Outcome.SELECTED.value,
            validity: str = Validity.CURRENT.value, targets: list[dict] | None = None,
            events: list[dict] | None = None) -> dict:
    return {
        "schemaVersion": 2,
        "bindingId": binding_id,
        "bindingRevision": revision,
        "market": "CN",
        "sessionDate": session_date.isoformat(),
        "channel": channel,
        "mode": mode,
        "outcome": outcome,
        "validity": validity,
        "publication": Publication.RESEARCH_ONLY.value,
        "snapshotId": "s3",
        "decisionId": None,
        "lastDecisionId": "d1",
        "targets": targets if targets is not None else [],
        "events": events or [],
        "reasonCodes": [],
    }


def ranked_targets(count: int = 20, weight_each: float = 0.0475) -> list[dict]:
    return [{"instrumentId": f"vi2_{index:016d}", "rank": index, "score": round(1.0 / index, 9),
             "weight": weight_each, "direction": "long", "reasonCodes": []} for index in range(1, count + 1)]


def aware(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


class SyntheticRunSource:
    """The isolated-seed stand-in for the formal Quant evidence source (M2-B.1): it pages a synthetic run
    registry the way ``quant.list_runs`` does, proves workspace ownership from the rows, and hands over the
    fixture materials only after the proof verifies — a failed proof hands over no materials at all, exactly
    like the formal chain. ``tamper`` lets a test forge the proof the way the acceptance counterexamples did
    (a foreign workspace, a foreign object, a bare ``{"verified": true}``): the recorder must refuse every one
    of them, because it never trusts the proof's identity fields blindly."""

    def __init__(self, run, *, workspace: str, registry: list[dict] | None = None, tamper=None):
        from tests.unit.recommendation_evidence_fixture import materials_response

        self.workspace = workspace
        self._materials = materials_response(run)
        self._registry = registry if registry is not None else [dict(run.run_record)]
        self._tamper = tamper
        self.calls: list[tuple[str, str]] = []

    def collect(self, object_id: str, run_id: str) -> dict:
        self.calls.append((object_id, run_id))
        rows = [row for row in self._registry
                if row.get("objectId") == object_id and row.get("id") == run_id
                and row.get("state") == "completed" and row.get("workspaceId") == self.workspace]
        if len(rows) == 1:
            proof = {"verified": True, "code": None, "objectId": object_id, "runId": run_id,
                     "scope": "workspace", "stateFilter": "completed",
                     "runWorkspaceId": rows[0]["workspaceId"], "pages": 1,
                     "note": "synthetic list_runs proof"}  # i18n: ignore
        else:
            proof = {"verified": False, "code": "run_not_in_workspace", "objectId": object_id,
                     "runId": run_id, "scope": "workspace", "stateFilter": "completed", "pages": 1,
                     "note": "synthetic list_runs proof"}  # i18n: ignore
        if self._tamper is not None:
            proof = self._tamper(proof)
        return {"ownership": proof, "materials": self._materials if proof.get("verified") else None}
