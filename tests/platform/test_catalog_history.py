"""Isolated 3-process platform tests + opt-in local compatibility test for history catalog/import.

Isolated tests run real Market + Quant + a ModuleProcess driver via ``tests/platform/harness.py``
against synthetic seeds under ``tmp_path`` (zero production reads or writes).

The opt-in local compatibility test (enabled only when ``TALYX_CATALOG_TEST_WORKSPACE`` is set)
sends strictly read-only Quant calls over the local Host window bridge and always writes into an
isolated SQLite store under pytest's ``tmp_path``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest
import websockets

from modules.recommendation.backend.catalog import (
    MAX_COMPLETED_RUNS,
    history_binding_id,
    import_history,
    list_completed_runs,
    preflight_history,
)
from modules.recommendation.backend.domain import DomainError
from modules.recommendation.backend.store import Store
from tests.platform.harness import run, running, write_contract
from tests.unit.recommendation_evidence_fixture import (
    MEMBER_INTERVALS,
    MEMBERS_AT_DECISION,
    SECTION_A_NS,
    SECTION_B_NS,
    WEIGHT_EACH,
    _code,
    _native,
    _stable,
    build_synthetic_run,
)
from tests.unit.recommendation_evidence_fixture import OBJECT_ID as RUN8_OBJECT_ID
from tests.unit.recommendation_evidence_fixture import RUN_ID as RUN8_ID

REPO = Path(__file__).resolve().parents[2]


class WindowReads:
    def __init__(self, socket, trusted):
        self.socket = socket
        self.trusted = trusted
        self.serial = 0

    async def call(self, action, payload, *, workspace):
        assert workspace == self.trusted
        assert action in {"quant.list_runs", "quant.list_objects", "quant.read_run_materials", "quant.read_run"}
        self.serial += 1
        frame = {"t": "call", "cap": action, "ws": workspace, "id": str(self.serial)}
        await self.socket.send(json.dumps(frame).encode() + b"\n" + json.dumps(payload).encode())
        raw = await asyncio.wait_for(self.socket.recv(), timeout=30)
        envelope, _, body = raw.partition(b"\n")
        reply = json.loads(envelope)
        assert reply["id"] == frame["id"] and reply["t"] == "result", reply.get("err", {}).get("code")
        return json.loads(body)


@asynccontextmanager
async def quant_reads(workspace):
    origin = os.environ.get("TALYX_CATALOG_TEST_ORIGIN", "http://127.0.0.1:8000")
    async with websockets.connect("ws://127.0.0.1:8000/ws/bridge", origin=origin,
                                  proxy=None, max_size=16 << 20) as socket:
        assert json.loads((await socket.recv()).partition(b"\n")[0])["t"] == "welcome"
        yield WindowReads(socket, workspace)


# ── Synthetic isolated seeds (#8 ranked, #4 descending+skipped, #1 execution_only, unsupported) ──────────────────

RUN4_OBJECT_ID = "4a4a0000-0000-4000-8000-000000000004"
RUN4_ID = "run-4a4synthetic00000000000000000004"
RUN1_OBJECT_ID = "1a1a0000-0000-4000-8000-000000000001"
RUN1_ID = "run-1a1synthetic00000000000000000001"
RUN1_SWEEP_ID = "run-1a1sweep0000000000000000000001"
RUN6_OBJECT_ID = "6a6a0000-0000-4000-8000-000000000006"
RUN6_ID = "run-6a6badledger000000000000000006"
RUN10_OBJECT_ID = "10100000-0000-4000-8000-000000000010"
RUN10_ID = "run-10zeroorders000000000000000010"

SECTION_SKIP_NS = 1_546_412_400_000_000_000  # 2019-01-02T07:00Z (skipped section for #4)


def _sanitize_proxy_env() -> dict[str, str | None]:
    saved = {name: os.environ.get(name) for name in ("no_proxy", "NO_PROXY")}
    for name, value in saved.items():
        if value and "[::1]" in value:
            os.environ[name] = ",".join(part for part in value.split(",") if part != "[::1]")
    return saved


def _restore_proxy_env(saved: dict[str, str | None]) -> None:
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def _build_ranked_descending_run(
    quant_dir: Path,
    *,
    workspace_id: str,
    object_id: str,
    run_id: str,
    object_name: str,
    created_ms: int,
    corrupt_ledger_weight: bool = False,
) -> tuple[dict, dict]:
    """Synthetic #4-shaped ranked run: descending score order, top_n=10, 0.095 each, plus 1 skipped event."""
    run_root = quant_dir / "qruns" / run_id
    unit = "001---rev---top10---"
    report_dir = run_root / "output" / "python" / unit
    report_dir.mkdir(parents=True)
    (run_root / "output" / "strategy").mkdir(parents=True, exist_ok=True)

    signal_name = "合成反转(月)"
    signal_version_id = "ver-4a4synthetic0004"
    top_n = 10
    invest_fraction = 0.95
    weight_each = 0.095
    accepted_sections = (SECTION_A_NS, SECTION_B_NS)
    slots = list(range(1, MEMBERS_AT_DECISION + 1))

    display = [{"nativeInstrument": _native(s), "symbol": _code(s)} for s in range(1, MEMBER_INTERVALS + 1)]
    members = []
    for slot in range(1, MEMBER_INTERVALS + 1):
        effective, until = (1_483_228_800_000, 1_798_761_599_999) if slot <= MEMBERS_AT_DECISION else (
            1_577_836_800_000, 1_798_761_599_999
        )
        members.append({
            "assetId": _stable(slot), "code": _code(slot), "instrumentId": _stable(slot),
            "symbol": _code(slot), "effectiveTime": effective, "effectiveUntil": until,
            "knownAt": 1_451_606_400_000,
        })

    params = {"top_n": top_n, "invest_fraction": invest_fraction, "weighting": "equal", "short_n": 0, "signal": signal_name}
    invocation = {
        "runId": run_id, "title": object_name, "mode": "run", "operation": "strategy.backtest",
        "entry": "strategy.py", "params": params, "generation": 1,
        "backtest": {"engine": "nautilus"},
        "libraryValues": {"items": [{
            "name": signal_name, "parameter": "signal", "fields": ["value"],
            "version": 1, "versionId": signal_version_id, "state": "updating",
        }]},
        "index": {"selection": {"instrument": {"symbol": "000905.SH", "venueId": "CN", "calendarId": "XSHG"}},
                  "members": members, "intervals": MEMBER_INTERVALS, "instruments": MEMBER_INTERVALS},
        "display": display,
        "runSettings": {"capital": 1_000_000, "fill": "nextOpen"},
    }
    (run_root / "invocation.json").write_text(json.dumps(invocation, ensure_ascii=False), encoding="utf-8")

    info = {
        "instruments": [{"id": _native(s), "symbol": _code(s), "venue": "CN", "marketType": "spot", "rows": 100, "version": 1}
                        for s in range(1, MEMBER_INTERVALS + 1)],
        "sources": [{"nativeInstrument": _native(s),
                     "instrument": {"instrumentId": _stable(s), "symbol": _code(s), "venueId": "CN", "calendarId": "XSHG"}}
                    for s in range(1, MEMBER_INTERVALS + 1)],
    }
    (run_root / "info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

    # Descending scores: slot 20 has highest score (rank 1), slot 1 has lowest (rank 20).
    def desc_score(slot: int) -> float:
        return round(float(slot) * 0.1, 6)

    signal_rows = [
        {"name": signal_name, "instrument": _native(s), "field": "value", "value": desc_score(s),
         "version": 1, "ts_event": sec - 86_400_000_000_000, "ts_init": sec}
        for sec in accepted_sections for s in slots
    ]
    parquet.write_table(pa.table({k: [r[k] for r in signal_rows]
                                  for k in ("name", "instrument", "field", "value", "version", "ts_event", "ts_init")}),
                        run_root / "library-values.parquet")

    desc_slots = sorted(slots, reverse=True)
    ranking_rows = []
    for sec in accepted_sections:
        for rank, s in enumerate(desc_slots, start=1):
            ranking_rows.append({
                "index": len(ranking_rows), "ts_available": str(sec), "instrument": _native(s),
                "rank": rank, "value": desc_score(s), "weight": weight_each if rank <= top_n else 0.0,
            })
    parquet.write_table(pa.table({k: [r[k] for r in ranking_rows]
                                  for k in ("index", "ts_available", "instrument", "rank", "value", "weight")}),
                        report_dir / "report-ranking.parquet")

    decision_rows = [
        {"index": 0, "ts_available": str(SECTION_SKIP_NS), "state": "skipped", "reason": "Earlier orders are still open", "version": 1},
        {"index": 1, "ts_available": str(SECTION_A_NS), "state": "rebalanced", "reason": "monthly rebalance", "version": 1},
        {"index": 2, "ts_available": str(SECTION_B_NS), "state": "rebalanced", "reason": "monthly rebalance", "version": 1},
    ]
    parquet.write_table(pa.table({k: [r[k] for r in decision_rows]
                                  for k in ("index", "ts_available", "state", "reason", "version")}),
                        report_dir / "report-rebalances.parquet")

    orders = [
        {"client_order_id": f"o-{sec}-1", "instrument_id": _native(20), "side": "BUY",
         "quantity": 100.0, "status": "Filled", "ts_init": str(sec + 1)}
        for sec in accepted_sections
    ]
    parquet.write_table(pa.table({k: [r[k] for r in orders]
                                  for k in ("client_order_id", "instrument_id", "side", "quantity", "status", "ts_init")}),
                        report_dir / "report-orders.parquet")
    fills = [{"instrument_id": r["instrument_id"], "status": r["status"], "filled_qty": 100.0, "ts_init": r["ts_init"]}
             for r in orders]
    parquet.write_table(pa.table({k: [r[k] for r in fills]
                                  for k in ("instrument_id", "status", "filled_qty", "ts_init")}),
                        report_dir / "report-order-fills.parquet")
    trade_fills = [{"trade_id": f"t-{i}", "last_qty": 100.0, "last_px": 10.0, "ts_event": r["ts_init"]}
                   for i, r in enumerate(fills)]
    parquet.write_table(pa.table({k: [r[k] for r in trade_fills]
                                  for k in ("trade_id", "last_qty", "last_px", "ts_event")}),
                        report_dir / "report-fills.parquet")
    positions = [{"position_id": "p-0", "quantity": 100.0, "ts_opened": SECTION_A_NS + 1}]
    parquet.write_table(pa.table({k: [r[k] for r in positions] for k in ("position_id", "quantity", "ts_opened")}),
                        report_dir / "report-positions.parquet")
    account = [{"index": 0, "total": 1_000_000.0, "locked": 0.0, "free": 1_000_000.0, "currency": "CNY",
                "account_id": "SIM_CNY-001", "account_type": "MARGIN"}]
    parquet.write_table(pa.table({k: [r[k] for r in account]
                                  for k in ("index", "total", "locked", "free", "currency", "account_id", "account_type")}),
                        report_dir / "report-account.parquet")
    events = [{"event_id": f"e-{i}", "ts_event": r["ts_init"]} for i, r in enumerate(orders)]
    parquet.write_table(pa.table({k: [r[k] for r in events] for k in ("event_id", "ts_event")}),
                        report_dir / "report-order-events.parquet")

    actual_map = {_code(s): 0.0 for s in slots}
    actual_map[_code(20)] = 0.095
    ledger_w = 0.091 if corrupt_ledger_weight else weight_each
    ledger_rows = []
    for sec in accepted_sections:
        targets = {_code(s): (ledger_w if rank <= top_n else 0.0) for rank, s in enumerate(desc_slots, start=1)}
        ledger_orders = [{"name": _code(20), "side": "Buy", "qty": 100.0, "filled": 100.0, "price": 10.0,
                          "status": "Filled", "reason": None}]
        ledger_rows.append({
            "at": sec // 1_000_000, "targets": json.dumps(targets), "ranks": json.dumps({}),
            "values": json.dumps({}), "actual": json.dumps(actual_map),
            "orders": json.dumps(ledger_orders), "count": 1, "unfilled": json.dumps([]), "skipped": None,
        })
    parquet.write_table(pa.table({k: [r[k] for r in ledger_rows]
                                  for k in ("at", "targets", "ranks", "values", "actual", "orders", "count", "unfilled", "skipped")}),
                        run_root / "output" / "strategy" / "rebalances.parquet")

    def artifact(rel: str, title: str) -> dict:
        pf = parquet.ParquetFile(run_root / "output" / rel)
        return {"name": rel, "title": title, "kind": "table", "rows": int(pf.metadata.num_rows),
                "columns": [c.name for c in pf.schema_arrow]}

    index = {
        "runId": run_id, "operation": "strategy.backtest", "status": "completed", "parameters": params,
        "artifacts": [
            artifact(f"python/{unit}/report-ranking.parquet", "Signal ranking"),
            artifact(f"python/{unit}/report-rebalances.parquet", "Signal rebalances"),
            artifact(f"python/{unit}/report-orders.parquet", "Orders"),
            artifact(f"python/{unit}/report-order-fills.parquet", "Order fills"),
            artifact(f"python/{unit}/report-fills.parquet", "Fills"),
            artifact(f"python/{unit}/report-positions.parquet", "Positions"),
            artifact(f"python/{unit}/report-account.parquet", "Account · SIM_CNY"),
            artifact(f"python/{unit}/report-order-events.parquet", "Order events"),
        ],
    }
    (run_root / "output" / "result-index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    obj_rec = {"id": object_id, "kind": "strategy", "name": object_name, "folder": None, "preset": None,
               "version": 1, "createdAt": created_ms, "updatedAt": created_ms,
               "workspaceId": workspace_id, "deleted": False, "settings": {"inputs": {}}}
    run_rec = {"id": run_id, "objectId": object_id, "name": object_name, "objectKind": "strategy",
               "state": "completed", "number": 1, "runKind": "run", "createdAt": created_ms,
               "updatedAt": created_ms, "workspaceId": workspace_id, "deleted": False,
               "data": {"until": 1_796_659_199_999}, "settings": {"account": {}, "data": {}}, "metrics": {}}
    return obj_rec, run_rec


def _build_execution_only_run(
    quant_dir: Path,
    *,
    workspace_id: str,
    object_id: str,
    run_id: str,
    object_name: str,
    created_ms: int,
    include_orders: bool = True,
) -> tuple[dict, dict]:
    """Synthetic #1-shaped execution-only run: no decision/ranking evidence, only simulated orders & fills."""
    run_root = quant_dir / "qruns" / run_id
    (run_root / "output" / "strategy").mkdir(parents=True, exist_ok=True)
    native_etf = "510300_SH-CN-17076700.SIM_CNY"
    stable_etf = "vi2_" + hashlib.sha256(b"510300.SH").hexdigest()[:24]

    invocation = {
        "runId": run_id, "title": object_name, "mode": "run", "operation": "strategy.backtest",
        "entry": "strategy.py", "params": {"window": 200}, "generation": 1,
        "backtest": {"engine": "nautilus"},
        "libraryValues": {"path": None, "items": []}, "index": None,
        "display": [{"nativeInstrument": native_etf, "symbol": "510300.SH"}],
        "runSettings": {"capital": 1_000_000, "fill": "nextOpen"},
    }
    (run_root / "invocation.json").write_text(json.dumps(invocation, ensure_ascii=False), encoding="utf-8")

    info = {
        "instruments": [{"id": native_etf, "symbol": "510300.SH", "venue": "CN", "marketType": "spot", "rows": 100, "version": 1}],
        "sources": [{"nativeInstrument": native_etf,
                     "instrument": {"instrumentId": stable_etf, "symbol": "510300.SH", "venueId": "CN", "calendarId": "XSHG"}}],
    }
    (run_root / "info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")

    if include_orders:
        orders = [
            {"id": "O-1", "time": 1_550_041_200_000, "instrument": "510300.SH", "side": "Buy", "type": "Market",
             "qty": 1000.0, "filled": 1000.0, "price": 3.0, "status": "Filled",
             "filledAt": 1_550_107_800_000.0, "reason": None},
            {"id": "O-2", "time": 1_550_041_201_000, "instrument": "510300.SH", "side": "Buy", "type": "Market",
             "qty": 500.0, "filled": 0.0, "price": None, "status": "Rejected",
             "filledAt": None, "reason": "Not enough balance"},
            {"id": "O-3", "time": 1_550_214_000_000, "instrument": "510300.SH", "side": "Sell", "type": "Market",
             "qty": 1000.0, "filled": 1000.0, "price": 3.1, "status": "Filled",
             "filledAt": 1_550_453_400_000.0, "reason": None},
        ]
        fills = [
            {"instrument": native_etf, "time": 1_550_107_800_000, "side": "buy", "price": 3.0, "quantity": 1000.0},
            {"instrument": native_etf, "time": 1_550_453_400_000, "side": "sell", "price": 3.1, "quantity": 1000.0},
        ]
    else:
        orders, fills = [], []

    order_schema = pa.schema([
        ("id", pa.string()), ("time", pa.int64()), ("instrument", pa.string()), ("side", pa.string()),
        ("type", pa.string()), ("qty", pa.float64()), ("filled", pa.float64()), ("price", pa.float64()),
        ("status", pa.string()), ("filledAt", pa.float64()), ("reason", pa.string()),
    ])
    parquet.write_table(
        pa.Table.from_pylist(orders, schema=order_schema),
        run_root / "output" / "strategy" / "orders.parquet",
    )
    fill_schema = pa.schema([
        ("instrument", pa.string()), ("time", pa.int64()), ("side", pa.string()),
        ("price", pa.float64()), ("quantity", pa.float64()),
    ])
    parquet.write_table(
        pa.Table.from_pylist(fills, schema=fill_schema),
        run_root / "output" / "strategy" / "fills.parquet",
    )

    index = {
        "runId": run_id, "operation": "strategy.backtest", "status": "completed",
        "artifacts": [
            {"name": "strategy/orders.parquet", "title": "Orders", "kind": "table", "rows": len(orders),
             "columns": list(order_schema.names)},
            {"name": "strategy/fills.parquet", "title": "Fills", "kind": "table", "rows": len(fills),
             "columns": list(fill_schema.names)},
        ],
    }
    (run_root / "output" / "result-index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

    obj_rec = {"id": object_id, "kind": "strategy", "name": object_name, "folder": None, "preset": None,
               "version": 1, "createdAt": created_ms, "updatedAt": created_ms,
               "workspaceId": workspace_id, "deleted": False, "settings": {"inputs": {}}}
    run_rec = {"id": run_id, "objectId": object_id, "name": object_name, "objectKind": "strategy",
               "state": "completed", "number": 1, "runKind": "run", "createdAt": created_ms,
               "updatedAt": created_ms, "workspaceId": workspace_id, "deleted": False,
               "data": {"until": 1_796_659_199_999}, "settings": {"account": {}, "data": {}}, "metrics": {}}
    return obj_rec, run_rec


_CATALOG_DRIVER_ENTRY = '''"""Isolated 3-process test driver exercising catalog.py over a real ModuleProcess ctx."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from talyx_sdk.declare import Model, Module
from talyx_sdk.process import Call, Context

from modules.recommendation.backend.catalog import import_history, list_completed_runs, preflight_history
from modules.recommendation.backend.desk_store import DeskStore
from modules.recommendation.backend.domain import DomainError
from modules.recommendation.backend.history import query_history, record_run_history_async
from modules.recommendation.backend.providers.evidence import GoldenExpectations
from modules.recommendation.backend.providers.run_source import QuantEvidenceSource
from modules.recommendation.backend.store import Store

module = Module("rec_catalog_driver")
CTX: Context | None = None
STORE: Store | None = None
DESK_STORE: DeskStore | None = None


class Empty(Model):
    pass


class RunTarget(Model):
    objectId: str
    runId: str
    useDeskStore: bool = False


class VerifyCompatInput(Model):
    objectId: str
    runId: str
    bindingId: str
    expectations: dict[str, Any]


@module.on_start
async def start(ctx: Context) -> None:
    global CTX, STORE, DESK_STORE
    CTX = ctx
    directories = await ctx.platform.storage()
    root = Path(directories["dataDir"])
    base = Store(root / "catalog.sqlite3")
    await asyncio.to_thread(base.migrate)
    desk = DeskStore(root / "catalog-desk.sqlite3")
    await asyncio.to_thread(desk.open_desk)
    STORE = base
    DESK_STORE = desk


@module.action(effects=["read"])
async def list_runs(input: Empty, call: Call) -> dict[str, Any]:
    """List completed strategy runs for the caller workspace."""
    rows = await list_completed_runs(CTX, call.workspace_id)
    return {"items": rows}


@module.action(effects=["read"])
async def preflight(input: RunTarget, call: Call) -> dict[str, Any]:
    """Run read-only preflight capability and evidence verification for one run."""
    return await preflight_history(CTX, call.workspace_id, input.objectId, input.runId)


@module.action(effects=["write"])
async def do_import(input: RunTarget, call: Call) -> dict[str, Any]:
    """Import one completed run into the isolated recommendation store."""
    ws = call.workspace_id
    target_store = DESK_STORE if input.useDeskStore else STORE
    try:
        outcome = await import_history(CTX, target_store, ws, input.objectId, input.runId)
    except DomainError as error:
        bindings = await asyncio.to_thread(target_store.list_bindings, ws)
        snaps = await asyncio.to_thread(query_history, target_store, ws)
        return {
            "ok": False,
            "error": {"code": error.code, "message": error.message, "details": error.details},
            "bindingsCount": len(bindings),
            "snapshotsCount": len(snaps),
        }

    def inspect():
        binding = target_store.get_binding(ws, outcome["bindingId"])
        rev = target_store.get_revision_config(ws, outcome["bindingId"], outcome["revision"])
        snaps = query_history(target_store, ws, binding_id=outcome["bindingId"], limit=1000)
        outbox = target_store.pending_outbox(ws)
        payloads = [target_store.get_snapshot(ws, s["snapshotId"])["payload"] for s in snaps]
        dash = target_store.dashboard(ws) if isinstance(target_store, DeskStore) else None
        first = payloads[0] if payloads else None
        first_summary = (
            {
                "outcome": first.get("outcome"),
                "channel": first.get("channel"),
                "mode": first.get("mode"),
                "validity": first.get("validity"),
                "publication": first.get("publication"),
                "simulation": first.get("simulation"),
                "targetsCount": len(first.get("targets") or []),
                "rankingCount": len(first.get("ranking") or []),
                "eventsCount": len(first.get("events") or []),
            }
            if first
            else None
        )
        return {
            "binding": binding,
            "revisionConfig": rev,
            "snapshotIds": [s["snapshotId"] for s in snaps],
            "revisions": sorted({s["revisionNo"] for s in snaps}),
            "channels": sorted({s["channel"] for s in snaps}),
            "modes": sorted({s["mode"] for s in snaps}),
            "validities": sorted({s["validity"] for s in snaps}),
            "outboxCount": len(outbox),
            "firstPayload": first_summary,
            "dashboard": dash,
        }

    state = await asyncio.to_thread(inspect)
    return {"ok": True, "outcome": outcome, **state}


@module.action(effects=["write"])
async def replay_via_history_recorder(input: VerifyCompatInput, call: Call) -> dict[str, Any]:
    """Prove business payloads imported by catalog.import_history match history.record_run_history_async bit-for-bit."""
    ws = call.workspace_id
    rev = await asyncio.to_thread(STORE.get_revision_config, ws, input.bindingId, 1)
    from modules.recommendation.backend.domain import BindingConfig

    peer = Store(":memory:")
    await asyncio.to_thread(peer.migrate)
    await asyncio.to_thread(peer.create_binding, ws, BindingConfig.from_dict(rev["config"]))
    source = QuantEvidenceSource(CTX, workspace=ws)
    recorded = await record_run_history_async(
        peer,
        workspace_id=ws,
        binding_id=input.bindingId,
        revision=1,
        source=source,
        expectations=GoldenExpectations.from_dict(input.expectations),
        request_run_id=input.runId,
    )

    def compare():
        cat_rows = query_history(STORE, ws, binding_id=input.bindingId, limit=1000)
        rec_rows = query_history(peer, ws, binding_id=input.bindingId, limit=1000)
        cat_digests = {
            (r["sessionDate"], r["channel"]): STORE.get_snapshot(ws, r["snapshotId"])["resultDigest"]
            for r in cat_rows
        }
        rec_digests = {
            (r["sessionDate"], r["channel"]): peer.get_snapshot(ws, r["snapshotId"])["resultDigest"]
            for r in rec_rows
        }
        # Manifest ids differ between two independent stores, so compare payloads without inputManifestId/snapshotId.
        cat_biz = {}
        rec_biz = {}
        for r in cat_rows:
            p = STORE.get_snapshot(ws, r["snapshotId"])["payload"]
            p.pop("snapshotId", None)
            p.pop("inputManifestId", None)
            p.pop("observedAt", None)
            cat_biz[(r["sessionDate"], r["channel"])] = p
        for r in rec_rows:
            p = peer.get_snapshot(ws, r["snapshotId"])["payload"]
            p.pop("snapshotId", None)
            p.pop("inputManifestId", None)
            p.pop("observedAt", None)
            rec_biz[(r["sessionDate"], r["channel"])] = p
        peer.close()
        return {
            "verdict": recorded["verdict"],
            "keysMatch": sorted(cat_digests) == sorted(rec_digests),
            "payloadsEqual": cat_biz == rec_biz,
            "count": len(cat_rows),
        }

    return await asyncio.to_thread(compare)
'''


def _prepare_catalog_driver(modules_root: Path) -> Path:
    driver_dir = modules_root / "rec_catalog_driver"
    (driver_dir / "backend").mkdir(parents=True, exist_ok=True)
    (driver_dir / "__init__.py").write_text("", encoding="utf-8")
    (driver_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (driver_dir / "talyx.module.json").write_text(json.dumps({
        "manifestVersion": 5,
        "id": "rec_catalog_driver",
        "name": "Catalog History Driver",
        "version": "0.1.0",
        "description": "Isolated platform test driver for recommendation catalog.py.",
        "entries": {"backend": "backend.entry"},
        "requires": {"quant": {}, "market": {}},
    }), encoding="utf-8")
    (driver_dir / "backend" / "entry.py").write_text(_CATALOG_DRIVER_ENTRY, encoding="utf-8")
    return driver_dir


def test_catalog_history_end_to_end_on_isolated_three_process_platform(tmp_path):
    """Real Market + Quant + ModuleProcess driver over isolated synthetic seeds covering:
    - list_completed_runs: descending createdAt order, UUIDv5 bindingId, profile detection (#8/#4/#1/None),
      capabilities (ranked_history / execution_only / unsupported), workspace isolation;
    - preflight_history: verified ranked (#8, #4 with skipped event), execution_only (#1), refused corrupt
      ranked run (#6-like), foreign-workspace refusal, zero machine-path leakage;
    - import_history: Store and DeskStore, history-only disabled/unactivated binding with parity='passed',
      atomic publish_history_batch, idempotent repeat imports, 100% compatibility with record_run_history_async,
      and DomainError(code='unsupported_run') with zero writes for incompatible runs."""
    saved_proxy = _sanitize_proxy_env()

    async def scenario():
        data_dir = tmp_path / "data"
        quant_dir = data_dir / "modules" / "quant"
        modules_root = tmp_path / "modules"
        modules_root.mkdir(parents=True, exist_ok=True)
        links = []
        added_sys_path = False
        try:
            for name in ("market", "quant"):
                link = modules_root / name
                link.symlink_to(REPO / "modules" / name, target_is_directory=True)
                links.append(link)
            driver_dir = _prepare_catalog_driver(modules_root)
            if str(modules_root) not in sys.path:
                sys.path.insert(0, str(modules_root))
                added_sys_path = True
            write_contract(driver_dir)

            async with running(
                tmp_path,
                official_root=modules_root,
                wait=("market", "quant", "rec_catalog_driver"),
                data_dir=data_dir,
            ) as platform:
                workspace = await platform.workspace("owner")
                other = await platform.workspace("foreign")

                # Seed 6 synthetic runs with distinct createdAt timestamps into isolated Quant SQLite.
                base_ms = int(datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp() * 1000)
                run8 = build_synthetic_run(quant_dir, workspace_id=workspace)
                obj8 = {**run8.object_record, "name": "策略8 合成低波动 Top18（月）", "folder": None,
                        "preset": None, "version": 1, "createdAt": base_ms + 40_000}
                rec8 = {**run8.run_record, "name": obj8["name"], "createdAt": base_ms + 40_000}

                obj4, rec4 = _build_ranked_descending_run(
                    quant_dir, workspace_id=workspace, object_id=RUN4_OBJECT_ID, run_id=RUN4_ID,
                    object_name="策略4 合成反转 Top10（月）", created_ms=base_ms + 50_000,
                )
                obj1, rec1 = _build_execution_only_run(
                    quant_dir, workspace_id=workspace, object_id=RUN1_OBJECT_ID, run_id=RUN1_ID,
                    object_name="策略1 合成趋势过滤持有", created_ms=base_ms + 30_000, include_orders=True,
                )
                # Sweep run on #1 (no execution artifacts, runKind='sweep')
                (quant_dir / "qruns" / RUN1_SWEEP_ID).mkdir(parents=True, exist_ok=True)
                rec1_sweep = {
                    "id": RUN1_SWEEP_ID, "objectId": RUN1_OBJECT_ID, "name": obj1["name"],
                    "objectKind": "strategy", "state": "completed", "number": 2, "runKind": "sweep",
                    "createdAt": base_ms + 20_000, "updatedAt": base_ms + 20_000,
                    "workspaceId": workspace, "deleted": False, "data": {}, "settings": {}, "metrics": {},
                }
                # Corrupt ranked run (#6-like ledger weight mismatch)
                obj6, rec6 = _build_ranked_descending_run(
                    quant_dir, workspace_id=workspace, object_id=RUN6_OBJECT_ID, run_id=RUN6_ID,
                    object_name="策略6 坏账本权重校验", created_ms=base_ms + 15_000, corrupt_ledger_weight=True,
                )
                # Zero-order run named 策略10 (must NOT match #1!)
                obj10, rec10 = _build_execution_only_run(
                    quant_dir, workspace_id=workspace, object_id=RUN10_OBJECT_ID, run_id=RUN10_ID,
                    object_name="策略10 目标波动率仓位", created_ms=base_ms + 10_000, include_orders=False,
                )

                records = sqlite3.connect(quant_dir / "work-records.sqlite3")
                records.execute("CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, content TEXT, PRIMARY KEY(kind, id))")
                for obj in (obj8, obj4, obj1, obj6, obj10):
                    records.execute("INSERT OR REPLACE INTO records VALUES ('qobject', ?, ?)",
                                    (obj["id"], json.dumps(obj, ensure_ascii=False)))
                for rec in (rec8, rec4, rec1, rec1_sweep, rec6, rec10):
                    records.execute("INSERT OR REPLACE INTO records VALUES ('qrun', ?, ?)",
                                    (rec["id"], json.dumps(rec, ensure_ascii=False)))
                records.commit()
                records.close()

                listed_owner = await platform.call("rec_catalog_driver.list_runs", {}, workspace=workspace)
                listed_other = await platform.call("rec_catalog_driver.list_runs", {}, workspace=other)

                pf8 = await platform.call("rec_catalog_driver.preflight", {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID}, workspace=workspace)
                pf4 = await platform.call("rec_catalog_driver.preflight", {"objectId": RUN4_OBJECT_ID, "runId": RUN4_ID}, workspace=workspace)
                pf1 = await platform.call("rec_catalog_driver.preflight", {"objectId": RUN1_OBJECT_ID, "runId": RUN1_ID}, workspace=workspace)
                pf6 = await platform.call("rec_catalog_driver.preflight", {"objectId": RUN6_OBJECT_ID, "runId": RUN6_ID}, workspace=workspace)
                pf_foreign = await platform.call("rec_catalog_driver.preflight", {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID}, workspace=other)

                # Refused imports MUST write nothing before valid imports run.
                refused_sweep = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN1_OBJECT_ID, "runId": RUN1_SWEEP_ID}, workspace=workspace)
                refused_bad = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN6_OBJECT_ID, "runId": RUN6_ID}, workspace=workspace)
                refused_zero = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN10_OBJECT_ID, "runId": RUN10_ID}, workspace=workspace)
                refused_foreign = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID}, workspace=other)

                # Valid imports + idempotent repeats + DeskStore + history.record_run_history_async parity.
                imp8_1 = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID}, workspace=workspace)
                imp8_2 = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID}, workspace=workspace)
                compat8 = await platform.call(
                    "rec_catalog_driver.replay_via_history_recorder",
                    {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID, "bindingId": imp8_1["outcome"]["bindingId"],
                     "expectations": run8.expectations},
                    workspace=workspace,
                )
                imp4_1 = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN4_OBJECT_ID, "runId": RUN4_ID}, workspace=workspace)
                imp4_2 = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN4_OBJECT_ID, "runId": RUN4_ID}, workspace=workspace)
                imp1_1 = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN1_OBJECT_ID, "runId": RUN1_ID}, workspace=workspace)
                imp1_2 = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN1_OBJECT_ID, "runId": RUN1_ID}, workspace=workspace)
                imp8_desk = await platform.call("rec_catalog_driver.do_import", {"objectId": RUN8_OBJECT_ID, "runId": RUN8_ID, "useDeskStore": True}, workspace=workspace)

                return {
                    "workspace": workspace, "other": other,
                    "listed_owner": listed_owner, "listed_other": listed_other,
                    "pf8": pf8, "pf4": pf4, "pf1": pf1, "pf6": pf6, "pf_foreign": pf_foreign,
                    "refused_sweep": refused_sweep, "refused_bad": refused_bad,
                    "refused_zero": refused_zero, "refused_foreign": refused_foreign,
                    "imp8_1": imp8_1, "imp8_2": imp8_2, "compat8": compat8,
                    "imp4_1": imp4_1, "imp4_2": imp4_2,
                    "imp1_1": imp1_1, "imp1_2": imp1_2,
                    "imp8_desk": imp8_desk,
                }
        finally:
            _restore_proxy_env(saved_proxy)
            for link in links:
                os.unlink(link)
            if added_sys_path and str(modules_root) in sys.path:
                sys.path.remove(str(modules_root))
            for loaded in [k for k in sys.modules if k == "rec_catalog_driver" or k.startswith("rec_catalog_driver.")]:
                del sys.modules[loaded]

    res = run(scenario())
    ws = res["workspace"]

    # Zero machine paths leaked anywhere in any answer or error.
    assert str(tmp_path) not in json.dumps(res, ensure_ascii=False)

    # 1. list_completed_runs ordering, bindingId, profile, capability, isolation
    items = res["listed_owner"]["items"]
    assert res["listed_other"]["items"] == []
    assert [row["runId"] for row in items] == [RUN4_ID, RUN8_ID, RUN1_ID, RUN1_SWEEP_ID, RUN6_ID, RUN10_ID]
    by_run = {row["runId"]: row for row in items}
    for row in items:
        assert row["bindingId"] == history_binding_id(ws, row["objectId"], row["runId"])
        uuid.UUID(row["bindingId"])
    assert by_run[RUN4_ID]["profile"] == "#4" and by_run[RUN4_ID]["capability"] == "ranked_history"
    assert by_run[RUN4_ID]["channels"] == ["decision", "simulation"]
    assert by_run[RUN8_ID]["profile"] == "#8" and by_run[RUN8_ID]["capability"] == "ranked_history"
    assert by_run[RUN1_ID]["profile"] == "#1" and by_run[RUN1_ID]["capability"] == "execution_only"
    assert by_run[RUN1_ID]["channels"] == ["simulation"]
    assert by_run[RUN1_SWEEP_ID]["profile"] == "#1" and by_run[RUN1_SWEEP_ID]["capability"] == "unsupported"
    assert by_run[RUN1_SWEEP_ID]["channels"] == []
    assert by_run[RUN10_ID]["profile"] is None  # 策略10 must never be misclassified as #1
    assert by_run[RUN10_ID]["capability"] == "unsupported" and by_run[RUN10_ID]["reason"] == "no_execution_events"
    assert by_run[RUN6_ID]["profile"] is None

    # 2. preflight_history verification
    assert res["pf8"]["verified"] is True and res["pf8"]["capability"] == "ranked_history"
    assert res["pf8"]["profile"] == "#8"
    assert res["pf8"]["totals"]["acceptedSections"] == 2 and res["pf8"]["totals"]["rankingRows"] == 40
    assert res["pf4"]["verified"] is True and res["pf4"]["capability"] == "ranked_history"
    assert res["pf4"]["profile"] == "#4"
    assert res["pf4"]["totals"]["decisionEvents"] == 3 and res["pf4"]["totals"]["acceptedSections"] == 2
    assert res["pf4"]["totals"]["skippedEvents"] == 1
    assert res["pf1"]["verified"] is True and res["pf1"]["capability"] == "execution_only"
    assert res["pf1"]["profile"] == "#1" and res["pf1"]["channels"] == ["simulation"]
    assert res["pf1"]["totals"]["simulationSections"] == 2 and res["pf1"]["totals"]["orders"] == 3
    assert res["pf1"]["totals"]["fills"] == 2 and res["pf1"]["totals"]["rejected"] == 1
    assert res["pf6"]["verified"] is False and res["pf6"]["capability"] == "unsupported"
    assert res["pf6"]["reason"] == "ledger_targets_mismatch"
    assert res["pf_foreign"]["verified"] is False and res["pf_foreign"]["capability"] == "unsupported"
    assert res["pf_foreign"]["name"] == ""

    # 3. Refused imports raise DomainError(code='unsupported_run') and write nothing
    for refused in (res["refused_sweep"], res["refused_bad"], res["refused_zero"], res["refused_foreign"]):
        assert refused["ok"] is False
        assert refused["error"]["code"] == "unsupported_run"
        assert refused["bindingsCount"] == 0 and refused["snapshotsCount"] == 0

    # 4. #8 import + idempotency + bit-exact compatibility with record_run_history_async
    imp8_1, imp8_2 = res["imp8_1"], res["imp8_2"]
    assert imp8_1["ok"] is True and imp8_2["ok"] is True
    assert imp8_1["outcome"] == imp8_2["outcome"]
    assert imp8_1["outcome"]["bindingId"] == history_binding_id(ws, RUN8_OBJECT_ID, RUN8_ID)
    assert imp8_1["outcome"]["revision"] == 1
    assert imp8_1["outcome"]["decisionCount"] == 2 and imp8_1["outcome"]["simulationCount"] == 2
    assert imp8_1["snapshotIds"] == imp8_2["snapshotIds"]
    assert imp8_1["revisions"] == [1] and imp8_2["revisions"] == [1]
    assert imp8_1["channels"] == ["decision", "simulation"]
    assert imp8_1["modes"] == ["replay"] and imp8_1["validities"] == ["historical"]
    assert imp8_1["outboxCount"] == 0
    assert imp8_1["binding"]["activation"] == "disabled" and imp8_1["binding"]["activeRevision"] is None
    assert imp8_1["revisionConfig"]["validation"]["parity"] == "passed"
    cfg8 = imp8_1["revisionConfig"]["config"]
    assert cfg8["channels"] == ["decision", "simulation"] and "watch" not in cfg8["channels"]
    assert cfg8["adapter"] == {"kind": "ranked_targets", "version": 1}
    assert cfg8["budget"] == {"kind": "long_only_equal", "weightEach": WEIGHT_EACH, "cashWeight": 0.145}
    assert res["compat8"]["verdict"] == "passed"
    assert res["compat8"]["keysMatch"] is True and res["compat8"]["payloadsEqual"] is True
    assert res["compat8"]["count"] == 4

    # 5. #4 descending + skipped import + idempotency
    imp4_1, imp4_2 = res["imp4_1"], res["imp4_2"]
    assert imp4_1["ok"] is True and imp4_1["outcome"] == imp4_2["outcome"]
    assert imp4_1["outcome"]["decisionCount"] == 2 and imp4_1["outcome"]["simulationCount"] == 2
    assert imp4_1["snapshotIds"] == imp4_2["snapshotIds"] and imp4_2["revisions"] == [1]
    assert imp4_1["binding"]["activation"] == "disabled" and imp4_1["binding"]["activeRevision"] is None
    assert imp4_1["revisionConfig"]["validation"]["parity"] == "passed"
    assert imp4_1["revisionConfig"]["config"]["budget"] == {"kind": "long_only_equal", "weightEach": 0.095, "cashWeight": 0.05}

    # 6. #1 execution_only import + idempotency
    imp1_1, imp1_2 = res["imp1_1"], res["imp1_2"]
    assert imp1_1["ok"] is True and imp1_1["outcome"] == imp1_2["outcome"]
    assert imp1_1["outcome"]["decisionCount"] == 0 and imp1_1["outcome"]["simulationCount"] == 2
    assert imp1_1["snapshotIds"] == imp1_2["snapshotIds"] and imp1_2["revisions"] == [1]
    assert imp1_1["channels"] == ["simulation"] and imp1_1["modes"] == ["replay"]
    assert imp1_1["binding"]["activation"] == "disabled" and imp1_1["binding"]["activeRevision"] is None
    assert imp1_1["revisionConfig"]["validation"]["parity"] == "passed"
    cfg1 = imp1_1["revisionConfig"]["config"]
    assert cfg1["channels"] == ["simulation"] and cfg1["adapter"] == {"kind": "ranked_targets", "version": 1}
    assert cfg1["budget"] is None
    assert imp1_1["firstPayload"]["outcome"] == "updated"
    assert imp1_1["firstPayload"]["simulation"]["ordersCount"] == 2
    assert len(imp1_1["firstPayload"]["simulation"]["unfilled"]) == 1

    # 7. DeskStore subclass compatibility
    desk_res = res["imp8_desk"]
    assert desk_res["ok"] is True
    dash = desk_res["dashboard"]
    binding_row = next(b for b in dash["bindings"] if b["bindingId"] == desk_res["outcome"]["bindingId"])
    assert binding_row["verified"] is True and binding_row["activation"] == "disabled"
    assert binding_row["activeRevision"] is None and binding_row["recipeId"] is None
    assert len(dash["history"]) == 4


