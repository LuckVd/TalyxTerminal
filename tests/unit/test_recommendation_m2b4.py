"""M2-B.4 targeted closeout regressions, written before the fixes.

* P0-1 explicit-zero contract (``evidence.py`` ``_ledger_target_checks``): the native SignalRanking producer
  (``modules/quant/native/strategy_presets.py:158``) initializes ``weight = 0.0`` for every tradable instrument
  in the frozen universe ``self.instrument_ids`` before applying the chosen weights, whereas ``Signal ranking``
  only lists instruments ranked in that section. Requiring ``ledger_zeros <= ranked_zeros`` falsely rejected
  every frozen-universe non-ranked instrument (such as former constituent ``600223.SH``, slot 23). The legal
  zero set is the frozen universe's display symbols (``display_map.values()`` without ``None``) disjoint from
  the positive targets, while an unknown symbol outside the frozen universe (``999999.SH``) is still refused
  with ``ledger_zero_target_unknown``.
* P0-2 formal ``QuantEvidenceSource`` event-loop safety (``run_source.py`` + ``history.py``): ``ModuleProcess``
  binds its pipes and ``serve()`` to the main event loop and resolves futures directly via ``future.set_result``
  on that loop thread. Calling ``asyncio.run()`` inside ``QuantEvidenceSource.collect`` crashed with
  ``RuntimeError`` on the main loop and deadlocked (``TimeoutError``) inside ``asyncio.to_thread``. The formal
  source is now async (awaiting ``prove_ownership`` and ``read_run_materials`` on the owning loop), paired with
  ``record_run_history_async`` which moves Parquet consumption and the atomic SQLite batch write onto worker
  threads via ``asyncio.to_thread`` while keeping synchronous ``record_run_history`` for synchronous sources.
* P1 non-finite float leak in ``example_decision`` (``evidence.py``): when ``actual[symbol]`` is ``NaN`` or
  ``±Inf``, recording the raw float into ``report["checks"]`` broke ``json.dumps(report, allow_nan=False)``
  and let ``orjson.dumps`` silently turn it into ``null``. Missing and invalid weight forms are now recorded as
  controlled JSON-safe fields that serialize strictly and remain distinguishable from ``null``.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import threading
import uuid
from pathlib import Path

import orjson
import pyarrow as pa
import pyarrow.parquet as parquet
import pytest
from talyx_sdk import wire
from talyx_sdk.declare import Module
from talyx_sdk.process import ModuleProcess

from modules.recommendation.backend import history as history_module
from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    LongOnlyEqualBudget,
)
from modules.recommendation.backend.history import query_history, record_run_history
from modules.recommendation.backend.providers.evidence import GoldenExpectations, consume_materials
from modules.recommendation.backend.providers.run_source import QuantEvidenceSource
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_evidence_fixture import (
    FORMER_CODE,
    HALTED_CODE,
    REPORT_DIR,
    RUN_ID,
    SECTION_B_NS,
    build_synthetic_run,
    materials_manifest_v035,
    materials_response,
)
from tests.unit.recommendation_fakes import SyntheticRunSource

WORKSPACE = "history-workspace"
OTHER_WORKSPACE = "foreign-workspace"
LEDGER = "output/strategy/rebalances.parquet"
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


def rewrite_ledger(fixture, mutate_row, *, at_ms: int | None = None) -> None:
    path = fixture.root / LEDGER
    table = parquet.read_table(path)
    rows = table.to_pylist()
    for row in rows:
        if at_ms is not None and int(row["at"]) != at_ms:
            continue
        mutate_row(row)
    parquet.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)


def edit_targets(fixture, mutate_targets, *, at_ms: int | None = None) -> None:
    def mutate_row(row):
        row["targets"] = json.dumps(mutate_targets(json.loads(row["targets"])))
    rewrite_ledger(fixture, mutate_row, at_ms=at_ms)


def edit_actual(fixture, mutate_actual, *, at_ms: int | None = None) -> None:
    def mutate_row(row):
        row["actual"] = json.dumps(mutate_actual(json.loads(row["actual"])))
    rewrite_ledger(fixture, mutate_row, at_ms=at_ms)


def check_of(report: dict, name: str) -> dict:
    return next(entry for entry in report["checks"] if entry["check"] == name)


# ── P0-1: targets_ledger_agree explicit zero targets match the native frozen universe ───────────────────────────────


def test_ledger_explicit_zero_for_frozen_universe_non_ranked_symbol_passes(store, binding, run):
    """Positive regression: former constituent ``600223.SH`` (slot 23) lives in ``invocation.display`` (the run's
    frozen universe) but is absent from ``Signal ranking`` in every section. Its explicit ``0.0`` in ledger
    ``targets`` and ``actual`` mirrors ``strategy_presets.py:158`` and must pass verification and record cleanly."""
    invocation = json.loads((run.root / "invocation.json").read_text(encoding="utf-8"))
    display_symbols = {entry["symbol"] for entry in invocation["display"]}
    assert FORMER_CODE in display_symbols
    ranking_instruments = {row["instrument"] for row in parquet.read_table(
        run.root / REPORT_DIR / "report-ranking.parquet").to_pylist()}
    former_native = next(entry["nativeInstrument"] for entry in invocation["display"]
                         if entry["symbol"] == FORMER_CODE)
    assert former_native not in ranking_instruments

    ledger_rows = parquet.read_table(run.root / LEDGER).to_pylist()
    assert all(json.loads(row["targets"]).get(FORMER_CODE) == 0.0 for row in ledger_rows)
    assert all(json.loads(row["actual"]).get(FORMER_CODE) == 0.0 for row in ledger_rows)

    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert check_of(report, "targets_ledger_agree")["status"] == "passed"
    assert [entry for entry in report["checks"] if entry["status"] == "failed"] == []

    result = record_run_history(store, workspace_id=WORKSPACE, binding_id=binding.binding_id, revision=1,
                                source=SyntheticRunSource(run, workspace=WORKSPACE),
                                expectations=expectations, request_run_id=run.run_id)
    assert result["verdict"] == "passed"
    decisions = query_history(store, WORKSPACE, channel="decision")
    assert len(decisions) == 2
    for row in decisions:
        payload = store.get_snapshot(WORKSPACE, row["snapshotId"])["payload"]
        assert len(payload["targets"]) == 18
        assert FORMER_CODE in payload["explicitZeroTargetSymbols"]
        assert payload["explicitZeroTargetSymbols"] == ["600201.SH", "600202.SH", FORMER_CODE]


def test_ledger_explicit_zero_outside_frozen_universe_is_rejected(store, binding, run):
    """Negative regression: a zero target for a symbol outside ``invocation.display`` (``999999.SH``) must still
    refuse with ``ledger_zero_target_unknown`` and write nothing, whereas the untouched run with ``600223.SH``
    passes."""
    expectations = GoldenExpectations.from_dict(run.expectations)
    baseline = consume_materials(materials_response(run), expectations)
    assert check_of(baseline, "targets_ledger_agree")["status"] == "passed"

    edit_targets(run, lambda targets: {**targets, "999999.SH": 0.0})
    edit_actual(run, lambda actual: {**actual, "999999.SH": 0.0})
    report = consume_materials(materials_response(run), expectations)
    entry = check_of(report, "targets_ledger_agree")
    assert entry["status"] == "failed" and entry["code"] == "ledger_zero_target_unknown"
    assert report["verdict"] == "rejected"

    with pytest.raises(DomainError) as refused:
        record_run_history(store, workspace_id=WORKSPACE, binding_id=binding.binding_id, revision=1,
                           source=SyntheticRunSource(run, workspace=WORKSPACE),
                           expectations=expectations, request_run_id=run.run_id)
    assert refused.value.code == "evidence_not_verified"
    assert "ledger_zero_target_unknown" in refused.value.details["failedCodes"]
    assert query_history(store, WORKSPACE) == []


def test_ledger_positive_weight_on_frozen_universe_non_ranked_symbol_is_rejected(run):
    """Mutual exclusivity: a frozen-universe non-ranked symbol may carry ``0.0``, never a positive weight —
    positive targets must still strictly match ``Signal ranking`` positive rows."""
    expectations = GoldenExpectations.from_dict(run.expectations)
    edit_targets(run, lambda targets: {**targets, FORMER_CODE: 0.01})
    report = consume_materials(materials_response(run), expectations)
    entry = check_of(report, "targets_ledger_agree")
    assert entry["status"] == "failed" and entry["code"] == "ledger_targets_mismatch"
    assert report["verdict"] == "rejected"


def test_native_producer_seeds_zero_weights_across_frozen_universe():
    """Producer contract pin: ``modules/quant/native/strategy_presets.py`` (Quant v0.3.5 E4 signal preset)
    explicitly assigns ``0.0`` weights to non-selected instruments in the present cross-section."""
    source = (Path(__file__).resolve().parents[2] / "modules/quant/native/strategy_presets.py") \
        .read_text(encoding="utf-8")
    assert re.search(
        r"targets\s*=\s*\{sym:\s*\(weight\s+if\s+sym\s+in\s+chosen_set\s+else\s+0\.0\)\s+for\s+sym\s+in\s+present\}",
        source,
    ) is not None


# ── P0-2: formal QuantEvidenceSource over a real ModuleProcess event loop ─────────────────────────────────────────


async def _run_with_real_module_process(run_fixture, callback):
    """Spin up a real ``talyx_sdk.process.ModuleProcess`` bound to a real loopback stream pair on the active
    event loop, with a wire-speaking Host peer handling Quant v0.3.5 ``quant.list_runs`` and
    ``quant.read_run(part='materials')``."""
    wire_calls: list[dict] = []
    rpc_threads: list[int] = []

    async def host_peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                envelope, body = await wire.read_frame(reader)
                if envelope.get("t") != "call":
                    continue
                rpc_threads.append(threading.get_ident())
                cap = envelope["cap"]
                ws = envelope.get("ws")
                payload = wire.decode(body) if body else {}
                wire_calls.append({"cap": cap, "ws": ws, "payload": payload})
                if cap == "quant.list_runs":
                    owner = run_fixture.run_record["workspaceId"]
                    items = []
                    if (payload.get("scope") == "workspace"
                            and ws == owner
                            and payload.get("objectId") == run_fixture.object_id
                            and payload.get("state") in (None, run_fixture.run_record["state"])):
                        items.append({
                            "runId": run_fixture.run_id,
                            "number": run_fixture.run_record["number"],
                            "state": run_fixture.run_record["state"],
                            "runKind": run_fixture.run_record["runKind"],
                        })
                    answer = {"items": items, "nextCursor": None, "total": len(items)}
                    writer.write(wire.frame({"t": "result", "id": envelope["id"]}, wire.encode(answer)))
                    await writer.drain()
                elif cap == "quant.read_run" and payload.get("part") == "materials":
                    answer = materials_manifest_v035(run_fixture)
                    writer.write(wire.frame({"t": "result", "id": envelope["id"]}, wire.encode(answer)))
                    await writer.drain()
                else:
                    writer.write(wire.frame({
                        "t": "error", "id": envelope["id"],
                        "err": {"code": "not_found", "message": f"unknown capability {cap}"},
                    }))
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(host_peer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    process = ModuleProcess(Module("recommendation"), reader, writer)
    serving = asyncio.create_task(process.serve())
    try:
        return await callback(process, wire_calls, rpc_threads)
    finally:
        serving.cancel()
        try:
            await serving
        except asyncio.CancelledError:
            pass
        server.close()
        await server.wait_closed()


def test_quant_evidence_source_is_async_and_contains_no_asyncio_run():
    """The formal source must expose an async ``collect`` and never hide ``asyncio.run()`` behind a sync facade."""
    assert inspect.iscoroutinefunction(QuantEvidenceSource.collect)
    source_text = (Path(__file__).resolve().parents[2]
                   / "modules/recommendation/backend/providers/run_source.py").read_text(encoding="utf-8")
    tree = ast.parse(source_text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name != "asyncio" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "asyncio"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert not (node.func.attr == "run" and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "asyncio")


def test_quant_evidence_source_records_history_on_real_module_process_loop(store, binding, run, monkeypatch):
    """Real ``ModuleProcess`` event-loop path: ``prove_ownership`` and ``read_run_materials`` await directly on
    the loop thread that owns the pipe, while Parquet consumption and atomic SQLite batch persistence execute off
    the event loop via ``asyncio.to_thread`` — no ``RuntimeError`` and no deadlock."""
    record_async = getattr(history_module, "record_run_history_async", None)
    assert inspect.iscoroutinefunction(record_async), "record_run_history_async must exist as an async entry"

    consume_threads: list[int] = []
    publish_threads: list[int] = []
    real_consume = history_module.consume_materials
    real_publish = store.publish_history_batch

    def traced_consume(*args, **kwargs):
        consume_threads.append(threading.get_ident())
        return real_consume(*args, **kwargs)

    def traced_publish(*args, **kwargs):
        publish_threads.append(threading.get_ident())
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(history_module, "consume_materials", traced_consume)
    monkeypatch.setattr(store, "publish_history_batch", traced_publish)

    async def scenario():
        loop_thread = threading.get_ident()

        async def drive(process, wire_calls, rpc_threads):
            source = QuantEvidenceSource(process.ctx, workspace=WORKSPACE)
            expectations = GoldenExpectations.from_dict(run.expectations)
            result = await asyncio.wait_for(
                record_async(store, workspace_id=WORKSPACE, binding_id=binding.binding_id, revision=1,
                             source=source, expectations=expectations, request_run_id=RUN_ID),
                timeout=10.0,
            )
            return result, wire_calls, rpc_threads, loop_thread

        return await _run_with_real_module_process(run, drive)

    result, wire_calls, rpc_threads, loop_thread = asyncio.run(scenario())
    assert result["verdict"] == "passed"
    assert [call["cap"] for call in wire_calls] == ["quant.list_runs", "quant.read_run"]
    assert wire_calls[1]["payload"] == {"runId": RUN_ID, "part": "materials"}
    assert all(call["ws"] == WORKSPACE for call in wire_calls)
    assert rpc_threads and all(tid == loop_thread for tid in rpc_threads)
    assert consume_threads and all(tid != loop_thread for tid in consume_threads)
    assert publish_threads and all(tid != loop_thread for tid in publish_threads)
    rows = query_history(store, WORKSPACE)
    assert len(rows) == 4


def test_quant_evidence_source_refuses_foreign_workspace_before_materials_on_real_module_process_loop(store, run):
    """Cross-workspace refusal on a real ``ModuleProcess`` loop: ``list_runs`` proves non-ownership and stops
    before any ``quant.read_run_materials`` wire frame is sent, with zero rows written to SQLite."""
    record_async = getattr(history_module, "record_run_history_async", None)
    assert inspect.iscoroutinefunction(record_async), "record_run_history_async must exist as an async entry"

    foreign_binding = make_config(run)
    store.create_binding(OTHER_WORKSPACE, foreign_binding)

    async def scenario():
        async def drive(process, wire_calls, _rpc_threads):
            source = QuantEvidenceSource(process.ctx, workspace=OTHER_WORKSPACE)
            expectations = GoldenExpectations.from_dict(run.expectations)
            with pytest.raises(DomainError) as refused:
                await asyncio.wait_for(
                    record_async(store, workspace_id=OTHER_WORKSPACE, binding_id=foreign_binding.binding_id,
                                 revision=1, source=source, expectations=expectations, request_run_id=RUN_ID),
                    timeout=10.0,
                )
            return refused.value, wire_calls

        return await _run_with_real_module_process(run, drive)

    error, wire_calls = asyncio.run(scenario())
    assert error.code == "evidence_not_verified"
    assert error.details["stage"] == "ownership"
    assert wire_calls and all(call["cap"] == "quant.list_runs" for call in wire_calls)
    assert all(call["ws"] == OTHER_WORKSPACE for call in wire_calls)
    assert "quant.read_run" not in [call["cap"] for call in wire_calls]
    assert query_history(store, OTHER_WORKSPACE) == []
    assert store._conn().execute(
        "SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=?", (OTHER_WORKSPACE,)
    ).fetchone()["n"] == 0


def test_sync_recorder_refuses_async_source_cleanly_while_sync_sources_keep_working(store, binding, run):
    """Passing an async source to synchronous ``record_run_history`` fails fast with a clear error (never a
    leaked coroutine or deadlock), while synchronous sources continue working unchanged."""
    expectations = GoldenExpectations.from_dict(run.expectations)
    with pytest.raises(DomainError) as refused:
        record_run_history(store, workspace_id=WORKSPACE, binding_id=binding.binding_id, revision=1,
                           source=QuantEvidenceSource(ctx=None, workspace=WORKSPACE),
                           expectations=expectations, request_run_id=RUN_ID)
    assert refused.value.code == "async_source_requires_async_recorder"
    assert query_history(store, WORKSPACE) == []

    ok = record_run_history(store, workspace_id=WORKSPACE, binding_id=binding.binding_id, revision=1,
                            source=SyntheticRunSource(run, workspace=WORKSPACE),
                            expectations=expectations, request_run_id=RUN_ID)
    assert ok["verdict"] == "passed"
    assert len(query_history(store, WORKSPACE)) == 4


# ── P1: example_decision never leaks non-finite floats into verification reports ──────────────────────────────────


@pytest.mark.parametrize("shape", ["missing key", "empty map", "null", "string", "bool", "NaN", "+Inf", "-Inf"])
def test_example_decision_report_serializes_strictly_without_non_finite_floats(run, shape):
    """Every missing/invalid ``actual[symbol]`` shape (including NaN and ±Inf) must produce a verification report
    that ``json.dumps(report, allow_nan=False)`` serializes cleanly and that stays distinguishable from normal
    ``null`` even after passing through ``orjson.dumps``."""
    def poison(actual):
        if shape == "missing key":
            return {key: value for key, value in actual.items() if key != HALTED_CODE}
        if shape == "empty map":
            return {}
        if shape == "null":
            return {**actual, HALTED_CODE: None}
        if shape == "string":
            return {**actual, HALTED_CODE: "oops"}
        if shape == "bool":
            return {**actual, HALTED_CODE: True}
        if shape == "NaN":
            return {**actual, HALTED_CODE: float("nan")}
        if shape == "+Inf":
            return {**actual, HALTED_CODE: float("inf")}
        return {**actual, HALTED_CODE: float("-inf")}

    edit_actual(run, poison, at_ms=EXAMPLE_SECTION_MS)
    expectations = GoldenExpectations.from_dict(run.expectations)
    report = consume_materials(materials_response(run), expectations)
    assert report["verdict"] == "rejected"

    # Must strictly serialize without ValueError on NaN/Inf, and round-trip identically via orjson.
    strict_json = json.dumps(report, allow_nan=False)
    via_orjson = orjson.loads(orjson.dumps(report))
    assert via_orjson == json.loads(strict_json)

    entry = check_of(via_orjson, "example_decision")
    assert entry["status"] == "failed"
    assert entry["code"] == "example_post_order_position_unknown"
    assert entry["symbol"] == HALTED_CODE
    if shape in ("missing key", "empty map"):
        assert entry["postOrderWeightStatus"] == "missing"
        assert "postOrderWeight" not in entry
    elif shape == "null":
        assert entry["postOrderWeightStatus"] == "null"
        assert "postOrderWeight" not in entry
    elif shape in ("string", "bool"):
        assert entry["postOrderWeightStatus"] == "invalid_type"
        assert entry["postOrderWeightType"] == ("str" if shape == "string" else "bool")
    else:
        expected_label = {"NaN": "NaN", "+Inf": "Infinity", "-Inf": "-Infinity"}[shape]
        assert entry["postOrderWeightStatus"] == "non_finite"
        assert entry["postOrderWeight"] == expected_label
        assert entry["postOrderWeight"] is not None
        assert entry["postOrderWeightStatus"] != "null"
