"""M2-B tests: the ranked history adapter, replay history in the M1 store, and workspace-isolated queries.

The chain under test is the real one end to end on the synthetic isolated seed: the module's own public evidence
consumer verifies the run (workspace ownership proven, complete expectations, every check green) *with* the M2-B
extraction, the ranked adapter maps each accepted section into per-channel store payloads, the M1 store walks its
own gates (slot, fenced lease, sealed evidence manifest, fenced publication), and the queries read the history
back — by strategy (binding), by original run and by decision date, always inside one workspace.

Nothing here touches production; the real pilot #8 golden chain stays explicitly blocked until an authorized
evidence export exists, and the test suite pins that refusal too.
"""
from __future__ import annotations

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
    Outcome,
    Validity,
    is_live_notification,
)
from modules.recommendation.backend.history import history_detail, query_history, record_run_history
from modules.recommendation.backend.providers.evidence import GoldenExpectations, expectations_of
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_evidence_fixture import (
    EXCLUDED_AT_DECISION,
    HALTED_CODE,
    INVEST_FRACTION,
    REPORT_DIR,
    RUN_ID,
    SECTION_A_NS,
    WEIGHT_EACH,
    _native,
    _stable,
    build_synthetic_run,
    score,
)
from tests.unit.recommendation_fakes import SyntheticRunSource

WORKSPACE = "history-workspace"
OTHER_WORKSPACE = "another-workspace"


def make_config(run=None, **overrides) -> BindingConfig:
    fields = dict(binding_id=str(uuid.uuid4()),
                  object_id=run.object_id if run else "2a2a0000-0000-4000-8000-000000000001",
                  baseline_run_id=run.run_id if run else RUN_ID,
                  source_digest="d" * 64,
                  params_digest=run.expectations["paramsDigest"] if run else "p" * 64,
                  settings_digest="s" * 64,
                  engine_identity="synthetic-engine-1", adapter_kind=AdapterKind.RANKED_TARGETS,
                  channels=frozenset({Channel.DECISION, Channel.SIMULATION}),
                  budget=LongOnlyEqualBudget(weight_each=WEIGHT_EACH, cash_weight=0.145))
    fields.update(overrides)
    return BindingConfig(**fields)


@pytest.fixture()
def run(tmp_path):
    return build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)


@pytest.fixture()
def expectations(run):
    return GoldenExpectations.from_dict(run.expectations)


@pytest.fixture()
def store():
    store = Store(":memory:")
    store.migrate()
    return store


@pytest.fixture()
def binding(store, run):
    config = make_config(run)
    store.create_binding(WORKSPACE, config)
    return config


def record(store, binding, run, expectations, *, workspace: str = WORKSPACE, source=None):
    """The recording gate takes a source, not materials: the synthetic source proves workspace ownership over
    the fixture's run registry exactly like the formal Quant source does, then hands over the materials."""
    src = source if source is not None else SyntheticRunSource(run, workspace=workspace)
    return record_run_history(store, workspace_id=workspace, binding_id=binding.binding_id, revision=1,
                              source=src, expectations=expectations, request_run_id=RUN_ID)


# ── the happy chain: verified extraction → per-channel replay snapshots ──────────────────────────────────────────────


def test_the_verified_run_records_every_section_with_the_three_kinds_separated(store, binding, run, expectations):
    result = record(store, binding, run, expectations)
    assert result["verdict"] == "passed"
    assert result["totals"]["acceptedSections"] == 2
    assert result["totals"]["rankingRows"] == 40 and result["totals"]["positiveTargets"] == 36
    assert [entry["sessionDate"] for entry in result["recorded"]] == ["2019-01-11", "2019-05-06"]
    assert all(sorted(entry["channels"]) == ["decision", "simulation"] for entry in result["recorded"])

    decision_rows = query_history(store, WORKSPACE, channel="decision", mode="replay")
    simulation_rows = query_history(store, WORKSPACE, channel="simulation", mode="replay")
    assert len(decision_rows) == 2 and len(simulation_rows) == 2

    first = store.get_snapshot(WORKSPACE, decision_rows[0]["snapshotId"])["payload"]
    assert first["channel"] == "decision" and first["outcome"] == Outcome.DECIDED.value
    assert first["mode"] == Mode.REPLAY.value and first["validity"] == Validity.HISTORICAL.value
    assert first["publication"] == "research_only"
    assert first["decisionId"] == f"{RUN_ID}-{SECTION_A_NS}"
    assert len(first["targets"]) == 18 and [row["rank"] for row in first["targets"]] == list(range(1, 19))
    assert len(first["ranking"]) == 20                      # the complete ranking, not a top summary
    assert all(row["instrumentId"] and row["instrumentId"].startswith("vi2_") for row in first["ranking"])
    assert sum(row["selected"] for row in first["ranking"]) == 18
    assert first["targetCashWeight"] == 0.145
    assert first["explicitZeroTargetSymbols"] == ["600201.SH", "600202.SH", "600223.SH"]
    assert "simulation" not in first                        # simulation facts live in their own channel

    simulated = store.get_snapshot(WORKSPACE, simulation_rows[0]["snapshotId"])["payload"]
    assert simulated["outcome"] == Outcome.UPDATED.value
    assert simulated["decisionId"] == first["decisionId"]   # the simulation of the same original decision
    assert len(simulated["events"]) == 2                    # section A's two orders, from the ledger only
    assert "targets" not in simulated                      # never a target derived from orders
    assert simulated["simulation"]["orderStatusCounts"] == {"Filled": 2}


