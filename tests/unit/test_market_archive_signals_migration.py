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
from modules.market.backend.common import DAY_NS
from modules.market.backend.sources.baostock import BaostockSource, day_ns
from modules.market.backend.sources.base import Target
from modules.market.backend.store import SeriesKey
from modules.quant.backend.object_routes import Services, handle_actions
from modules.quant.backend.work_records import WorkRecords
from modules.recommendation.backend import desk as desk_module
from modules.recommendation.backend.desk import Desk
from modules.recommendation.backend.desk_store import DeskStore
from modules.recommendation.backend.providers.market_watch import MarketWatchSource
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


def _seed_series(local: LocalMarket, inst, times: np.ndarray, closes: np.ndarray,
                 fetched_until: int | None = None) -> None:
    series = ohlcv_series(inst, "1d", adjustment="raw")
    key = SeriesKey(inst.instrumentId, "ohlcv", "last", series.sessionScope, "1d")
    close_time = calendars.session_closes("XSHG", calendars.trading_day("XSHG", times))
    values = {field: np.asarray(closes, dtype=float) for field in ("open", "high", "low", "close")}
    local.market.store.write(
        key,
        {"time": np.asarray(times, dtype=np.int64), "close_time": close_time,
         **values, "volume": np.full(len(times), 1000.0)},
        fetched=[(int(times[0]), int(fetched_until if fetched_until is not None else close_time[-1]))],
        source="baostock",
    )


def _seed_market(local: LocalMarket, *, suspend_index: int | None = None) -> tuple[list[tuple[object, str]], str]:
    days = _session_days()
    session_index = days.index(SESSION_ISO)
    seeded_days = days[: session_index + 1]
    times = calendars.local_midnight("XSHG", np.array(seeded_days, dtype="datetime64[D]"))
    session_close = int(calendars.session_closes(
        "XSHG", calendars.trading_day("XSHG", np.array([np.datetime64(SESSION_ISO, "D")])))[0])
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
        closes = base + drift + wave
        if i == suspend_index:
            # Missing bar on the session day; the fetch span still covers it (Baostock returned tradestatus=0).
            _seed_series(local, index, times[:-1], closes[:-1], fetched_until=session_close)
        else:
            _seed_series(local, index, times, closes)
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
    assert script._default_user_dir(ROOT / "data/store/modules/quant") == ROOT / "user/module-files/quant"
    quant_dir = tmp_path / "quant-store"
    assert script._default_user_dir(quant_dir) == tmp_path / "user"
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


class _HybridForwardSource(_FakeForwardSource):
    """Fake forward receipts/calendar plus the real MarketWatchSource suspension reader."""

    def __init__(self, *, suspension_reader: MarketWatchSource, **kwargs):
        super().__init__(**kwargs)
        self._suspension_reader = suspension_reader

    async def collect_suspensions(self, instrument_ids, day_iso, cutoff_iso):
        return await self._suspension_reader.collect_suspensions(instrument_ids, day_iso, cutoff_iso)


