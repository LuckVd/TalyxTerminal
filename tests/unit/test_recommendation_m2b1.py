"""M2-B.1 regression tests: the independent acceptance review's counterexamples, written before the fix.

Each test reproduces one demonstrated acceptance finding against the recording chain and asserts the behaviour
the fix had to produce (the pre-fix run of this scenario set failed 16 of the 18 — recorded in the M2-B.1
report):

* P0 source authenticity (findings 1–5): a forged or incomplete workspace-ownership proof, and a binding whose
  object or baseline run was swapped, must refuse the whole recording — no history row may be written from an
  unproven source, and the formal chain binds workspace, binding revision (read back from the store), object,
  original run, request run, materials run and expectation set together. The forged proofs are injected through
  the same source protocol the formal path uses, because the recorder accepts no ownership dictionaries at all.
* P0 cash weight compatibility (finding 6): the confirmed long-only-equal remaining-cash budget contract derives
  the remaining cash with high-precision summation after the positive targets verify — a native ledger without a
  CASH line records correctly, an explicit line is independently cross-checked, a wrong one refuses, and the
  store's own budget gate is untouched.
* P0 execution evidence integrity (findings 7–8): corrupt order JSON, a count that disagrees with the orders,
  and missing evidence columns are structured rejections — never silently coerced into empty arrays; a legal
  zero-order section stays distinct from corrupt evidence.
* P1 batch integrity (finding 9): a failure in the middle of a recording batch leaves no partial history behind,
  a completed batch survives a later failed batch, and a retry after a fixed failure is idempotent.
* P1 query filters (finding 10): every filter applies before LIMIT, with a stable order.
* P1 execution facts (finding 11): the ledger's own order facts and post-order actual positions are preserved,
  and the real execution time is explicitly unknown rather than borrowed from the decision instant; the
  rejected-order sample keeps target, zero fill and zero actual as separate facts.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest

from modules.recommendation.backend.adapters.ranked import RankedHistoryAdapter, identity_of
from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    LongOnlyEqualBudget,
    Mode,
)
from modules.recommendation.backend.history import query_history, record_run_history
from modules.recommendation.backend.providers.evidence import GoldenExpectations
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_evidence_fixture import (
    HALTED_CODE,
    RUN_ID,
    SECTION_B_NS,
    WEIGHT_EACH,
    build_synthetic_run,
)
from tests.unit.recommendation_fakes import SyntheticRunSource

WORKSPACE = "history-workspace"
OTHER_WORKSPACE = "another-workspace"
OTHER_OBJECT = "99999999-9999-4999-8999-999999999999"

LEDGER = "output/strategy/rebalances.parquet"


def make_config(run=None, **overrides) -> BindingConfig:
    fields = dict(binding_id=str(uuid.uuid4()),
                  object_id=run.object_id if run else OTHER_OBJECT,
                  baseline_run_id=run.run_id if run else RUN_ID,
                  source_digest="d" * 64,
                  params_digest=run.expectations["paramsDigest"] if run else "p" * 64,
                  settings_digest="s" * 64,
                  engine_identity="synthetic-engine-1", adapter_kind=AdapterKind.RANKED_TARGETS,
                  channels=frozenset({Channel.DECISION, Channel.SIMULATION}),
                  budget=LongOnlyEqualBudget(weight_each=WEIGHT_EACH,
                                             cash_weight=round(1.0 - (0 if run is None else
                                                                      run.expectations["investFraction"]), 10)
                                             if run else 0.145))
    fields.update(overrides)
    return BindingConfig(**fields)


@pytest.fixture()
def store():
    store = Store(":memory:")
    store.migrate()
    return store


def bind(store, run, **overrides) -> BindingConfig:
    config = make_config(run, **overrides)
    store.create_binding(WORKSPACE, config)
    return config


def record(store, run, expectations, *, binding, source=None, workspace: str = WORKSPACE):
    """The recording gate takes a source, not materials: the synthetic source proves workspace ownership over
    the fixture's run registry exactly like the formal Quant source does, then hands over the materials."""
    src = source if source is not None else SyntheticRunSource(run, workspace=workspace)
    return record_run_history(store, workspace_id=workspace, binding_id=binding.binding_id, revision=1,
                              source=src, expectations=expectations, request_run_id=run.run_id)


