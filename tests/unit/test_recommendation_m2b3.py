"""M2-B.3 final-close regressions: the acceptance round's two directed findings, written before the fix.

* P0 explicit zero-position evidence (finding 1): the golden rejected-order sample's fourth fact had a hole —
  ``_finite(post_weight) and float(post_weight) > 0`` treated *absent* evidence as a satisfied zero: a missing
  ``actual`` key or an empty ``actual`` map slipped through and the run was still recorded. The golden line now
  demands the target symbol *explicitly present* in ``actual`` with a legal finite weight exactly zero. Missing
  evidence and a proven nonzero position refuse with two distinguishable codes, and the whole verification
  refuses with nothing recorded. A golden-sample constraint only — never generalized into "every rejected order
  (or every zero-weight target) must hold nothing".
* P1 order direction contract (finding 2): the native producer's ledger orders carry ``side`` as ``Buy`` /
  ``Sell`` (``modules/quant/native/strategy_report.py``, ``order_rows``). The synthetic fixture said ``buy`` and
  the consumer accepted any non-empty string (``INVALID`` included). The fixture now speaks the producer's
  mapping and the consumer refuses any string outside the producer's two directions with its own code; both
  legal directions survive into the history payloads verbatim. The Quant native producer itself is untouched.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest

from modules.recommendation.backend.adapters.ranked import RankedHistoryAdapter
from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    LongOnlyEqualBudget,
)
from modules.recommendation.backend.history import query_history, record_run_history
from modules.recommendation.backend.providers import evidence as evidence_module
from modules.recommendation.backend.providers.evidence import GoldenExpectations
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_evidence_fixture import (
    HALTED_CODE,
    SECTION_A_NS,
    SECTION_B_NS,
    build_synthetic_run,
)
from tests.unit.recommendation_fakes import SyntheticRunSource

WORKSPACE = "history-workspace"
LEDGER = "output/strategy/rebalances.parquet"
EXAMPLE_SECTION_MS = SECTION_B_NS // 1_000_000
OTHER_SECTION_MS = SECTION_A_NS // 1_000_000


def producer_order_sides() -> tuple[str, ...]:
    """The ledger order directions, read from the producer's own mapping site — ``order_rows`` turns the native
    engine's side into the ledger's ``Buy``/``Sell``. The producer module is read as text, never imported: it
    only resolves inside the native runner environment."""
    source = (Path(__file__).resolve().parents[2] / "modules/quant/native/strategy_report.py") \
        .read_text(encoding="utf-8")
    block = re.search(r'"side": "(Buy|Sell)" if str\(value\.get\("side"\)\) == "BUY" else "(Buy|Sell)"', source)
    assert block is not None, "the native side mapping site moved; update this contract test"
    return (block.group(1), block.group(2))


def make_config(run) -> BindingConfig:
    return BindingConfig(
        binding_id=str(uuid.uuid4()),
        object_id=run.object_id, baseline_run_id=run.run_id,
        source_digest="d" * 64, params_digest=run.expectations["paramsDigest"], settings_digest="s" * 64,
        engine_identity="synthetic-engine-1", adapter_kind=AdapterKind.RANKED_TARGETS,
        channels=frozenset({Channel.DECISION, Channel.SIMULATION}),
        budget=LongOnlyEqualBudget(weight_each=run.expectations["weightEach"],
                                   cash_weight=round(1.0 - run.expectations["investFraction"], 10)))


@pytest.fixture()
def store():
    store = Store(":memory:")
    store.migrate()
    return store


@pytest.fixture()
def run(tmp_path):
    return build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)


@pytest.fixture()
def binding(store, run):
    config = make_config(run)
    store.create_binding(WORKSPACE, config)
    return config


def record(store, run, *, binding=None, expectations=None):
    return record_run_history(store, workspace_id=WORKSPACE, binding_id=binding.binding_id, revision=1,
                              source=SyntheticRunSource(run, workspace=WORKSPACE),
                              expectations=expectations or GoldenExpectations.from_dict(run.expectations),
                              request_run_id=run.run_id)


def rewrite_ledger(fixture, mutate_row, *, at_ms: int | None = None) -> None:
    path = fixture.root / LEDGER
    table = parquet.read_table(path)
    rows = table.to_pylist()
    for row in rows:
        if at_ms is not None and int(row["at"]) != at_ms:
            continue
        mutate_row(row)
    parquet.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)


def edit_orders(fixture, mutate_order, *, at_ms: int | None = None) -> None:
    def mutate_row(row):
        row["orders"] = json.dumps([mutate_order(order) for order in json.loads(row["orders"])])
    rewrite_ledger(fixture, mutate_row, at_ms=at_ms)


def edit_actual(fixture, mutate_actual, *, at_ms: int | None = None) -> None:
    def mutate_row(row):
        row["actual"] = json.dumps(mutate_actual(json.loads(row["actual"])))
    rewrite_ledger(fixture, mutate_row, at_ms=at_ms)


def simulation_payload(store, run, session_date: str) -> dict:
    row = next(item for item in query_history(store, WORKSPACE, channel="simulation")
               if item["sessionDate"] == session_date)
    return store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]


def statuses(report: dict) -> dict:
    return {entry["check"]: entry for entry in report["checks"]}


# ── P0: the golden sample demands explicit zero-position evidence ─────────────────────────────────────────────────────


@pytest.fixture(params=["missing key", "empty map", "null", "string", "NaN"])
def absent_weight(request, run):
    """One shape per missing-evidence form: each leaves the example symbol without a readable zero-position
    proof in the example section's ``actual`` map."""
    shape = request.param

    def poison(actual):
        if shape == "missing key":
            return {key: value for key, value in actual.items() if key != HALTED_CODE}
        if shape == "empty map":
            return {}
        if shape == "null":
            return {**actual, HALTED_CODE: None}
        if shape == "string":
            return {**actual, HALTED_CODE: "oops"}
        return {**actual, HALTED_CODE: float("nan")}
    edit_actual(run, poison, at_ms=EXAMPLE_SECTION_MS)
    return shape


