"""Archive core factor migration: dry-run, idempotent execution, Quant score_signal and recommendation reuse."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import io
from datetime import UTC, date
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from modules.market.backend import calendars
from modules.market.backend.store import SeriesKey
from modules.quant.backend.object_routes import Services, handle_actions
from modules.quant.backend.work_records import WorkRecords
from modules.recommendation.backend import desk as desk_module
from modules.recommendation.backend.desk import Desk
from modules.recommendation.backend.desk_store import DeskStore
from modules.recommendation.backend.providers.quant_signal import QuantSignalProvider
from tests.unit.recommendation_fakes import WORKSPACE, FakeClock
from tests.unit.test_quant_b3_ui_projections import _LocalCtx
from tests.unit.test_quant_freeze_repair import LocalMarket
from tests.unit.test_recommendation_forward import _calendar_sessions_for, _FakeForwardSource
from vocabulary.instruments import ohlcv_series

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT / "user" / "module-files" / "quant" / "archive-v0.3"
N_STOCKS = 8
SESSION_ISO = "2026-12-15"


def _load_script():
    path = ROOT / "scripts" / "migrate_archive_signals.py"
    spec = importlib.util.spec_from_file_location("migrate_archive_signals_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _UnifiedCtx(_LocalCtx):
    """Quant Services context that also routes quant.* public calls and Market public actions in-process."""

    def __init__(self, root: Path, local: LocalMarket, quant_dir: Path, workspace_id: str = WORKSPACE):
        super().__init__(root, workspace_id=workspace_id)
        self.data_dir = Path(quant_dir)
        self.user_dir = root / "user"
        self.handoff = root / "handoff"
        self.local_market = local
        self.market_calls: list[tuple[str, dict]] = []

    async def call(self, name, args, **kwargs):
        if name.startswith("quant."):
            method = name.split(".", 1)[1]
            return await self.handlers[method](args, None)
        if name.startswith("market."):
            self.market_calls.append((name, dict(args)))
            return await self.local_market.call(name, args)
        raise AssertionError(f"unexpected call {name}")


def _session_days() -> list[str]:
    rows = calendars.sessions("XSHG", date(2025, 1, 2), date(2027, 1, 15))["sessions"]
    return sorted(str(row["date"]) for row in rows)


def _seed_series(local: LocalMarket, inst, times: np.ndarray, closes: np.ndarray) -> None:
    series = ohlcv_series(inst, "1d", adjustment="raw")
    key = SeriesKey(inst.instrumentId, "ohlcv", "last", series.sessionScope, "1d")
    close_time = calendars.session_closes("XSHG", calendars.trading_day("XSHG", times))
    values = {field: np.asarray(closes, dtype=float) for field in ("open", "high", "low", "close")}
    local.market.store.write(
        key,
        {"time": np.asarray(times, dtype=np.int64), "close_time": close_time,
         **values, "volume": np.full(len(times), 1000.0)},
        fetched=[(int(times[0]), int(close_time[-1]))],
        source="baostock",
    )


def _seed_market(local: LocalMarket) -> tuple[list[tuple[object, str]], str]:
    days = _session_days()
    session_index = days.index(SESSION_ISO)
    seeded_days = days[: session_index + 1]
    times = calendars.local_midnight("XSHG", np.array(seeded_days, dtype="datetime64[D]"))
    listed_from = int(times[0])
    stocks = []
    for i in range(N_STOCKS):
        symbol = f"6000{i:02d}.SH"
        index = local.listing(
            10 + i, venueId="CN", symbol=symbol, displaySymbol=symbol,
            calendarId="XSHG", currency="CNY", listedFrom=str(listed_from),
        )
        stocks.append((index, symbol))
        base = 10.0 + i * 2.0
        drift = np.arange(len(times), dtype=float) * (0.01 + 0.002 * i)
        wave = np.sin(np.arange(len(times), dtype=float) / (5 + i)) * (0.15 + 0.05 * i)
        _seed_series(local, index, times, base + drift + wave)
        local.market.actions.write(
            index.instrumentId, [], start=int(times[0]),
            end=int(calendars.local_midnight("XSHG", np.asarray([np.datetime64(days[session_index + 1], "D")]))[0]),
            source="baostock", revision=1,
        )
        # Two cash dividends inside the trailing 12 months, each distinct across stocks so yields rank.
        for offset, fraction in ((220, 1.0), (60, 0.6)):
            ex_index = max(0, session_index - offset)
            ex_ns = int(calendars.local_midnight(
                "XSHG", np.asarray([np.datetime64(days[ex_index], "D")]))[0])
            amount = 0.2 + 0.03 * i
            local.market.actions.write(
                index.instrumentId,
                [
                    {"exDate": str(ex_ns), "kind": "cash_dividend", "ratio": None,
                     "amount": f"{amount * fraction:.6f}", "currency": "CNY",
                     "recordDate": str(ex_ns), "payDate": str(ex_ns), "knownAt": str(ex_ns)},
                    {"exDate": str(ex_ns), "kind": "factor", "ratio": "1",
                     "dividendFactor": "0.99", "basis": "source", "knownAt": str(ex_ns)},
                ],
                start=int(times[0]),
                end=int(calendars.local_midnight("XSHG", np.asarray([np.datetime64(days[session_index + 1], "D")]))[0]),
                source="baostock", revision=2 + offset,
            )
        local.market.research.documents["classification"].write(index.instrumentId, {
            "source": "baostock", "fetchedAt": int(times[-1]), "revision": 1,
            "rows": [{"scheme": "csrc", "level": "industry", "code": f"C{i % 3}",
                      "name": ("制造业", "金融业", "信息技术")[i % 3],
                      "from": None, "until": None, "knownAt": str(listed_from)}],
        })
        local.market.research.documents["shares"].write(index.instrumentId, {
            "source": "baostock", "fetchedAt": int(times[-1]), "revision": 1,
            "rows": [{"date": str(listed_from), "shares": str(1_000_000_000 + i * 100_000_000),
                      "kind": "outstanding", "knownAt": str(listed_from)}],
        })
    members = [{"code": symbol, "from": str(listed_from), "until": None, "knownAt": str(listed_from)}
               for _inst, symbol in stocks]
    for number, symbol in ((150, "000905.SH"), (151, "000300.SH")):
        idx = local.listing(
            number, venueId="CN", symbol=symbol, displaySymbol=symbol, assetClass="index",
            securityType="index", calendarId="XSHG", currency="CNY",
            listedFrom=str(listed_from), adjustmentEligible=False,
        )
        local.market.research.documents["members"].write(idx.instrumentId, {
            "source": "baostock", "fetchedAt": int(times[-1]), "revision": 1, "rows": members,
        })
    return stocks, days[session_index + 1]


def _archive_metadata_digest() -> str:
    digest = hashlib.sha256()
    for path in (
        ARCHIVE / "manifest.json",
        ARCHIVE / "formulas.json",
        *sorted((ARCHIVE / "library").glob("*/meta.json")),
        *sorted((ARCHIVE / "library").glob("*/frozen/source/factor.py")),
    ):
        digest.update(path.relative_to(ARCHIVE).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def test_migration_dry_run_is_read_only_and_execute_is_idempotent(tmp_path):
    script = _load_script()
    quant_dir = tmp_path / "quant-store"
    before = _archive_metadata_digest()
    dry = script.migrate(archive_dir=ARCHIVE, quant_data_dir=quant_dir, workspace_id=WORKSPACE, dry_run=True)
    assert dry["dryRun"] is True
    assert [item["action"] for item in dry["items"]] == ["create", "create", "create"]
    assert not quant_dir.exists()  # dry-run never touches the target store
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = script.main(["--dry-run", "--json", "--archive", str(ARCHIVE),
                            "--quant-data-dir", str(quant_dir), "--workspace-id", WORKSPACE])
    assert code == 0 and '"dryRun": true' in output.getvalue()
    assert not quant_dir.exists()

    first = script.migrate(archive_dir=ARCHIVE, quant_data_dir=quant_dir, workspace_id=WORKSPACE, dry_run=False)
    assert [item["action"] for item in first["items"]] == ["created", "created", "created"]
    assert all(item["version"] == 1 for item in first["items"])
    ids = [item["objectId"] for item in first["items"]]
    assert len(set(ids)) == 3
    second = script.migrate(archive_dir=ARCHIVE, quant_data_dir=quant_dir, workspace_id=WORKSPACE, dry_run=False)
    assert [item["action"] for item in second["items"]] == ["unchanged", "unchanged", "unchanged"]
    assert [item["objectId"] for item in second["items"]] == ids
    assert all(item["version"] == 1 for item in second["items"])
    dry_after = script.migrate(archive_dir=ARCHIVE, quant_data_dir=quant_dir, workspace_id=WORKSPACE, dry_run=True)
    assert [item["action"] for item in dry_after["items"]] == ["unchanged", "unchanged", "unchanged"]
    assert _archive_metadata_digest() == before  # archive stayed untouched


def test_migrated_signals_score_and_publish_through_recommendation(tmp_path):
    script = _load_script()
    quant_dir = tmp_path / "quant-store"
    migrated = script.migrate(archive_dir=ARCHIVE, quant_data_dir=quant_dir, workspace_id=WORKSPACE, dry_run=False)
    object_ids = {item["key"]: item["objectId"] for item in migrated["items"]}
    assert set(object_ids) == {"lowvol", "reversal", "dividend_yield"}

    local = LocalMarket(tmp_path / "market")
    stocks, _next_day = _seed_market(local)
    ctx = _UnifiedCtx(tmp_path / "ctx", local, quant_dir, workspace_id=WORKSPACE)
    records = WorkRecords(quant_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    try:
        async def score_all():
            results = {}
            for key, object_id in object_ids.items():
                ctx.market_calls.clear()
                result = await ctx.call("quant.score_signal", {
                    "objectId": object_id, "sessionDate": SESSION_ISO,
                })
                assert result["scoredCount"] == N_STOCKS, (key, result.get("rows"))
                assert result["universeCount"] == N_STOCKS
                assert all(row["eligible"] and row["score"] is not None for row in result["rows"])
                assert all(np.isfinite(row["score"]) for row in result["rows"])
                assert result["missingStocks"] == []
                reads = [(name, args) for name, args in ctx.market_calls
                         if name in {"market.read_series", "market.read_research"}]
                assert reads and all(args.get("fill") == "none" for _name, args in reads), key
                assert all(name != "market.fetch" for name, _args in ctx.market_calls)
                results[key] = result
            return results

        scores = asyncio.run(score_all())
        assert len({tuple(round(row["score"], 8) for row in result["rows"]) for result in scores.values()}) == 3

        # A code-mode migrated signal stores its adapted compute(data) source and reads it through Quant actions.
        async def read_code():
            return await ctx.call("quant.read_object", {"objectId": object_ids["dividend_yield"], "part": "code"})

        code_summary = asyncio.run(read_code())
        code_text = "".join(item["text"] for item in code_summary["files"] if item["file"] == "signal.py")
        assert "def compute(data)" in code_text and "corporate_actions" in code_text
        assert "/opt/pro/TalyxTerminal" not in code_text

        all_days = _session_days()
        sessions = _calendar_sessions_for(all_days)
        clock = FakeClock(int(datetime_from_iso(SESSION_ISO).timestamp() * 1000))
        store = DeskStore(tmp_path / "desk.sqlite3", now=clock)
        store.open_desk()
        source = _FakeForwardSource(sessions=sessions, downloads=[])
        provider = QuantSignalProvider(ctx, WORKSPACE)
        desk = Desk(None, store)
        desk.source = lambda _ws: source  # type: ignore[assignment]
        desk.quant_provider = lambda _ws: provider  # type: ignore[assignment]
        app = desk_module.routes(desk)
        client = TestClient(app)
        headers = {"x-talyx-workspace": WORKSPACE}
        try:
            listed = client.get("/quant/signals", headers=headers)
            assert listed.status_code == 200, listed.text
            listed_ids = {item["objectId"] for item in listed.json()["items"]}
            assert listed_ids == set(object_ids.values())

            for key, object_id in object_ids.items():
                created = client.post("/recipes/from-quant", headers=headers, json={
                    "quantObjectId": object_id, "name": f"迁移验证 {key}", "topN": 3, "direction": "desc",
                })
                assert created.status_code == 200, created.text
                recipe = created.json()
                rid, binding = recipe["recipeId"], recipe["bindingId"]
                assert recipe["sourceKind"] == "quant_signal"
                frozen = recipe["quant"]["frozenSpec"]
                if key == "dividend_yield":
                    assert frozen["codeSource"] and "def compute(data)" in frozen["codeSource"]
                else:
                    assert "TResample" in frozen["formula"]

                replay = client.post("/runs", headers=headers, json={
                    "recipeId": rid, "mode": "replay", "requestId": f"req-replay-{key}",
                    "sessionDate": SESSION_ISO,
                })
                assert replay.status_code == 200, replay.text
                claimed = store.claim()
                assert claimed is not None
                asyncio.run(desk.execute(*claimed))
                job = store.job(WORKSPACE, claimed[1]["id"])
                assert job["state"] == "succeeded", (key, job)
                snap = store.get_snapshot(WORKSPACE, job["result"]["snapshotId"])
                assert snap["payload"]["sessionDate"] == SESSION_ISO
                assert [row["rank"] for row in snap["payload"]["targets"]] == [1, 2, 3]
                assert snap["payload"]["tentative"] is False
                assert all(row["matchScore"] is not None for row in snap["payload"]["targets"])

                enabled = client.post(f"/bindings/{binding}/enable", headers=headers, json={"revision": 1})
                assert enabled.status_code == 200, enabled.text
                forward = client.post("/runs", headers=headers, json={
                    "recipeId": rid, "mode": "forward", "requestId": f"req-forward-{key}",
                    "sessionDate": SESSION_ISO,
                })
                assert forward.status_code == 200, forward.text
                claimed = store.claim()
                assert claimed is not None
                asyncio.run(desk.execute(*claimed))
                fjob = store.job(WORKSPACE, claimed[1]["id"])
                assert fjob["state"] == "succeeded", (key, fjob)
                assert fjob["result"]["tentative"] is False
                fsnap = store.get_snapshot(WORKSPACE, fjob["result"]["snapshotId"])
                assert len(fsnap["payload"]["targets"]) == 3
                assert fsnap["payload"]["outcome"] == "selected"
        finally:
            store.close()
    finally:
        asyncio.run(services.close())
        records.close()
        asyncio.run(local.market.close())


def datetime_from_iso(text: str):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromisoformat(text + "T15:30:00").replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(UTC)
