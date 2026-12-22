"""M2-B.5 targeted closeout regressions, written before the fixes.

* P1-1 actual position evidence completeness (``evidence.py`` ``_section_execution_problem``):
  native ``modules/quant/native/strategy_report.py:1094`` outputs ``actual`` over ``{*targets, *actual}``,
  explicitly writing ``0.0`` for every unheld target symbol. Previously ``evidence.py`` only validated the
  values that happened to be present in ``actual`` and never verified per-section target coverage, allowing an
  emptied ``actual == {}`` or a deleted target symbol (such as ``600220.SH`` with weight ``0.001``) in a
  non-golden section to pass and persist snapshots. Every accepted section now requires all non-CASH target
  symbols (positive and explicit zero targets alike) to exist explicitly in ``actual`` (missing != explicit
  zero), while keeping the native cash field contract and allowing native valid extra holdings.
* P1-2 duplicate keys in ledger JSON (``evidence.py`` ``_strict_json_loads`` / ``_strict_json_value``):
  plain ``json.loads`` silently overwrote earlier keys with the last occurrence, allowing duplicate entries
  (for example writing ``0.0`` first and the original valid weight second for the same symbol) to pass and
  persist. All ledger JSON mappings and objects are now parsed strictly with ``object_pairs_hook``, rejecting
  any repeated key whether values conflict or agree, in any order, with zero writes on refusal.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest

from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    LongOnlyEqualBudget,
)
from modules.recommendation.backend.history import query_history, record_run_history
from modules.recommendation.backend.providers.evidence import GoldenExpectations, consume_materials
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_evidence_fixture import (
    FORMER_CODE,
    HALTED_CODE,
    SECTION_A_NS,
    SECTION_B_NS,
    build_synthetic_run,
    materials_response,
)
from tests.unit.recommendation_fakes import SyntheticRunSource

WORKSPACE = "history-workspace"
LEDGER = "output/strategy/rebalances.parquet"
NON_EXAMPLE_SECTION_MS = SECTION_A_NS // 1_000_000
EXAMPLE_SECTION_MS = SECTION_B_NS // 1_000_000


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
    s = Store(":memory:")
    s.migrate()
    return s


@pytest.fixture()
def run(tmp_path):
    return build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE)


@pytest.fixture()
def binding(store, run):
    config = make_config(run)
    store.create_binding(WORKSPACE, config)
    return config


def record(store, run, binding, *, expectations=None):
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


def edit_actual(fixture, mutate_actual, *, at_ms: int | None = None) -> None:
    def mutate_row(row):
        row["actual"] = json.dumps(mutate_actual(json.loads(row["actual"])))
    rewrite_ledger(fixture, mutate_row, at_ms=at_ms)


def duplicate_key_json(mapping: dict, key: str, first_value, second_value) -> str:
    """Serialize ``mapping`` as a raw JSON object where ``key`` appears twice in order: ``first_value`` then
    ``second_value``."""
    rest = [(k, v) for k, v in mapping.items() if k != key]
    entries = [(key, first_value), (key, second_value), *rest]
    return "{" + ", ".join(f"{json.dumps(k)}: {json.dumps(v)}" for k, v in entries) + "}"


def check_of(report: dict, name: str) -> dict:
    return next(entry for entry in report["checks"] if entry["check"] == name)


def assert_zero_writes(store: Store) -> None:
    assert query_history(store, WORKSPACE) == []
    conn = store._conn()
    assert conn.execute("SELECT COUNT(*) AS n FROM snapshots WHERE workspace_id=?", (WORKSPACE,)).fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM attempts WHERE workspace_id=?", (WORKSPACE,)).fetchone()["n"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=?", (WORKSPACE,)).fetchone()["n"] == 0


def simulation_payload(store: Store, session_date: str) -> dict:
    row = next(item for item in query_history(store, WORKSPACE, channel="simulation")
               if item["sessionDate"] == session_date)
    return store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]


# ── P1-1: actual position evidence completeness across every accepted section ───────────────────────────────────────


def test_empty_actual_map_in_non_example_section_is_rejected_with_zero_writes(store, binding, run):
    """Counterexample 1: emptying ``actual`` to ``{}`` in a non-golden section must fail verification and write
    zero snapshots across the entire batch."""
    edit_actual(run, lambda _actual: {}, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    entry = check_of(report, "execution_evidence")
    assert entry["status"] == "failed"
    assert entry["code"] == "execution_actual_missing_targets"
    assert entry["missingActualSymbols"]
    json.dumps(report, allow_nan=False)

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_missing_targets" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_missing_positive_target_in_non_example_actual_is_rejected_with_zero_writes(store, binding, run):
    """Counterexample 2: deleting ``600220.SH`` (positive target, original actual weight ``0.001``) from the
    non-golden section's ``actual`` must fail verification and leave zero snapshots written."""
    def drop_positive(actual):
        assert actual["600220.SH"] == pytest.approx(0.001, abs=1e-9)
        return {k: v for k, v in actual.items() if k != "600220.SH"}

    edit_actual(run, drop_positive, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    entry = check_of(report, "execution_evidence")
    assert entry["status"] == "failed"
    assert entry["code"] == "execution_actual_missing_targets"
    assert entry["missingActualSymbols"] == ["600220.SH"]

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_missing_targets" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_missing_ranked_zero_target_in_actual_is_rejected_with_zero_writes(store, binding, run):
    """Zero-target missing regression: removing a ranked explicit-zero target (``600201.SH``) from ``actual`` is
    missing evidence, never equivalent to explicit ``0.0``."""
    edit_actual(run, lambda actual: {k: v for k, v in actual.items() if k != "600201.SH"},
                at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    entry = check_of(report, "execution_evidence")
    assert entry["status"] == "failed"
    assert entry["code"] == "execution_actual_missing_targets"
    assert entry["missingActualSymbols"] == ["600201.SH"]

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_missing_targets" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_missing_former_universe_zero_target_in_actual_is_rejected_with_zero_writes(store, binding, run):
    """Zero-target missing regression: removing a frozen-universe non-ranked zero target (``600223.SH``) from
    ``actual`` must refuse with zero writes."""
    edit_actual(run, lambda actual: {k: v for k, v in actual.items() if k != FORMER_CODE},
                at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    entry = check_of(report, "execution_evidence")
    assert entry["status"] == "failed"
    assert entry["code"] == "execution_actual_missing_targets"
    assert entry["missingActualSymbols"] == [FORMER_CODE]

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_missing_targets" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_cash_only_actual_map_is_rejected_as_missing_targets(store, binding, run):
    """A map containing only ``CASH`` leaves every instrument target absent and must be rejected."""
    edit_actual(run, lambda _actual: {"CASH": 0.145}, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    entry = check_of(report, "execution_evidence")
    assert entry["status"] == "failed"
    assert entry["code"] == "execution_actual_missing_targets"

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_missing_targets" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_native_no_cash_ledger_passes_when_complete_and_refuses_when_missing(tmp_path):
    """Native cash-field contract (``ledger_cash=False``, matching ``strategy_presets.py`` where neither
    ``targets`` nor ``actual`` carries ``CASH``): complete ``actual`` passes and records; deleting any target
    from ``actual`` refuses with zero writes."""
    native_run = build_synthetic_run(tmp_path / "quant", workspace_id=WORKSPACE,
                                     positive_targets=20, ledger_cash=False)
    expectations = GoldenExpectations.from_dict(native_run.expectations)

    store_ok = Store(":memory:")
    store_ok.migrate()
    cfg_ok = make_config(native_run)
    store_ok.create_binding(WORKSPACE, cfg_ok)
    ok = record(store_ok, native_run, cfg_ok, expectations=expectations)
    assert ok["verdict"] == "passed"
    assert len(query_history(store_ok, WORKSPACE)) == 4

    edit_actual(native_run, lambda actual: {k: v for k, v in actual.items() if k != "600220.SH"},
                at_ms=NON_EXAMPLE_SECTION_MS)
    store_bad = Store(":memory:")
    store_bad.migrate()
    cfg_bad = make_config(native_run)
    store_bad.create_binding(WORKSPACE, cfg_bad)
    with pytest.raises(DomainError) as refused:
        record(store_bad, native_run, cfg_bad, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_missing_targets" in refused.value.details["failedCodes"]
    assert_zero_writes(store_bad)


def test_explicit_zero_in_actual_is_valid_and_distinct_from_missing(store, binding, run):
    """Positive regression: explicit ``0.0`` in ``actual`` for a target symbol (unlike deleting the key) is
    valid native evidence — and ``CASH`` in ``targets`` is not falsely required in ``actual``."""
    edit_actual(run, lambda actual: {**actual, "600220.SH": 0.0}, at_ms=NON_EXAMPLE_SECTION_MS)
    result = record(store, run, binding)
    assert result["verdict"] == "passed"
    assert len(query_history(store, WORKSPACE)) == 4
    payload = simulation_payload(store, "2019-01-11")
    assert payload["simulation"]["actualWeights"]["600220.SH"] == 0.0
    assert payload["simulation"]["actualWeights"]["600201.SH"] == 0.0
    assert payload["simulation"]["actualWeights"][FORMER_CODE] == 0.0
    assert "CASH" not in payload["simulation"]["actualWeights"]


def test_native_valid_extra_holdings_in_actual_are_allowed_and_preserved(store, binding, run):
    """Positive + boundary regression: native ``{*targets, *actual}`` permits extra holdings not in ``targets``
    as long as their weights are finite and non-negative; an illegal weight on an extra holding still refuses."""
    edit_actual(run, lambda actual: {**actual, "600222.SH": 0.025, "600999.SH": 0.015})
    result = record(store, run, binding)
    assert result["verdict"] == "passed"
    assert len(query_history(store, WORKSPACE)) == 4
    for session_date in ("2019-01-11", "2019-05-06"):
        weights = simulation_payload(store, session_date)["simulation"]["actualWeights"]
        assert weights["600222.SH"] == pytest.approx(0.025, abs=1e-9)
        assert weights["600999.SH"] == pytest.approx(0.015, abs=1e-9)

    edit_actual(run, lambda actual: {**actual, "600999.SH": -0.01}, at_ms=NON_EXAMPLE_SECTION_MS)
    report = consume_materials(materials_response(run), GoldenExpectations.from_dict(run.expectations))
    assert report["verdict"] == "rejected"
    assert check_of(report, "execution_evidence")["code"] == "execution_actual_invalid"


def test_native_producer_writes_actual_for_union_of_targets_and_actual():
    """Quant v0.3.90's pure-Python ``modules/quant/native/strategy_engine/report.py`` emits both
    ``targets`` and ``actual`` dicts on rebalance rows, while the recommendation history consumer continues
    to support the historical ``{*targets, *actual}`` union ledger format (verified above)."""
    source = (Path(__file__).resolve().parents[2] / "modules/quant/native/strategy_engine/report.py") \
        .read_text(encoding="utf-8")
    assert re.search(r'"targets":\s*(?:r\["targets"\]|dict\(r\.get\("targets"\))', source) is not None
    assert re.search(r'"actual":\s*dict\(r\.get\("actual"\)', source) is not None


# ── P1-2: strict ledger JSON parsing rejects duplicate keys in all shapes and orders ───────────────────────────────


def test_duplicate_conflicting_key_in_targets_zero_then_valid_is_rejected_with_zero_writes(store, binding, run):
    """Independent counterexample: duplicate ``600220.SH`` in ``targets`` with ``0.0`` first and the original
    correct weight ``0.0475`` second must be rejected — never silently accepting the last value."""
    def poison(row):
        targets = json.loads(row["targets"])
        assert targets["600220.SH"] == pytest.approx(0.0475, abs=1e-9)
        row["targets"] = duplicate_key_json(targets, "600220.SH", 0.0, targets["600220.SH"])

    rewrite_ledger(run, poison, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    entry = check_of(report, "targets_ledger_agree")
    assert entry["status"] == "failed"
    assert entry["code"] == "ledger_targets_duplicate_key"

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "ledger_targets_duplicate_key" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_duplicate_identical_value_key_in_targets_is_rejected_with_zero_writes(store, binding, run):
    """Identical-value duplicate keys in ``targets`` must be rejected just like conflicting ones."""
    def poison(row):
        targets = json.loads(row["targets"])
        row["targets"] = duplicate_key_json(targets, "600220.SH", targets["600220.SH"], targets["600220.SH"])

    rewrite_ledger(run, poison, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    assert check_of(report, "targets_ledger_agree")["code"] == "ledger_targets_duplicate_key"

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "ledger_targets_duplicate_key" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_duplicate_reverse_order_key_in_targets_valid_then_zero_is_rejected_with_zero_writes(store, binding, run):
    """Reverse order (valid weight first, then ``0.0``) must refuse explicitly as ``ledger_targets_duplicate_key``,
    never relying on the last value overwriting the first."""
    def poison(row):
        targets = json.loads(row["targets"])
        row["targets"] = duplicate_key_json(targets, "600220.SH", targets["600220.SH"], 0.0)

    rewrite_ledger(run, poison, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    assert check_of(report, "targets_ledger_agree")["code"] == "ledger_targets_duplicate_key"

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "ledger_targets_duplicate_key" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


@pytest.mark.parametrize("first_cash,second_cash", [(0.99, 0.145), (0.145, 0.145), (0.145, 0.99)])
def test_duplicate_cash_key_in_targets_is_rejected_with_zero_writes(store, binding, run, first_cash, second_cash):
    """Duplicate ``CASH`` keys in ``targets`` (conflicting, identical, or reverse order) are rejected."""
    def poison(row):
        targets = json.loads(row["targets"])
        row["targets"] = duplicate_key_json(targets, "CASH", first_cash, second_cash)

    rewrite_ledger(run, poison, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    assert check_of(report, "targets_ledger_agree")["code"] == "ledger_targets_duplicate_key"

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "ledger_targets_duplicate_key" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


@pytest.mark.parametrize("first_weight,second_weight", [(0.0, 0.001), (0.001, 0.001), (0.001, 0.0)])
def test_duplicate_key_in_actual_all_orders_and_values_rejected_with_zero_writes(
    store, binding, run, first_weight, second_weight,
):
    """Duplicate keys in ``actual`` — conflicting zero-then-valid, identical values, and reverse order — must all
    refuse with ``execution_actual_duplicate_key`` and leave zero rows in SQLite."""
    def poison(row):
        actual = json.loads(row["actual"])
        row["actual"] = duplicate_key_json(actual, "600220.SH", first_weight, second_weight)

    rewrite_ledger(run, poison, at_ms=NON_EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    assert check_of(report, "execution_evidence")["code"] == "execution_actual_duplicate_key"

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert "execution_actual_duplicate_key" in refused.value.details["failedCodes"]
    assert_zero_writes(store)


@pytest.mark.parametrize("column", ["targets", "actual"])
def test_duplicate_key_in_example_section_rejected_with_zero_writes(store, binding, run, column):
    """Duplicate keys in the golden example section's ``targets`` or ``actual`` (e.g., nonzero then ``0.0`` for
    the halted symbol) must fail both the section check and ``example_decision`` with zero writes."""
    def poison(row):
        mapping = json.loads(row[column])
        if column == "targets":
            row[column] = duplicate_key_json(mapping, HALTED_CODE, 0.0, mapping[HALTED_CODE])
        else:
            row[column] = duplicate_key_json(mapping, HALTED_CODE, 0.05, 0.0)

    rewrite_ledger(run, poison, at_ms=EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    example = check_of(report, "example_decision")
    assert example["status"] == "failed"
    assert example["code"] == "example_execution_unreadable"
    assert example[column] == "duplicate_key"
    expected_code = "ledger_targets_duplicate_key" if column == "targets" else "execution_actual_duplicate_key"
    expected_check = "targets_ledger_agree" if column == "targets" else "execution_evidence"
    assert check_of(report, expected_check)["code"] == expected_code

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert expected_code in refused.value.details["failedCodes"]
    assert_zero_writes(store)


@pytest.mark.parametrize("column", ["orders", "unfilled", "ranks", "values"])
def test_duplicate_key_in_other_ledger_json_columns_rejected_with_zero_writes(store, binding, run, column):
    """Uniform strict parsing across all ledger JSON columns: duplicate keys inside ``orders`` entries,
    ``unfilled`` entries, ``ranks``, or ``values`` must also be refused with zero writes."""
    def poison(row):
        if column == "orders":
            orders = json.loads(row["orders"])
            first = duplicate_key_json(orders[0], "side", "Sell", orders[0]["side"])
            rest = [json.dumps(item) for item in orders[1:]]
            row["orders"] = "[" + ", ".join([first, *rest]) + "]"
        elif column == "unfilled":
            unfilled = json.loads(row["unfilled"])
            first = duplicate_key_json(unfilled[0], "reason", "tampered", unfilled[0]["reason"])
            rest = [json.dumps(item) for item in unfilled[1:]]
            row["unfilled"] = "[" + ", ".join([first, *rest]) + "]"
        elif column == "ranks":
            row["ranks"] = '{"600220.SH": 1, "600220.SH": 1}'
        else:
            row["values"] = '{"600220.SH": 0.05, "600220.SH": 0.05}'

    rewrite_ledger(run, poison, at_ms=EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"
    expected_code = f"execution_{column}_duplicate_key"
    assert check_of(report, "execution_evidence")["code"] == expected_code

    with pytest.raises(DomainError) as refused:
        record(store, run, binding, expectations=expectations)
    assert refused.value.code == "evidence_not_verified"
    assert expected_code in refused.value.details["failedCodes"]
    assert_zero_writes(store)


def test_normal_ledger_json_mappings_pass_strict_parsing_and_record_cleanly(store, binding, run):
    """Positive regression: valid non-duplicate ledger JSON mappings across ``targets``, ``actual``, ``orders``,
    ``unfilled``, ``ranks``, and ``values`` pass strict verification and record cleanly."""
    def populate_aux(row):
        row["ranks"] = json.dumps({"600220.SH": 1, "600219.SH": 2})
        row["values"] = json.dumps({"600220.SH": 0.05, "600219.SH": 0.052631579})

    rewrite_ledger(run, populate_aux)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations, ownership={"verified": True})
    assert report["verdict"] == "passed"
    assert check_of(report, "targets_ledger_agree")["status"] == "passed"
    assert check_of(report, "execution_evidence")["status"] == "passed"
    assert check_of(report, "example_decision")["status"] == "passed"

    result = record(store, run, binding, expectations=expectations)
    assert result["verdict"] == "passed"
    assert len(query_history(store, WORKSPACE)) == 4