def test_the_golden_example_refuses_missing_zero_position_evidence(store, binding, run, absent_weight):
    """The fourth fact is *evidence*, not an assumption: a missing ``actual`` key, an empty map, a null, a
    non-numeric weight or a NaN all leave the sample without zero-position proof — the golden line refuses with
    its own code (distinct from a proven nonzero position) and nothing is recorded."""
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "example_post_order_position_unknown" in refused.value.details["failedCodes"]
    assert "example_post_order_position_nonzero" not in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_the_golden_example_refuses_a_negative_post_order_weight_as_nonzero(store, binding, run):
    """Only an explicit zero satisfies the golden line: a small negative weight is finite but not zero, so it
    refuses as a *position*, not as missing evidence."""
    edit_actual(run, lambda actual: {**actual, HALTED_CODE: -0.001}, at_ms=EXAMPLE_SECTION_MS)
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert "example_post_order_position_nonzero" in refused.value.details["failedCodes"]
    assert "example_post_order_position_unknown" not in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_the_zero_position_demand_stays_scoped_to_the_golden_example(store, binding, run):
    """The constraint never generalizes: a residual 1% weight for the example symbol in the *other* decision
    section — where no golden example is pinned and no order exists — is the ledger's own fact and passes."""
    edit_actual(run, lambda actual: {**actual, HALTED_CODE: 0.01}, at_ms=OTHER_SECTION_MS)
    result = record(store, run, binding=binding)
    assert result["verdict"] == "passed"
    payload = simulation_payload(store, run, "2019-01-11")
    assert payload["simulation"]["actualWeights"][HALTED_CODE] == 0.01
    example = simulation_payload(store, run, "2019-05-06")
    assert example["simulation"]["actualWeights"][HALTED_CODE] == 0.0


def test_the_golden_line_passes_on_the_explicit_zero(store, binding, run):
    """The untouched fixture — the rejected symbol explicitly at 0.0 — is the positive shape: the golden line
    accepts the explicit zero the native ledger writes for an unheld target."""
    result = record(store, run, binding=binding)
    assert result["verdict"] == "passed"
    assert query_history(store, WORKSPACE)


# ── P1: the order direction contract follows the producer's Buy/Sell ──────────────────────────────────────────────────