def audit_actions(store, workspace: str = WORKSPACE) -> list[str]:
    return [row["action"] for row in store._conn().execute(
        "SELECT action FROM audit_log WHERE workspace_id=?", (workspace,)).fetchall()]


def rewrite_ledger(fixture, mutate_row) -> None:
    """Rewrite the strategy ledger rows in place; ``mutate_row`` gets the row dict (``at`` is milliseconds)."""
    path = fixture.root / LEDGER
    table = parquet.read_table(path)
    rows = table.to_pylist()
    for row in rows:
        mutate_row(row)
    parquet.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)


def ledger_targets_edit(mutate):
    def mutate_row(row):
        row["targets"] = json.dumps(mutate(int(row["at"]), json.loads(row["targets"])))
    return mutate_row


def test_the_formal_quant_source_chains_proof_then_materials(monkeypatch, tmp_path):
    """The formal source (the class the real service runs on) proves workspace ownership with the public
    list_runs proof and only then reads the materials through the public contract — a failed proof hands over
    no materials at all, and there is no way to hand the recorder a fabricated proof instead."""
    from modules.recommendation.backend.providers.run_source import QuantEvidenceSource

    class StubProbe:
        def __init__(self, verified):
            self.verified = verified
            read_calls: list[str] = []

            class Client:
                async def read_run_materials(self, payload, *, workspace):
                    read_calls.append(payload["runId"])
                    return {"runId": payload["runId"], "paths": {"invocation.json": str(tmp_path / "i.json")}}

            self.client = Client()
            self.read_calls = read_calls

        async def prove_ownership(self, object_id, run_id):
            if self.verified:
                return {"verified": True, "objectId": object_id, "runId": run_id, "runWorkspaceId": WORKSPACE,
                        "scope": "workspace", "stateFilter": "completed", "pages": 1}
            return {"verified": False, "code": "run_not_in_workspace"}

    probe = StubProbe(verified=True)
    monkeypatch.setattr("modules.recommendation.backend.providers.run_source.QuantProbe", lambda ctx, workspace: probe)
    source = QuantEvidenceSource(ctx=None, workspace=WORKSPACE)
    collected = asyncio.run(source.collect("obj", "run-1"))
    assert collected["ownership"]["verified"] is True
    assert collected["materials"]["runId"] == "run-1"
    assert probe.read_calls == ["run-1"]                     # materials read only after the proof verified

    probe = StubProbe(verified=False)
    monkeypatch.setattr("modules.recommendation.backend.providers.run_source.QuantProbe", lambda ctx, workspace: probe)
    source = QuantEvidenceSource(ctx=None, workspace=WORKSPACE)
    collected = asyncio.run(source.collect("obj", "run-1"))
    assert collected["ownership"]["verified"] is False
    assert collected["materials"] is None
    assert probe.read_calls == []                            # the chain stopped before any material read


# ── P0 findings 1–4: a forged or incomplete ownership proof must record nothing ──────────────────────────────────────


def test_a_forged_ownership_proof_with_a_foreign_run_workspace_records_nothing(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    forged = SyntheticRunSource(run, workspace=WORKSPACE,
                                tamper=lambda proof: {**proof, "runWorkspaceId": OTHER_WORKSPACE})
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding, source=forged)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "ownership_proof_incomplete"
    assert query_history(store, WORKSPACE) == []
    assert query_history(store, OTHER_WORKSPACE) == []


def test_a_forged_ownership_proof_with_a_foreign_object_records_nothing(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    forged = SyntheticRunSource(run, workspace=WORKSPACE,
                                tamper=lambda proof: {**proof, "objectId": OTHER_OBJECT})
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding, source=forged)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "ownership_proof_incomplete"
    assert query_history(store, WORKSPACE) == []


