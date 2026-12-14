"""M2-B.2 regression tests: the independent acceptance round's two P0 findings, written before the fix.

The reviewer demonstrated that the consumer and the synthetic fixture shared the same wrong assumption about
the native Quant ledger's order contract, so a fully green suite could not see the defect:

* P0-1 native order fields (finding 1): the native producer serializes each ledger order as
  ``name/side/qty/filled/price/status/reason`` (``modules/quant/native/strategy_report.py``, the ``rebalances``
  ledger row) — the order quantity is ``qty``, not ``quantity``. The consumer must preserve the native quantity
  into the history payloads, must refuse an illegal quantity (missing, non-finite, negative, a string), and must
  refuse the inconsistency of a fill larger than the order. ``price`` is the one field the producer legitimately
  writes as ``None`` (an order that never traded has no price evidence).
* P0-2 the golden rejected-order sample (finding 2): the G02 acceptance line is four independent facts — target
  kept, order rejected, zero filled, *post-order actual weight zero*. The golden example check now verifies the
  fourth fact: a nonzero post-order position weight for the rejected example symbol refuses the verification.
  This is a golden-sample constraint only; it is not generalized into "every rejected order has no position".
* fixture correction (finding 3): the synthetic ledger must follow the native field set and units — ``qty`` for
  quantities, ``actual`` as position *weights* (quantity × price / equity, unheld targets explicitly 0.0),
  ``skipped`` as ``None`` — and a producer-contract compatibility test pins consumer and fixture to the
  producer's real field set so they can never share a wrong assumption again.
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
from modules.recommendation.backend.providers.evidence import (
    ORDER_FACT_KEYS,
    GoldenExpectations,
    consume_materials,
)
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_evidence_fixture import (
    HALTED_CODE,
    SECTION_B_NS,
    build_synthetic_run,
    materials_response,
)
from tests.unit.recommendation_fakes import SyntheticRunSource

WORKSPACE = "history-workspace"
LEDGER = "output/strategy/rebalances.parquet"
EXAMPLE_SECTION_MS = SECTION_B_NS // 1_000_000


def producer_order_keys() -> tuple[str, ...]:
    """The native strategy report's order keys, read from the Quant v0.3.5 producer's serialization site
    (``modules/quant/native/strategy_engine/report.py``) and mapped to the historical ledger's preserved fact
    keys (where ``instrument`` is stored under ``name``). Confirms ``qty`` (never ``quantity``) and the full
    set of execution facts stay pinned to the native producer."""
    source = (Path(__file__).resolve().parents[2] / "modules/quant/native/strategy_engine/report.py") \
        .read_text(encoding="utf-8")
    block = re.search(r"order_rows\.append\(\{(.*?)\}\)", source, re.DOTALL)
    assert block is not None, "the native order_rows serialization site moved; update this contract test"
    native_keys = tuple(re.findall(r'"([a-zA-Z_]+)":\s*', block.group(1)))
    assert "quantity" not in native_keys and "qty" in native_keys
    assert {"instrument", "side", "qty", "filled", "price", "status", "reason"} <= set(native_keys)
    return ("name", "side", "qty", "filled", "price", "status", "reason")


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


def rewrite_ledger(fixture, mutate_row) -> None:
    path = fixture.root / LEDGER
    table = parquet.read_table(path)
    rows = table.to_pylist()
    for row in rows:
        mutate_row(row)
    parquet.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)


def edit_orders(fixture, mutate_order, *, at_ms: int | None = None) -> None:
    def mutate_row(row):
        if at_ms is not None and int(row["at"]) != at_ms:
            return
        row["orders"] = json.dumps([mutate_order(order) for order in json.loads(row["orders"])])
    rewrite_ledger(fixture, mutate_row)


def simulation_payload(store, run, session_date: str) -> dict:
    row = next(item for item in query_history(store, WORKSPACE, channel="simulation")
               if item["sessionDate"] == session_date)
    return store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]


def statuses(report: dict) -> dict:
    return {entry["check"]: entry for entry in report["checks"]}


# ── P0-1: the native order quantity must survive, and illegal ones must refuse ───────────────────────────────────────


def test_native_order_qty_survives_into_history(store, binding, run):
    """The native contract carries ``qty`` (the ordered quantity) on every ledger order: the history payloads
    must preserve it — in the simulation order facts and in every order event — not silently drop it."""
    result = record(store, run, binding=binding)
    assert result["verdict"] == "passed"
    payload = simulation_payload(store, run, "2019-01-11")
    assert len(payload["events"]) == 2
    for event in payload["events"]:
        assert event["payload"]["qty"] == 100.0
        assert event["payload"]["side"] == "Buy"
        assert event["payload"]["price"] == 10.0
        assert event["payload"]["status"] == "Filled"
    assert payload["simulation"]["orders"][0]["qty"] == 100.0


@pytest.fixture(params=["oops", None, -1.0, float("nan")])
def bad(request):
    return request.param


def test_an_illegal_native_qty_is_rejected(store, binding, run, bad):
    """A quantity that is not a finite non-negative number — a string, a null, a negative, a NaN, or a missing
    key — is illegal evidence: the verification refuses and nothing is recorded."""
    def poison(order):
        if bad is None:
            return {key: value for key, value in order.items() if key != "qty"}
        return {**order, "qty": bad}
    edit_orders(run, poison, at_ms=EXAMPLE_SECTION_MS)
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_order_quantity_invalid" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_filled_exceeding_the_ordered_qty_is_rejected(store, binding, run):
    """A fill larger than the order itself is inconsistent evidence: refused, never recorded."""
    def overfill(order):
        return {**order, "qty": 1.0, "filled": 100.0}
    edit_orders(run, overfill, at_ms=EXAMPLE_SECTION_MS)
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_order_overfill" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_a_missing_price_is_legal_but_an_illegal_price_is_not(store, binding, run):
    """The producer writes ``price`` as ``None`` when an order never traded — that is a legal unknown. A
    non-numeric price is not."""
    assert any(order["price"] is None for order in
               json.loads(parquet.read_table(run.root / LEDGER).to_pylist()[1]["orders"]))
    edit_orders(run, lambda order: {**order, "price": "ten"}, at_ms=EXAMPLE_SECTION_MS)
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_order_quantity_invalid" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


# ── P0-2: the golden rejected-order sample verifies the post-order position is zero ──────────────────────────────────


def test_the_golden_example_refuses_a_nonzero_post_order_position(store, binding, run):
    """G02's fourth fact: the rejected example symbol must hold no post-order position. A residual 1% actual
    weight for the halted stock refuses the golden sample — target kept, rejection and zero fill alone are not
    enough. (A golden-sample constraint, not a general rule about rejected orders.)"""
    def residual_position(row):
        if int(row["at"]) != EXAMPLE_SECTION_MS:
            return
        actual = json.loads(row["actual"])
        actual[HALTED_CODE] = 0.01
        row["actual"] = json.dumps(actual)
    rewrite_ledger(run, residual_position)
    with pytest.raises(DomainError) as refused:
        record(store, run, binding=binding)
    assert refused.value.code == "evidence_not_verified"
    assert "example_post_order_position_nonzero" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_the_golden_example_still_passes_with_the_native_zero_position(store, binding, run):
    """The corrected fixture's own ledger — the rejected symbol explicitly at weight 0.0, the two filled slots
    at their real post-order weights — is the positive shape of the same golden sample."""
    result = record(store, run, binding=binding)
    assert result["verdict"] == "passed"
    payload = simulation_payload(store, run, "2019-05-06")
    actual = payload["simulation"]["actualWeights"]
    assert actual[HALTED_CODE] == 0.0                      # the rejected stock explicitly holds nothing
    assert actual["600220.SH"] == pytest.approx(100.0 * 10.0 / 1_000_000, abs=1e-9)   # a weight, not a share count
    assert actual["600219.SH"] == pytest.approx(100.0 * 10.0 / 1_000_000, abs=1e-9)


# ── finding 3: the producer contract binds consumer and fixture ───────────────────────────────────────────────────────


def test_the_consumer_fact_keys_follow_the_native_producer():
    """The consumer's preserved order facts are exactly the native producer's order keys — no invented
    ``quantity`` alias, nothing dropped."""
    assert ORDER_FACT_KEYS == producer_order_keys()


def test_the_fixture_ledger_follows_the_native_producer_contract(run):
    """The synthetic ledger's order rows carry exactly the producer's field set with the native units: ``qty``
    the ordered quantity, ``actual`` the post-order position weights (≤ 1) with unheld targets at explicit 0.0,
    and ``skipped`` ``None`` outside a skipped section."""
    rows = parquet.read_table(run.root / LEDGER).to_pylist()
    for row in rows:
        orders = json.loads(row["orders"])
        assert orders and all(set(order.keys()) == set(producer_order_keys()) for order in orders)
        actual = json.loads(row["actual"])
        assert actual and all(isinstance(weight, (int, float)) and 0.0 <= weight <= 1.0
                              for weight in actual.values())
        target_codes = {code for code in json.loads(row["targets"]) if code != "CASH"}
        assert set(actual.keys()) >= target_codes
        assert all(actual.get(code) == 0.0 for code, weight in json.loads(row["targets"]).items()
                   if code != "CASH" and weight == 0.0)
        assert row["skipped"] is None
        for order in orders:
            assert 0.0 <= order["filled"] <= order["qty"]
            assert order["price"] is None or order["price"] >= 0.0


def test_the_consumer_evidence_report_reports_the_contract_checks(store, binding, run):
    """A clean native-shaped ledger answers ``execution_evidence`` passed with every section checked — the
    strictness never penalizes the faithful shape."""
    report = consume_materials(materials_response(run), GoldenExpectations.from_dict(run.expectations),
                               ownership={"verified": True})
    assert statuses(report)["execution_evidence"]["status"] == "passed"
    assert statuses(report)["example_decision"]["status"] == "passed"
    assert report["verdict"] == "passed"


def test_the_adapter_mapping_keeps_the_native_facts_generic():
    """The adapter maps whatever verified facts exist — the native key set rides the generic mapping without
    any strategy-specific constant."""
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
        "simulation": {"ordersCount": 1, "orderStatusCounts": {"Rejected": 1},
                       "orders": [{"name": "S1", "side": "Buy", "qty": 10.0, "filled": 0.0, "price": None,
                                   "status": "Rejected", "reason": "halted"}],
                       "unfilled": [{"name": "S1", "reason": "halted"}],
                       "actualWeights": {"S1": 0.0, "S2": 0.12},
                       "executionTimes": {"orderAt": "unknown", "fillAt": "unknown",
                                          "evidence": "ledger_row_instant_only"}},
    }
    adapter = RankedHistoryAdapter()
    identity = {"bindingId": "b", "bindingRevision": 2, "market": "CN", "sourceRunId": "run-x",
                "adapterVersion": 1, "timezone": "Asia/Shanghai", "observedAt": "2026-12-13T00:00:00Z"}
    simulation = adapter.payload(section, Channel.SIMULATION, identity=identity)
    assert simulation["simulation"]["orders"][0]["qty"] == 10.0
    assert simulation["simulation"]["orders"][0]["price"] is None
    event = simulation["events"][0]["payload"]
    assert event["qty"] == 10.0 and event["price"] is None and event["reason"] == "halted"
    assert event["orderAt"] is None and event["orderAtKnown"] is False
    assert simulation["simulation"]["actualWeights"] == {"S1": 0.0, "S2": 0.12}
