"""Unit tests for catalog profile detection, execution-only verification edges, and path-safe errors."""
from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as parquet
import pytest

from modules.recommendation.backend.catalog import (
    detect_profile,
    history_binding_id,
    import_history,
    preflight_history,
)
from modules.recommendation.backend.domain import DomainError
from modules.recommendation.backend.store import Store


def test_detect_profile_matches_known_strategies_without_false_positives():
    assert detect_profile("策略8 中证500低波动 Top20（月）") == "#8"
    assert detect_profile("策略4 中证500反转 Top10（月）") == "#4"
    assert detect_profile("策略1 趋势过滤持有") == "#1"
    assert detect_profile("#8 CSI500 LowVol") == "#8"
    assert detect_profile("Strategy #4 Reversal") == "#4"
    assert detect_profile("strategy 1 trend") == "#1"
    # Multi-digit strategy numbers and unrelated names must stay None.
    assert detect_profile("策略10 目标波动率仓位") is None
    assert detect_profile("策略14 其他策略") is None
    assert detect_profile("策略80 扩展测试") is None
    assert detect_profile("策略2 通道突破") is None
    assert detect_profile("策略6 沪深300红利Top15") is None
    assert detect_profile("比亚迪均线交叉策略") is None
    assert detect_profile("") is None
    assert detect_profile(None) is None
    assert detect_profile(None, run_id="run-33d4c144c9af46a9b674ed26229548e5") == "#8"


def _seed_exec_run(root: Path, run_id: str, orders: list[dict], *, declared_rows: int | None = None) -> dict:
    run_root = root / run_id
    (run_root / "output" / "strategy").mkdir(parents=True, exist_ok=True)
    invocation = {
        "runId": run_id, "title": "策略1 单测", "mode": "run", "operation": "strategy.backtest",
        "entry": "strategy.py", "params": {"window": 200}, "generation": 1,
        "backtest": {"engine": "nautilus"}, "libraryValues": {"path": None, "items": []}, "index": None,
        "runSettings": {"capital": 1_000_000},
    }
    (run_root / "invocation.json").write_text(json.dumps(invocation, ensure_ascii=False), encoding="utf-8")
    info = {
        "instruments": [{"id": "510300_SH.SIM_CNY", "symbol": "510300.SH", "venue": "CN"}],
        "sources": [{"nativeInstrument": "510300_SH.SIM_CNY",
                     "instrument": {"instrumentId": "vi2_etf", "symbol": "510300.SH",
                                    "venueId": "CN", "calendarId": "XSHG"}}],
    }
    (run_root / "info.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    schema = pa.schema([
        ("id", pa.string()), ("time", pa.int64()), ("instrument", pa.string()), ("side", pa.string()),
        ("type", pa.string()), ("qty", pa.float64()), ("filled", pa.float64()), ("price", pa.float64()),
        ("status", pa.string()), ("filledAt", pa.float64()), ("reason", pa.string()),
    ])
    parquet.write_table(pa.Table.from_pylist(orders, schema=schema), run_root / "output" / "strategy" / "orders.parquet")
    index = {
        "runId": run_id, "operation": "strategy.backtest", "status": "completed",
        "artifacts": [{"name": "strategy/orders.parquet", "title": "Orders", "kind": "table",
                       "rows": len(orders) if declared_rows is None else declared_rows,
                       "columns": list(schema.names)}],
    }
    (run_root / "output" / "result-index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    files = [
        {"name": name, "path": path, "bytes": Path(path).stat().st_size}
        for name, path in (
            ("invocation.json", str(run_root / "invocation.json")),
            ("info.json", str(run_root / "info.json")),
            ("output/result-index.json", str(run_root / "output" / "result-index.json")),
            ("output/strategy/orders.parquet", str(run_root / "output" / "strategy" / "orders.parquet")),
        )
    ]
    return {"objectKind": "strategy", "runId": run_id, "state": "completed",
            "effectiveSettings": {}, "files": files, "runDirectory": str(run_root)}


class _SingleRunCtx:
    def __init__(self, workspace: str, object_id: str, run_id: str, materials: dict):
        self.workspace = workspace
        self.object_id = object_id
        self.run_id = run_id
        self.materials = {**materials, "objectId": object_id, "workspaceId": workspace}

    async def call(self, action: str, payload: dict, *, workspace: str | None = None):
        if action == "quant.list_objects":
            return {"items": [{"objectId": self.object_id, "name": "策略1 单测", "kind": "strategy",
                               "workspaceId": self.workspace}], "nextCursor": None}
        if action == "quant.list_runs":
            if workspace == self.workspace and payload.get("objectId") == self.object_id:
                return {"items": [{"runId": self.run_id, "number": 1, "state": "completed",
                                   "runKind": "single", "createdAt": "2026-12-10T00:00:00Z"}], "nextCursor": None}
            return {"items": [], "nextCursor": None}
        if action == "quant.read_run":
            if payload.get("part") == "materials":
                return {"runId": self.run_id, "part": "materials", "data": self.materials}
            return {"runId": self.run_id, "part": "code", "data": {"files": [], "chars": 0, "nextOffset": None}}
        raise AssertionError(f"unexpected action {action}")


@pytest.mark.parametrize(
    ("order_override", "declared_rows", "expected_reason"),
    [
        ({"side": "LONG"}, None, "execution_order_side_invalid"),
        ({"filled": 2000.0}, None, "execution_order_overfill"),
        ({"price": math.nan}, None, "execution_order_quantity_invalid"),
        ({"qty": -10.0}, None, "execution_order_quantity_invalid"),
        ({}, 99, "index_row_mismatch"),
    ],
)
def test_corrupt_execution_only_orders_refused_without_writes_or_path_leak(
    tmp_path, order_override, declared_rows, expected_reason
):
    ws = "ws-exec-edge"
    oid = "11111111-1111-4111-8111-111111111111"
    rid = "run-exec-corrupt-01"
    base_order = {
        "id": "O-1", "time": 1_550_041_200_000, "instrument": "510300.SH", "side": "Buy", "type": "Market",
        "qty": 1000.0, "filled": 1000.0, "price": 3.0, "status": "Filled",
        "filledAt": 1_550_107_800_000.0, "reason": None,
    }
    materials = _seed_exec_run(tmp_path, rid, [{**base_order, **order_override}], declared_rows=declared_rows)
    ctx = _SingleRunCtx(ws, oid, rid, materials)

    pf = asyncio.run(preflight_history(ctx, ws, oid, rid))
    assert pf["verified"] is False
    assert pf["capability"] == "unsupported"
    assert pf["reason"] == expected_reason
    assert str(tmp_path) not in json.dumps(pf, ensure_ascii=False)

    store = Store(":memory:")
    store.migrate()
    with pytest.raises(DomainError) as exc:
        asyncio.run(import_history(ctx, store, ws, oid, rid))
    assert exc.value.code == "unsupported_run"
    assert exc.value.details["reason"] == expected_reason
    assert str(tmp_path) not in (exc.value.message + json.dumps(exc.value.details or {}))
    assert store.list_bindings(ws) == []
    assert store.query_history(ws) == []
    store.close()


def test_history_binding_id_is_deterministic_uuid5():
    first = history_binding_id("ws-a", "obj-1", "run-1")
    second = history_binding_id("ws-a", "obj-1", "run-1")
    other_ws = history_binding_id("ws-b", "obj-1", "run-1")
    assert first == second and first != other_ws