def test_a_forged_ownership_proof_with_a_foreign_run_records_nothing(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    forged = SyntheticRunSource(run, workspace=WORKSPACE,
                                tamper=lambda proof: {**proof, "runId": "run-someone-else"})
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding, source=forged)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "ownership_proof_incomplete"
    assert query_history(store, WORKSPACE) == []


def test_an_ownership_proof_without_provenance_is_rejected(store, tmp_path):
    """A bare ``{"verified": true}`` claims the conclusion without the proof: no objectId, no run, no workspace,
    no paged scope — the recording gate must refuse it like any other unproven source."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    forged = SyntheticRunSource(run, workspace=WORKSPACE, tamper=lambda proof: {"verified": True})
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding, source=forged)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "ownership_proof_incomplete"
    assert query_history(store, WORKSPACE) == []


# ── P0 finding 5: a swapped binding object or baseline run cannot record the original evidence ────────────────────────


def test_a_tampered_binding_object_cannot_record_original_evidence(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run, object_id=OTHER_OBJECT)
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "ownership_proof_not_verified"
    assert query_history(store, WORKSPACE) == []


def test_a_tampered_binding_baseline_run_cannot_record_original_evidence(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run, baseline_run_id="run-other-baseline")
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "baseline_run_mismatch"
    assert query_history(store, WORKSPACE) == []


def test_a_source_of_another_workspace_is_refused(store, tmp_path):
    """The recorder's workspace is the trusted context: a source pinned to another workspace cannot feed it,
    even when the run registry would match."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    other = SyntheticRunSource(run, workspace=OTHER_WORKSPACE, registry=[dict(run.run_record)])
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding, source=other)
    assert refused.value.code == "evidence_not_verified"
    assert refused.value.details["code"] == "workspace_context_mismatch"
    assert query_history(store, WORKSPACE) == []


def test_an_adapter_identity_or_channel_the_recorder_does_not_carry_is_refused(store, tmp_path):
    """The stored revision must pin exactly the ranked-targets adapter's kind and version, and only the channels
    that adapter carries may be recorded."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    expectations = GoldenExpectations.from_dict(run.expectations)
    wrong_kind = bind(store, run, adapter_kind=AdapterKind.TIMING)
    with pytest.raises(DomainError) as refused:
        record(store, run, expectations, binding=wrong_kind)
    assert refused.value.details["code"] == "adapter_identity_mismatch"
    wrong_version = bind(store, run, adapter_version=2)
    with pytest.raises(DomainError) as refused:
        record(store, run, expectations, binding=wrong_version)
    assert refused.value.details["code"] == "adapter_identity_mismatch"
    watch_channel = bind(store, run, channels=frozenset({Channel.DECISION, Channel.WATCH}))
    with pytest.raises(DomainError) as refused:
        record(store, run, expectations, binding=watch_channel, source=SyntheticRunSource(
            run, workspace=WORKSPACE))
    assert refused.value.details["code"] == "adapter_channel_unsupported"
    assert query_history(store, WORKSPACE) == []


# ── P0 finding 6: cash under the confirmed remaining-cash budget contract ─────────────────────────────────────────────


def test_a_ledger_without_a_cash_line_derives_the_remaining_cash(store, tmp_path):
    """The confirmed long-only-equal remaining-cash contract: after the positive targets verify, the remaining
    cash is derived with high-precision summation — a native ledger that carries no CASH entry at all records
    correctly instead of dying in the store's budget gate."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    rewrite_ledger(run, ledger_targets_edit(lambda at, targets:
                                            {k: v for k, v in targets.items() if k != "CASH"}))
    result = record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert result["verdict"] == "passed"
    assert len(query_history(store, WORKSPACE)) == 4
    for row in query_history(store, WORKSPACE, channel="decision"):
        payload = store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]
        assert abs(payload["targetCashWeight"] - 0.145) <= 1e-9
        assert payload["cashSource"] == "derived"