def test_migrated_quant_signal_reclassifies_trusted_baostock_suspension_in_replay_and_forward(tmp_path):
    script = _load_script()
    quant_dir = tmp_path / "quant-store"
    migrated = script.migrate(archive_dir=ARCHIVE, quant_data_dir=quant_dir, workspace_id=WORKSPACE, dry_run=False)
    lowvol_id = next(item["objectId"] for item in migrated["items"] if item["key"] == "lowvol")
    local = LocalMarket(tmp_path / "market")
    stocks, _next_day = _seed_market(local, suspend_index=0)
    suspended_inst, suspended_symbol = stocks[0]
    ctx = _UnifiedCtx(tmp_path / "ctx", local, quant_dir, workspace_id=WORKSPACE)
    records = WorkRecords(quant_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    try:
        # Baostock explicitly reports tradestatus="0" for the suspended constituent on the session date.
        baostock = BaostockSource(local.market)

        async def suspended_query(name, *args):
            assert name == "query_history_k_data_plus"
            return (
                ["date", "open", "high", "low", "close", "volume", "amount", "tradestatus"],
                [[SESSION_ISO, "", "", "", "", "0", "", "0"]],
            )

        baostock.client.query = suspended_query  # type: ignore[method-assign]
        suspended_record = local.market.identity.record(suspended_inst.instrumentId)
        asyncio.run(baostock.history(
            "baostock", Target(suspended_record, []), "bars", "1d", "last",
            day_ns(SESSION_ISO), day_ns(SESSION_ISO) + DAY_NS,
        ))
        assert local.market.research.stored(suspended_inst.instrumentId, "suspensions") is not None

        score = asyncio.run(ctx.call("quant.score_signal", {"objectId": lowvol_id, "sessionDate": SESSION_ISO}))
        assert [item["symbol"] for item in score["missingStocks"]] == [suspended_symbol]
        assert "bars" in score["missingStocks"][0]["fields"]
        assert score["scoredCount"] == N_STOCKS - 1

        all_days = _session_days()
        clock = FakeClock(int(datetime_from_iso(SESSION_ISO).timestamp() * 1000))
        store = DeskStore(tmp_path / "desk.sqlite3", now=clock)
        store.open_desk()
        suspension_reader = MarketWatchSource(ctx, workspace=WORKSPACE)
        source = _HybridForwardSource(suspension_reader=suspension_reader,
                                      sessions=_calendar_sessions_for(all_days), downloads=[])
        provider = QuantSignalProvider(ctx, WORKSPACE)
        desk = Desk(None, store)
        desk.source = lambda _ws: source  # type: ignore[assignment]
        desk.quant_provider = lambda _ws: provider  # type: ignore[assignment]
        app = desk_module.routes(desk)
        client = TestClient(app)
        headers = {"x-talyx-workspace": WORKSPACE}
        try:
            created = client.post("/recipes/from-quant", headers=headers, json={
                "quantObjectId": lowvol_id, "name": "停牌验证 中证500低波动", "topN": 3, "direction": "desc",
            })
            assert created.status_code == 200, created.text
            recipe = created.json()
            rid, binding = recipe["recipeId"], recipe["bindingId"]

            preview = client.post("/recipes/preview", headers=headers, json={
                "quantObjectId": lowvol_id, "name": "停牌预览 中证500低波动",
                "topN": 3, "direction": "desc", "sessionDate": SESSION_ISO,
            })
            assert preview.status_code == 200, preview.text
            preview_body = preview.json()
            assert preview_body["status"] == "ready", preview_body
            assert preview_body["tentative"] is False and preview_body["missingStocks"] == []
            preview_exclusions = {item["symbol"]: item for item in preview_body["payload"]["exclusions"]}
            assert preview_exclusions[suspended_symbol]["coverageClass"] == "confirmed_suspended"

            replay = client.post("/runs", headers=headers, json={
                "recipeId": rid, "mode": "replay", "requestId": "req-replay-suspended",
                "sessionDate": SESSION_ISO,
            })
            assert replay.status_code == 200, replay.text
            claimed = store.claim()
            assert claimed is not None
            asyncio.run(desk.execute(*claimed))
            replay_job = store.job(WORKSPACE, claimed[1]["id"])
            assert replay_job["state"] == "succeeded", replay_job
            replay_snap = store.get_snapshot(WORKSPACE, replay_job["result"]["snapshotId"])
            replay_payload = replay_snap["payload"]
            assert replay_payload["tentative"] is False
            assert replay_payload["outcome"] == "selected"
            assert replay_payload["completeCount"] == N_STOCKS
            assert len(replay_payload["targets"]) == 3
            replay_exclusions = {item["symbol"]: item for item in replay_payload["exclusions"]}
            assert replay_exclusions[suspended_symbol]["coverageClass"] == "confirmed_suspended"
            assert replay_exclusions[suspended_symbol]["exclusionCode"] == "confirmed_suspended"
            assert replay_payload["dataQuality"]["unknownMissingCount"] == 0
            assert replay_payload["dataQuality"]["coverageByClass"]["confirmed_suspended"] == 1
            assert replay_payload["dataQuality"]["missingStocks"] == []

            enabled = client.post(f"/bindings/{binding}/enable", headers=headers, json={"revision": 1})
            assert enabled.status_code == 200, enabled.text
            forward = client.post("/runs", headers=headers, json={
                "recipeId": rid, "mode": "forward", "requestId": "req-forward-suspended",
                "sessionDate": SESSION_ISO,
            })
            assert forward.status_code == 200, forward.text
            claimed = store.claim()
            assert claimed is not None
            asyncio.run(desk.execute(*claimed))
            forward_job = store.job(WORKSPACE, claimed[1]["id"])
            assert forward_job["state"] == "succeeded", forward_job
            assert forward_job["result"]["tentative"] is False
            forward_snap = store.get_snapshot(WORKSPACE, forward_job["result"]["snapshotId"])
            forward_payload = forward_snap["payload"]
            assert forward_payload["tentative"] is False and forward_payload["outcome"] == "selected"
            assert forward_payload["completeCount"] == N_STOCKS
            forward_exclusions = {item["symbol"]: item for item in forward_payload["exclusions"]}
            assert forward_exclusions[suspended_symbol]["coverageClass"] == "confirmed_suspended"
            assert forward_payload["dataQuality"]["missingStocks"] == []
            assert forward_payload["dataQuality"]["unknownMissingCount"] == 0
            assert store.get_backfill(WORKSPACE, binding, 1, SESSION_ISO) is None
        finally:
            store.close()
    finally:
        asyncio.run(services.close())
        records.close()
        asyncio.run(local.market.close())


def test_quant_evaluate_suspension_evidence_is_trusted_and_never_guessed():
    from modules.recommendation.backend.providers.quant_signal import (
        build_quant_recipe,
        collect_quant_suspension_evidence,
        quant_evaluate,
    )

    info = {
        "objectId": "sig_susp_unit", "name": "Suspended unit", "mode": "formula", "version": 1,
        "projectDigest": "a" * 64, "formula": "CSRank($close)", "codeSource": None,
        "entry": "signal.py", "settingsDigest": "b" * 64,
        "settings": {
            "mode": "formula", "formula": "CSRank($close)",
            "data": {"symbols": ["600000.SH", "600001.SH", "600002.SH"]},
            "run": {"filters": {"halted": True, "newListingDays": 60}}, "params": {},
        },
    }
    recipe = build_quant_recipe(info, name="Suspended unit", top_n=2, direction="desc")
    rows = [
        {"instrumentId": "vi2_a", "symbol": "600000.SH", "name": "A", "rawScore": 2.0, "score": 2.0,
         "eligible": True, "exclusionCode": None, "exclusionReason": None},
        {"instrumentId": "vi2_b", "symbol": "600001.SH", "name": "B", "rawScore": 1.0, "score": 1.0,
         "eligible": True, "exclusionCode": None, "exclusionReason": None},
        {"instrumentId": "vi2_c", "symbol": "600002.SH", "name": "C", "rawScore": None, "score": None,
         "eligible": False, "exclusionCode": "missing_bar_on_session", "exclusionReason": "No local bar."},
    ]
    score = {
        "objectId": "sig_susp_unit", "sessionDate": "2026-12-15",
        "dataCutoffAt": "2026-12-15T15:00:00+08:00", "calendarId": "XSHG",
        "timezone": "Asia/Shanghai", "universeCount": 200, "rows": rows,
        "missingStocks": [{"instrumentId": "vi2_c", "symbol": "600002.SH", "name": "C",
                           "fields": ["bars"], "coverageClass": "unknown_missing"}],
        "inputDigest": "in", "version": 1, "projectDigest": "a" * 64, "mode": "formula",
    }
    trusted = {"suspended": True, "evidence": {
        "source": "baostock", "from": "2026-12-15", "to": "2026-12-15",
        "receipt": {"sourceId": "baostock", "revision": 1, "fetchedAt": "2026-12-15T10:00:00Z"},
    }}
    untrusted = {"suspended": True, "evidence": {
        "source": "absence_guess", "from": "2026-12-15", "to": "2026-12-15", "receipt": "fake",
    }}
    other_day = {"suspended": True, "evidence": {
        "source": "baostock", "from": "2026-12-14", "to": "2026-12-14",
        "receipt": {"sourceId": "baostock", "revision": 1, "fetchedAt": "2026-12-14T10:00:00Z"},
    }}

    _bundle, verdict, comp = quant_evaluate(recipe, score, allow_tentative=False)
    assert verdict.ready is False and comp is None
    assert verdict.unknown_missing_count == 1 and len(verdict.missing_stocks) == 1
    _bundle, tentative_verdict, tentative_comp = quant_evaluate(recipe, score, allow_tentative=True)
    assert tentative_verdict.tentative is True and tentative_comp is not None
    assert len(tentative_verdict.missing_stocks) == 1

    for evidence in (untrusted, other_day):
        _bundle, rejected, rejected_comp = quant_evaluate(
            recipe, score, allow_tentative=False, suspension_evidence={"vi2_c": evidence},
        )
        assert rejected.ready is False and rejected_comp is None
        assert rejected.unknown_missing_count == 1
        assert rejected.coverage_summary["confirmed_suspended"] == 0

    _bundle, verdict_ok, comp_ok = quant_evaluate(
        recipe, score, allow_tentative=False, suspension_evidence={"vi2_c": trusted},
    )
    assert verdict_ok.ready is True and verdict_ok.tentative is False and comp_ok is not None
    assert verdict_ok.missing_stocks == () and verdict_ok.unknown_missing_count == 0
    assert verdict_ok.coverage_summary["confirmed_suspended"] == 1
    assert [record.coverage_class.value for record in verdict_ok.records if record.instrument_id == "vi2_c"] == [
        "confirmed_suspended"
    ]
    assert {item["symbol"]: item["coverageClass"] for item in comp_ok.exclusions} == {
        "600002.SH": "confirmed_suspended"
    }

    class _BrokenSource:
        workspace = WORKSPACE

        async def collect_suspensions(self, *_args):
            raise RuntimeError("suspension read unavailable")

    assert asyncio.run(collect_quant_suspension_evidence(_BrokenSource(), recipe, score,
                                                        date(2026, 12, 15))) == {}
    # A source without the capability (older/fake sources) also yields no guessed suspension evidence.
    assert asyncio.run(collect_quant_suspension_evidence(object(), recipe, score, date(2026, 12, 15))) == {}