@pytest.fixture(params=["INVALID", "buy", "SELL"])
def illegal_side(request):
    return request.param


def test_an_order_side_outside_the_producer_contract_is_rejected(store, binding, run, illegal_side):
    """The ledger's direction contract is exactly the producer's two mappings: any other string — ``INVALID``,
    the old fixture's lowercase ``buy``, or the raw engine's uppercase ``SELL`` — is refused with its own code,
    and nothing is recorded."""
    edit_orders(run, lambda order: {**order, "side": illegal_side}, at_ms=EXAMPLE_SECTION_MS)
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_order_side_invalid" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_both_producer_directions_are_legal_and_preserved(store, binding, run):
    """A ``Sell`` order is as legal as a ``Buy``: the verification passes and the direction survives verbatim
    into the simulation order facts and the order events."""
    edit_orders(run, lambda order: {**order, "side": "Sell"} if order["name"] == "600219.SH" else order,
                at_ms=OTHER_SECTION_MS)
    result = record(store, run, binding=binding)
    assert result["verdict"] == "passed"
    payload = simulation_payload(store, run, "2019-01-11")
    assert payload["simulation"]["orders"][1]["side"] == "Sell"
    sides = {event["payload"]["name"]: event["payload"]["side"] for event in payload["events"]}
    assert sides == {"600220.SH": "Buy", "600219.SH": "Sell"}


def test_the_consumer_direction_contract_follows_the_native_producer(run):
    """The consumer's legal side set is exactly the producer's mapping site output, and the synthetic ledger
    speaks only those directions — neither side can drift back to a private ``buy``/``INVALID`` world."""
    producer = producer_order_sides()
    assert set(producer) == {"Buy", "Sell"}
    assert evidence_module.ORDER_SIDES == frozenset(producer)
    rows = parquet.read_table(run.root / LEDGER).to_pylist()
    sides = [order["side"] for row in rows for order in json.loads(row["orders"])]
    assert sides and all(side in evidence_module.ORDER_SIDES for side in sides)


def test_the_adapter_mapping_keeps_the_producer_direction_verbatim():
    """The adapter maps the verified facts generically — a producer direction rides the mapping unchanged."""
    section = {
        "decisionAtNs": 1_547_190_000_000_000_000, "decisionAtMs": 1_547_190_000_000,
        "decisionAt": "2019-01-11T07:00:00+00:00", "decisionId": "run-x-1547190000000000000",
        "decisionVersion": 3,
        "coverage": {"poolTotal": 7, "ranked": 7},
        "ranking": [{"nativeInstrument": "n1", "instrumentId": "vi2_1", "symbol": "S1",
                     "rank": 1, "score": 0.01, "weight": 0.10, "selected": True}],
        "targets": [{"instrumentId": "vi2_1", "symbol": "S1", "rank": 1,
                     "signalValue": 0.01, "targetWeight": 0.10,
                     "reasonCode": "ranked_lowest_published_score"}],
        "explicitZeroTargetSymbols": [],
        "targetCashWeight": 0.90, "cashSource": "derived", "targetCashDerivedWeight": 0.90,
        "simulation": {"ordersCount": 1, "orderStatusCounts": {"Filled": 1},
                       "orders": [{"name": "S1", "side": "Sell", "qty": 10.0, "filled": 10.0, "price": 2.5,
                                   "status": "Filled", "reason": None}],
                       "unfilled": [],
                       "actualWeights": {"S1": 0.12},
                       "executionTimes": {"orderAt": "unknown", "fillAt": "unknown",
                                          "evidence": "ledger_row_instant_only"}},
    }
    adapter = RankedHistoryAdapter()
    identity = {"bindingId": "b", "bindingRevision": 2, "market": "CN", "sourceRunId": "run-x",
                "adapterVersion": 1, "timezone": "Asia/Shanghai", "observedAt": "2026-12-13T00:00:00Z"}
    simulation = adapter.payload(section, Channel.SIMULATION, identity=identity)
    assert simulation["simulation"]["orders"][0]["side"] == "Sell"
    assert simulation["events"][0]["payload"]["side"] == "Sell"