def test_the_top20_equal_weight_contract_derives_five_percent_cash(store, tmp_path):
    """The real #8 semantics on the confirmed contract: 20 positive targets at 4.75% each derive the remaining
    5% cash when the native ledger carries no CASH line — not hardcoded, derived, and recorded as derived."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE, positive_targets=20, ledger_cash=False)
    binding = bind(store, run, budget=LongOnlyEqualBudget(weight_each=0.0475, cash_weight=0.05))
    result = record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert result["verdict"] == "passed"
    assert result["totals"]["positiveTargets"] == 40
    decisions = query_history(store, WORKSPACE, channel="decision")
    assert len(decisions) == 2 and len(query_history(store, WORKSPACE, channel="simulation")) == 2
    for row in decisions:
        payload = store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]
        assert len(payload["targets"]) == 20
        assert all(abs(target["weight"] - 0.0475) <= 1e-9 for target in payload["targets"])
        assert abs(payload["targetCashWeight"] - 0.05) <= 1e-9      # 20 × 4.75% → 5% cash, derived
        assert payload["cashSource"] == "derived"
        assert payload["explicitZeroTargetSymbols"] == ["600223.SH"]


def test_an_explicit_cash_line_is_cross_checked_and_recorded_as_explicit(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE, positive_targets=20, ledger_cash=True)
    binding = bind(store, run, budget=LongOnlyEqualBudget(weight_each=0.0475, cash_weight=0.05))
    result = record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert result["verdict"] == "passed"
    for row in query_history(store, WORKSPACE, channel="decision"):
        payload = store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]
        assert abs(payload["targetCashWeight"] - 0.05) <= 1e-9
        assert payload["cashSource"] == "explicit"


def test_a_wrong_explicit_cash_line_is_rejected(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE, positive_targets=20, ledger_cash=True)
    binding = bind(store, run, budget=LongOnlyEqualBudget(weight_each=0.0475, cash_weight=0.05))
    rewrite_ledger(run, ledger_targets_edit(lambda at, targets: {**targets, "CASH": 0.30}))
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "ledger_cash_mismatch" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_the_store_budget_gate_still_refuses_and_rolls_the_batch_back(store, tmp_path):
    """The derivation never weakens the store's own budget gate: a binding configured for another cash weight
    refuses at publication — and the refusal rolls back the whole batch, leaving no partial history."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run, budget=LongOnlyEqualBudget(weight_each=WEIGHT_EACH, cash_weight=0.05))
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert refused.value.code == "weight_budget_mismatch"
    assert query_history(store, WORKSPACE) == []
    assert "history_batch_failed" in audit_actions(store)


# ── P0 findings 7–8: corrupt execution evidence is a structured rejection, never a silent empty array ─────────────────