def test_list_completed_runs_caps_at_50_newest_and_rejects_path_injection():
    """Verify limit=50 newest-first truncation and strict identifier validation without touching Quant."""
    workspace = "ws-limit-test"
    object_id = "00000000-0000-4000-8000-000000000050"

    class FakeCtx:
        async def call(self, action, payload, *, workspace=None):
            if action == "quant.list_objects":
                return {"items": [{"objectId": object_id, "name": "策略8 排序压测", "kind": "strategy",
                                   "workspaceId": workspace}], "nextCursor": None}
            if action == "quant.list_runs":
                items = [
                    {"runId": f"run-{i:03d}", "workspaceId": workspace, "state": "completed",
                     "runKind": "sweep", "createdAt": f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}Z"}
                    for i in range(65)
                ]
                return {"items": items, "nextCursor": None}
            raise AssertionError(f"unexpected call {action}")

    rows = run(list_completed_runs(FakeCtx(), workspace))
    assert len(rows) == MAX_COMPLETED_RUNS == 50
    assert rows[0]["runId"] == "run-064"
    assert rows[-1]["runId"] == "run-015"
    assert all(row["profile"] == "#8" for row in rows)

    with pytest.raises(DomainError) as bad_ws:
        run(list_completed_runs(FakeCtx(), "../etc/passwd"))
    assert bad_ws.value.code == "invalid_input"
    assert "/etc/passwd" not in bad_ws.value.message

    with pytest.raises(DomainError) as bad_run:
        run(preflight_history(FakeCtx(), workspace, object_id, "../../secret"))
    assert bad_run.value.code == "invalid_input"
    assert "secret" not in bad_run.value.message