def test_the_roundtrip_keeps_the_example_semantics(store, binding, run, expectations):
    """The synthetic mirror of the 2019-05-06 acceptance line: the halted stock keeps its original target — the
    rejected order changes nothing about it — and the facts stay separable."""
    record(store, binding, run, expectations)
    section_b = next(row for row in query_history(store, WORKSPACE, channel="decision")
                     if row["sessionDate"] == "2019-05-06")
    payload = store.get_snapshot(WORKSPACE, section_b["snapshotId"])["payload"]
    halted = next(row for row in payload["ranking"] if row["symbol"] == HALTED_CODE)
    assert halted["rank"] == 17 and halted["weight"] == WEIGHT_EACH and halted["selected"] is True
    target = next(row for row in payload["targets"] if row["instrumentId"] == halted["instrumentId"])
    assert target["weight"] == WEIGHT_EACH and target["rank"] == 17

    simulated = store.get_snapshot(WORKSPACE, next(row for row in query_history(store, WORKSPACE,
                                                                                 channel="simulation")
                                                   if row["sessionDate"] == "2019-05-06")["snapshotId"])["payload"]
    rejected = [event for event in simulated["events"] if event["payload"]["status"] == "Rejected"]
    assert len(rejected) == 1 and rejected[0]["payload"]["name"] == HALTED_CODE
    assert rejected[0]["payload"]["filled"] == 0.0
    assert any(entry["name"] == HALTED_CODE for entry in simulated["simulation"]["unfilled"])


def test_history_queries_are_workspace_isolated_and_filterable(store, binding, run, expectations):
    record(store, binding, run, expectations)
    assert len(query_history(store, WORKSPACE)) == 4
    assert len(query_history(store, WORKSPACE, binding_id=binding.binding_id)) == 4
    assert len(query_history(store, WORKSPACE, run_id=RUN_ID)) == 4
    one_day = query_history(store, WORKSPACE, date_from=date(2019, 5, 6), date_to=date(2019, 5, 6))
    assert len(one_day) == 2 and {row["channel"] for row in one_day} == {"decision", "simulation"}
    assert len(query_history(store, WORKSPACE, outcome="decided")) == 2
    assert query_history(store, OTHER_WORKSPACE) == []            # another workspace sees nothing
    assert query_history(store, WORKSPACE, run_id="run-other") == []
    assert query_history(store, WORKSPACE, binding_id=str(uuid.uuid4())) == []
    detail = history_detail(store, WORKSPACE, one_day[0]["snapshotId"])
    assert len(detail["items"]) == 18                              # decision items: the positive targets
    assert [item["rank"] for item in detail["items"]] == list(range(1, 19))
    assert len(detail["payload"]["ranking"]) == 20                 # full ranking rides in the payload


def test_replay_records_are_never_live_and_never_notify(store, binding, run, expectations):
    record(store, binding, run, expectations)
    for row in query_history(store, WORKSPACE):
        assert row["mode"] == "replay" and row["validity"] == "historical"
        payload = store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]
        assert payload["replay"]["sourceRunId"] == RUN_ID
        assert is_live_notification(payload) is False
    assert store.pending_outbox(WORKSPACE) == []                   # history never notifies