def test_corrupt_orders_json_is_a_structured_rejection_and_records_nothing(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    expectations = GoldenExpectations.from_dict(run.expectations)

    def corrupt_section_b(row):
        if int(row["at"]) == SECTION_B_NS // 1_000_000:
            row["orders"] = '{"orders": [broken'
    rewrite_ledger(run, corrupt_section_b)
    with pytest.raises(DomainError) as refused:
        record(store, run, expectations, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_orders_corrupt" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_a_count_that_does_not_match_the_orders_is_rejected(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    rewrite_ledger(run, lambda row: row.update({"count": 999}))
    with pytest.raises(DomainError) as refused:
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_count_mismatch" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_missing_execution_columns_are_rejected_but_legal_empty_lists_pass(store, tmp_path):
    """Missing evidence and proven-empty evidence are different facts: a null ``actual``/``unfilled`` column is
    a missing-evidence rejection with its own stable code, while an explicit empty list with count 0 is a legal
    zero-order section — and a corrupt parse is a third code again."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    expectations = GoldenExpectations.from_dict(run.expectations)

    def strip(row):
        row["actual"] = None
        row["unfilled"] = None
    rewrite_ledger(run, strip)
    with pytest.raises(DomainError) as refused:
        record(store, run, expectations, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_unfilled_missing" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_a_legal_zero_order_section_is_kept_distinct_from_corrupt_evidence(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    base = dict(run.expectations)
    for key in ("exampleDecision", "exampleSymbol", "exampleOrders", "exampleFilled", "exampleRejected"):
        base.pop(key, None)                      # the example pins 3 orders; this ledger legitimately carries none
    expectations = GoldenExpectations.from_dict(base)

    def no_orders(row):
        row["orders"] = json.dumps([])
        row["count"] = 0
        row["unfilled"] = json.dumps([])
    rewrite_ledger(run, no_orders)
    result = record(store, run, expectations, binding=binding)
    assert result["verdict"] == "passed"
    # both sections decided; neither carries a simulation snapshot (no orders existed), and neither is corrupt
    assert len(query_history(store, WORKSPACE, channel="decision")) == 2
    assert len(query_history(store, WORKSPACE, channel="simulation")) == 0


# ── P1 finding 9: batch integrity — no partial history from a failed recording ────────────────────────────────────────


def test_a_mid_batch_failure_leaves_no_partial_history(store, tmp_path):
    """The second section's decision slot is leased by another worker: the batch must fail as a whole — the
    first section's already-built channels must not survive as 'complete history'."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    slot_b = store.ensure_slot(WORKSPACE, binding.binding_id, 1, binding.market, date(2019, 5, 6),
                               Channel.DECISION, Mode.REPLAY)
    store.acquire_lease(WORKSPACE, slot_b, "another-worker", 600_000, explicit_validation=True)
    with pytest.raises(DomainError):
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    assert query_history(store, WORKSPACE) == []
    assert store._conn().execute("SELECT COUNT(*) AS n FROM snapshots WHERE workspace_id=?",
                                 (WORKSPACE,)).fetchone()["n"] == 0
    assert store._conn().execute("SELECT COUNT(*) AS n FROM attempts WHERE workspace_id=?",
                                 (WORKSPACE,)).fetchone()["n"] == 0
    assert store._conn().execute("SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=?",
                                 (WORKSPACE,)).fetchone()["n"] == 1   # only the pre-existing slot remains
    leaked = store._conn().execute("SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=? AND"
                                   " lease_owner='history-replay'", (WORKSPACE,)).fetchone()["n"]
    assert leaked == 0                                    # no lease of the failed batch leaked
    assert "history_batch_failed" in audit_actions(store)


def test_a_retry_after_a_fixed_failure_is_idempotent(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    expectations = GoldenExpectations.from_dict(run.expectations)
    slot_b = store.ensure_slot(WORKSPACE, binding.binding_id, 1, binding.market, date(2019, 5, 6),
                               Channel.DECISION, Mode.REPLAY)
    lease = store.acquire_lease(WORKSPACE, slot_b, "another-worker", 600_000, explicit_validation=True)
    with pytest.raises(DomainError):
        record(store, run, expectations, binding=binding)
    assert query_history(store, WORKSPACE) == []
    store.release_lease(WORKSPACE, slot_b, lease.token)
    first = record(store, run, expectations, binding=binding)
    second = record(store, run, expectations, binding=binding)
    assert second["recorded"] == first["recorded"]
    assert len(query_history(store, WORKSPACE)) == 4
    assert all(row["revisionNo"] == 1 for row in query_history(store, WORKSPACE))


def test_a_completed_batch_survives_a_later_failed_batch(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    completed = query_history(store, WORKSPACE)
    assert len(completed) == 4
    other = bind(store, run)                       # a second binding for the same run
    slot_b = store.ensure_slot(WORKSPACE, other.binding_id, 1, other.market, date(2019, 5, 6),
                               Channel.DECISION, Mode.REPLAY)
    store.acquire_lease(WORKSPACE, slot_b, "another-worker", 600_000, explicit_validation=True)
    with pytest.raises(DomainError):
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=other)
    assert query_history(store, WORKSPACE) == completed           # the completed batch is untouched


def test_an_interrupted_batch_leaves_nothing_behind(store, tmp_path, monkeypatch):
    """A crash in the middle of the batch (any exception, not just a domain refusal) rolls the whole
    transaction back: no snapshot, no slot, no attempt, no lease survives a process-level interruption —
    the same semantics a killed process gets from SQLite's uncommitted-transaction rollback."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    original = Store._publish_history_snapshot
    calls = {"n": 0}

    def crash_on_second(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt                     # simulate the process dying mid-batch
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Store, "_publish_history_snapshot", crash_on_second)
    with pytest.raises(KeyboardInterrupt):
        record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    for table in ("snapshots", "attempts", "input_manifests", "day_slots"):
        count = store._conn().execute(f"SELECT COUNT(*) AS n FROM {table} WHERE workspace_id=?",
                                      (WORKSPACE,)).fetchone()["n"]
        assert count == 0, table
    leaked = store._conn().execute("SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=? AND"
                                   " lease_owner IS NOT NULL", (WORKSPACE,)).fetchone()["n"]
    assert leaked == 0


# ── P1 finding 10: filters apply before LIMIT, with a stable order ────────────────────────────────────────────────────


def test_filters_apply_before_limit_with_a_stable_order(store, tmp_path):
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    updated = query_history(store, WORKSPACE, outcome="updated")
    assert len(updated) == 2
    limited = query_history(store, WORKSPACE, outcome="updated", limit=1)
    assert len(limited) == 1                                  # the filter ran before LIMIT
    assert limited[0]["snapshotId"] == updated[0]["snapshotId"]   # and the order is stable
    decided_limit = query_history(store, WORKSPACE, outcome="decided", limit=1)
    assert len(decided_limit) == 1 and decided_limit[0]["outcome"] == "decided"
    combined = query_history(store, WORKSPACE, outcome="decided", channel="decision", limit=1)
    assert len(combined) == 1 and combined[0]["channel"] == "decision"
    by_run = query_history(store, WORKSPACE, run_id=run.run_id, outcome="updated", limit=1)
    assert len(by_run) == 1 and by_run[0]["outcome"] == "updated"
    repeated = [query_history(store, WORKSPACE, outcome="updated", limit=1) for _ in range(3)]
    assert all(batch == limited for batch in repeated)


# ── P1 finding 11: execution facts are preserved and execution time is explicitly unknown ─────────────────────────────


def test_order_events_carry_the_ledger_facts_and_explicit_unknown_times(store, tmp_path):
    """The native ledger's order facts (side/qty/filled/price/status/reason) are preserved verbatim, the
    post-order actual weights ride with the simulation, and the real execution time stays explicitly unknown —
    the decision instant is never reused as orderAt or fillAt."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    simulated = store.get_snapshot(WORKSPACE, next(row for row in
                                                   query_history(store, WORKSPACE, channel="simulation")
                                                   if row["sessionDate"] == "2019-01-11")["snapshotId"])["payload"]
    events = simulated["events"]
    assert len(events) == 2
    for event in events:
        assert event["payload"]["side"] == "Buy" and event["payload"]["qty"] == 100.0
        assert event["payload"]["filled"] == 100.0 and event["payload"]["price"] == 10.0
        assert event["payload"]["status"] == "Filled"
        assert event["payload"]["orderAt"] is None and event["payload"]["orderAtKnown"] is False
        assert event["payload"]["timeAnchor"] == "ledger_row_instant"
    assert simulated["simulation"]["executionTimes"]["orderAt"] == "unknown"
    assert simulated["simulation"]["executionTimes"]["fillAt"] == "unknown"
    actual = simulated["simulation"]["actualWeights"]
    assert actual["600220.SH"] == pytest.approx(100.0 * 10.0 / 1_000_000, abs=1e-9)
    assert actual["600219.SH"] == pytest.approx(100.0 * 10.0 / 1_000_000, abs=1e-9)