def test_opt_in_local_host_real_catalog_compatibility(tmp_path):
    """Opt-in read-only compatibility test against a running local Host workspace (never writes data/store).

    Skipped by default because it depends on local machine data; set TALYX_CATALOG_TEST_WORKSPACE
    (and optionally TALYX_CATALOG_TEST_ORIGIN) to run against the live local workspace.
    """
    workspace = os.environ.get("TALYX_CATALOG_TEST_WORKSPACE")
    if not workspace:
        pytest.skip("set TALYX_CATALOG_TEST_WORKSPACE to run opt-in read-only check against local Host data")

    async def scenario():
        store = Store(tmp_path / "isolated-catalog.sqlite3")
        store.migrate()
        try:
            async with quant_reads(workspace) as ctx:
                rows = await list_completed_runs(ctx, workspace)
                assert 0 < len(rows) <= MAX_COMPLETED_RUNS
                by_run = {row["runId"]: row for row in rows}

                run8_id = "run-33d4c144c9af46a9b674ed26229548e5"
                run4_id = "run-3bd8aa96555e4bacbf365051652e4582"
                assert run8_id in by_run and by_run[run8_id]["profile"] == "#8"
                assert run4_id in by_run and by_run[run4_id]["profile"] == "#4"

                pf8 = await preflight_history(ctx, workspace, by_run[run8_id]["objectId"], run8_id)
                assert pf8["verified"] is True and pf8["capability"] == "ranked_history"
                assert pf8["totals"]["acceptedSections"] == 96

                pf4 = await preflight_history(ctx, workspace, by_run[run4_id]["objectId"], run4_id)
                assert pf4["verified"] is True and pf4["capability"] == "ranked_history"
                assert pf4["totals"]["decisionEvents"] == 108

                exec_row = next((r for r in rows if r["profile"] == "#1" and r["capability"] == "execution_only"), None)
                assert exec_row is not None
                pf1 = await preflight_history(ctx, workspace, exec_row["objectId"], exec_row["runId"])
                assert pf1["verified"] is True and pf1["capability"] == "execution_only"

                # Import #1 into isolated tmp_path store and verify idempotency.
                imp1_a = await import_history(ctx, store, workspace, exec_row["objectId"], exec_row["runId"])
                imp1_b = await import_history(ctx, store, workspace, exec_row["objectId"], exec_row["runId"])
                assert imp1_a == imp1_b and imp1_a["decisionCount"] == 0 and imp1_a["simulationCount"] > 0
        finally:
            store.close()

    run(scenario())