def test_a_retry_reproduces_the_original_publication(store, binding, run, expectations):
    first = record(store, binding, run, expectations)
    second = record(store, binding, run, expectations)             # same run content, same request keys
    assert second["recorded"] == first["recorded"]                 # identical snapshot ids, channel for channel
    rows = query_history(store, WORKSPACE)
    assert len(rows) == 4
    assert all(row["revisionNo"] == 1 for row in rows)             # no duplicate revisions were appended
    audit_actions = [entry["action"] for entry in store._conn().execute(
        "SELECT action FROM audit_log WHERE workspace_id=?", (WORKSPACE,)).fetchall()]
    assert "snapshot_reused" in audit_actions and "manifest_reused" in audit_actions


def test_a_changed_result_under_the_same_request_key_is_a_conflict(store, binding, run, expectations):
    """The same request key with a different business result blocks: nothing is replaced, the original stands."""
    record(store, binding, run, expectations)
    original = query_history(store, WORKSPACE)

    # a consistent score change (ranking + frozen signal agree) that keeps every check green — only the result moves
    new_score = (score(20) + score(18)) / 2            # between the rank-1 and rank-3 neighbours of rank 2
    ranking_path = run.root / REPORT_DIR / "report-ranking.parquet"
    table = parquet.read_table(ranking_path)
    values = table.column("value").to_pylist()
    values[1] = new_score                              # section A rank 2 (slot 19)
    parquet.write_table(table.set_column(table.schema.get_field_index("value"), "value", pa.array(values)),
                        ranking_path)
    signals_path = run.root / "library-values.parquet"
    table = parquet.read_table(signals_path)
    values = table.column("value").to_pylist()
    for index, row in enumerate(table.to_pylist()):
        if row["instrument"] == _native(19) and int(row["ts_init"]) == SECTION_A_NS:
            values[index] = new_score
    parquet.write_table(table.set_column(table.schema.get_field_index("value"), "value", pa.array(values)),
                        signals_path)

    with pytest.raises(DomainError) as error:
        record(store, binding, run, expectations)
    assert error.value.code == "nondeterministic"
    assert query_history(store, WORKSPACE) == original             # the original publication stands untouched


def test_unverified_or_tampered_evidence_records_nothing(store, binding, run, expectations):
    """No full pass, no rows: an unproven workspace, a rejected run or the real baseline's refusal all leave the
    store empty — the store never accepts unverified history."""
    with pytest.raises(DomainError) as unproven:
        record(store, binding, run, expectations,
               source=SyntheticRunSource(run, workspace=WORKSPACE, registry=[]))
    assert unproven.value.code == "evidence_not_verified"
    assert query_history(store, WORKSPACE) == []

    def swap(table):
        ranks = table.column("rank").to_pylist()
        ranks[0], ranks[1] = ranks[1], ranks[0]
        return table.set_column(table.schema.get_field_index("rank"), "rank", pa.array(ranks))
    ranking_path = run.root / REPORT_DIR / "report-ranking.parquet"
    parquet.write_table(swap(parquet.read_table(ranking_path)), ranking_path)
    with pytest.raises(DomainError) as tampered:
        record(store, binding, run, expectations)
    assert tampered.value.code == "evidence_not_verified"
    assert query_history(store, WORKSPACE) == []
    assert store._conn().execute("SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=?",
                                 (WORKSPACE,)).fetchone()["n"] == 0