def test_a_rejected_order_keeps_target_zero_fill_and_zero_actual_position(store, tmp_path):
    """The rejected-order sample: the halted stock keeps its original target, its order was rejected with zero
    filled, and the post-order actual weight for it is the explicit zero the native ledger writes — three
    independent facts from the ledger."""
    run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)
    binding = bind(store, run)
    record(store, run, GoldenExpectations.from_dict(run.expectations), binding=binding)
    decision = store.get_snapshot(WORKSPACE, next(row for row in
                                                  query_history(store, WORKSPACE, channel="decision")
                                                  if row["sessionDate"] == "2019-05-06")["snapshotId"])["payload"]
    halted = next(row for row in decision["ranking"] if row["symbol"] == HALTED_CODE)
    target = next(row for row in decision["targets"] if row["instrumentId"] == halted["instrumentId"])
    assert target["weight"] == WEIGHT_EACH and target["rank"] == 17   # the target is kept despite the rejection
    simulated = store.get_snapshot(WORKSPACE, next(row for row in
                                                   query_history(store, WORKSPACE, channel="simulation")
                                                   if row["sessionDate"] == "2019-05-06")["snapshotId"])["payload"]
    rejected = [event for event in simulated["events"] if event["payload"]["status"] == "Rejected"]
    assert len(rejected) == 1 and rejected[0]["payload"]["name"] == HALTED_CODE
    assert rejected[0]["payload"]["filled"] == 0.0 and rejected[0]["payload"]["qty"] == 100.0
    assert simulated["simulation"]["actualWeights"][HALTED_CODE] == 0.0   # no post-order position, explicitly
    assert any(entry["name"] == HALTED_CODE for entry in simulated["simulation"]["unfilled"])


def test_the_adapter_mapping_stays_generic_over_the_extraction_facts():
    """The adapter maps whatever the verified extraction carries — the new cash and execution facts ride the
    same generic mapping, with no #8 constants anywhere in it."""
    section = {
        "decisionAtNs": 1_547_190_000_000_000_000, "decisionAtMs": 1_547_190_000_000,
        "decisionAt": "2019-01-11T07:00:00+00:00", "decisionId": "run-x-1547190000000000000",
        "decisionVersion": 3,
        "coverage": {"poolTotal": 7, "ranked": 7},
        "ranking": [{"nativeInstrument": f"n{index}", "instrumentId": f"vi2_{index}", "symbol": f"S{index}",
                     "rank": index, "score": index / 100, "weight": 0.10 if index <= 3 else 0.0,
                     "selected": index <= 3} for index in range(1, 8)],
        "targets": [{"instrumentId": f"vi2_{index}", "symbol": f"S{index}", "rank": index,
                     "signalValue": index / 100, "targetWeight": 0.10,
                     "reasonCode": "ranked_lowest_published_score"} for index in range(1, 4)],
        "explicitZeroTargetSymbols": ["S7"],
        "targetCashWeight": 0.70, "cashSource": "derived", "targetCashDerivedWeight": 0.70,
        "simulation": {"ordersCount": 1, "orderStatusCounts": {"Filled": 1},
                       "orders": [{"name": "S1", "side": "Buy", "qty": 10.0, "filled": 10.0, "price": 2.5,
                                   "status": "Filled", "reason": None}],
                       "unfilled": [],
                       "actualWeights": {"S1": 0.12},
                       "executionTimes": {"orderAt": "unknown", "fillAt": "unknown",
                                          "evidence": "ledger_row_instant_only"}},
    }
    adapter = RankedHistoryAdapter()
    identity = identity_of(make_config(), 2, source_run_id="run-x", timezone="Asia/Shanghai",
                           observed_at="2026-12-13T00:00:00Z")
    decision = adapter.payload(section, Channel.DECISION, identity=identity)
    assert decision["targetCashWeight"] == 0.70 and decision["cashSource"] == "derived"
    assert decision["explicitZeroTargetSymbols"] == ["S7"]
    simulation = adapter.payload(section, Channel.SIMULATION, identity=identity)
    assert simulation["simulation"]["actualWeights"] == {"S1": 0.12}
    assert simulation["simulation"]["orders"][0]["price"] == 2.5
    assert simulation["simulation"]["orders"][0]["qty"] == 10.0
    assert simulation["events"][0]["payload"]["orderAtKnown"] is False
    with pytest.raises(ValueError):
        adapter.payload(section, Channel.WATCH, identity=identity)