def test_golden_numbers_are_verified_period_by_period_not_only_by_count(store, binding, run, expectations):
    """The synthetic mirror of the acceptance line: every period, every instrument — id, rank order, score and
    weight are compared against the fixture's own ground truth, and the example period keeps its halted stock
    with 4.75% and a rejected order that changes nothing (G01/G02 shape, synthetic evidence)."""
    from tests.unit.recommendation_evidence_fixture import (
        MEMBERS_AT_DECISION,
        SECTIONS_NS,
        TARGETS_PER_SECTION,
        _code,
        rank_of,
        ranked_slots,
    )
    result = record(store, binding, run, expectations)
    assert result["totals"] == {"decisionEvents": 2, "acceptedSections": 2, "skippedEvents": 0,
                                "rankingRows": 2 * MEMBERS_AT_DECISION,
                                "positiveTargets": 2 * TARGETS_PER_SECTION}
    assert result["totals"]["rankingRows"] == 40 and result["totals"]["positiveTargets"] == 36

    decisions = query_history(store, WORKSPACE, channel="decision")
    assert [row["sessionDate"] for row in decisions] == ["2019-01-11", "2019-05-06"]
    for row, section_ns in zip(decisions, SECTIONS_NS):
        payload = store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]
        slots = ranked_slots()
        expected_ranking = [{"instrumentId": _stable(slot), "symbol": _code(slot), "rank": rank_of(slot),
                             "score": score(slot),
                             "weight": WEIGHT_EACH if slot > EXCLUDED_AT_DECISION else 0.0,
                             "selected": slot > EXCLUDED_AT_DECISION} for slot in slots]
        carried = [{key: item[key] for key in ("instrumentId", "symbol", "rank", "score", "weight", "selected")}
                   for item in payload["ranking"]]
        assert carried == expected_ranking                    # per section: id, order, score, weight — all rows
        assert payload["targets"] == [
            {"instrumentId": _stable(slot), "rank": rank_of(slot), "score": score(slot),
             "weight": WEIGHT_EACH, "direction": "long", "reasonCodes": []}
            for slot in slots if slot > EXCLUDED_AT_DECISION]
        assert payload["targetCashWeight"] == round(1.0 - INVEST_FRACTION, 10)
        assert len(payload["targets"]) == TARGETS_PER_SECTION
        manifest = store.get_manifest(WORKSPACE, payload["inputManifestId"])
        assert manifest["content"]["sourceRunId"] == RUN_ID
        assert manifest["content"]["decisionAtNs"] == section_ns
        assert manifest["content"]["adapter"]["kind"] == "ranked_targets"
        assert manifest["content"]["referenceDigests"]        # the sealed evidence manifest carries the digests
        assert manifest["content"]["expectationSet"]["complete"] is True


def test_the_real_golden_baseline_refuses_to_bless_a_synthetic_recording(store, binding, run):
    """The registered pilot8 set refuses this synthetic run at the recording gate too — the real golden chain
    stays blocked until an authorized export exists, and nothing can fake its pass."""
    with pytest.raises(DomainError) as blocked:
        record(store, binding, run, expectations_of("pilot8-csi500-lowvol-monthly"))
    assert blocked.value.code == "evidence_not_verified"
    assert query_history(store, WORKSPACE) == []
    assert blocked.value.details["failedCodes"] and "run_identity_mismatch" in blocked.value.details["failedCodes"]


def test_the_adapter_mapping_is_generic_over_the_extraction_shape():
    """The adapter maps whatever the verified extraction carries — section sizes, weights and cash are data, not
    constants; nothing in the mapping knows #8's numbers."""
    section = {
        "decisionAtNs": 1_547_190_000_000_000_000, "decisionAtMs": 1_547_190_000_000,
        "decisionAt": "2019-01-11T07:00:00+00:00", "decisionId": "run-x-1547190000000000000",
        "decisionVersion": 3,
        "coverage": {"poolTotal": 7, "ranked": 7},
        "ranking": [{"nativeInstrument": f"n{index}", "instrumentId": f"vi2_{index}", "symbol": f"S{index}",
                     "rank": index, "score": index / 100, "weight": 0.10 if index <= 3 else 0.0,
                     "selected": index <= 3} for index in range(1, 8)],
        "targets": [{"instrumentId": f"vi2_{index}", "symbol": f"S{index}", "rank": index, "signalValue": index / 100,
                     "targetWeight": 0.10, "reasonCode": "ranked_lowest_published_score"}
                    for index in range(1, 4)],
        "explicitZeroTargetSymbols": ["S7"],
        "targetCashWeight": 0.70,
        "simulation": {"ordersCount": 1,
                       "orderStatusCounts": {"Filled": 1},
                       "orders": [{"name": "S1", "status": "Filled", "filled": 10.0, "reason": None}],
                       "unfilled": []},
    }
    adapter = RankedHistoryAdapter()
    identity = identity_of(make_config(), 2, source_run_id="run-x", timezone="Asia/Shanghai",
                           observed_at="2026-12-13T00:00:00Z")
    decision = adapter.payload(section, Channel.DECISION, identity=identity)
    assert len(decision["targets"]) == 3 and len(decision["ranking"]) == 7
    assert decision["targetCashWeight"] == 0.70 and decision["explicitZeroTargetSymbols"] == ["S7"]
    assert decision["bindingRevision"] == 2 and decision["sessionDate"] == "2019-01-11"
    simulation = adapter.payload(section, Channel.SIMULATION, identity=identity)
    assert len(simulation["events"]) == 1 and simulation["events"][0]["eventKey"].endswith("-order-0")
    with pytest.raises(ValueError):
        adapter.payload(section, Channel.WATCH, identity=identity)
