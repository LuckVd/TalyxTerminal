"""Serial A-share daily update: no duplicate bars/actions fills, incremental actions window, script plan budget."""
from __future__ import annotations

import asyncio
import importlib.util
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from modules.market.backend.app import Market
from modules.market.backend.jobs import Job, Jobs
from modules.market.backend.sources.baostock import BaostockSource, day_ns
from modules.market.backend.sources.base import Target
from modules.recommendation.backend.forward import forward_ready
from tests.fixtures.market.replay import ReplayEgress
from tests.unit.test_recommendation_forward import (
    _calendar_sessions_for,
    _FakeForwardSource,
    _sh_ns,
)

ROOT = Path(__file__).resolve().parents[2]


def _load_script():
    path = ROOT / "scripts" / "market_daily_update.py"
    spec = importlib.util.spec_from_file_location("market_daily_update_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _job(items: list[dict]) -> Job:
    return Job({
        "jobId": "job_test", "key": "k", "request": {}, "createdAt": 1, "workspaceId": "ws",
        "state": "running", "start": None, "end": None, "environment": "production", "items": items,
        "waitingFor": None, "waitingUntil": None, "interruption": None,
    })


def _bars_item() -> dict:
    instrument = {"instrumentId": "vi2_inst", "symbol": "600000.SH", "identityVersion": 2}
    return {"id": "bars", "target": "600000.SH", "instrument": instrument,
            "kind": {"kind": "bars", "timeframe": "1d"}, "name": "bars:1d", "state": "pending",
            "rows": 0, "bytes": 0, "problem": None}


def _actions_item() -> dict:
    instrument = {"instrumentId": "vi2_inst", "symbol": "600000.SH", "identityVersion": 2}
    return {"id": "actions", "target": "600000.SH", "instrument": instrument,
            "kind": {"kind": "actions"}, "name": "actions", "state": "pending",
            "rows": 0, "bytes": 0, "problem": None}


class _FakeData:
    def __init__(self):
        self.fill_calls = 0
        self.actions_calls = 0
        self.store = SimpleNamespace(pointer=lambda _key: None)

    async def fill(self, plan, start, end, **kwargs):
        self.fill_calls += 1
        return SimpleNamespace(state="not_needed", problem=None, requests=0)

    async def fill_actions(self, plan, start, end, limit, environment):
        self.actions_calls += 1


def test_jobs_fill_item_skips_implicit_actions_when_explicit_actions_item_exists():
    data = _FakeData()

    class _Research:
        def __init__(self, fake_data):
            self.data = fake_data
            self.calls = []

        async def fetch(self, instrument, kind, start, end, environment, *, include_previous_shares=False):
            self.calls.append((instrument["instrumentId"], kind["kind"], start, end))
            if kind["kind"] == "actions":
                await self.data.fill_actions(None, start, end, None, environment)
            return 0

    market = SimpleNamespace(data=data, research=_Research(data))
    jobs = object.__new__(Jobs)
    jobs.market = market
    jobs._record_rate = lambda *_args: None
    jobs.plan = lambda _job, _item: SimpleNamespace(key=SimpleNamespace(), source_id="baostock",
                                                    instrument=_item["instrument"],
                                                    series=SimpleNamespace(adjustment="split_dividend"))
    jobs.window = lambda _job, _plan: (10, 20)

    bars_only = _job([_bars_item()])
    asyncio.run(jobs.fill_item(bars_only, bars_only.record["items"][0]))
    assert data.fill_calls == 1 and data.actions_calls == 1
    assert market.research.calls == []

    data = _FakeData()
    market.data = data
    market.research = _Research(data)
    both = _job([_bars_item(), _actions_item()])
    asyncio.run(jobs.fill_item(both, both.record["items"][0]))
    assert data.fill_calls == 1 and data.actions_calls == 0  # bars item left actions to the explicit item
    asyncio.run(jobs.fill_item(both, both.record["items"][1]))
    assert data.fill_calls == 1 and data.actions_calls == 1  # one bars fill + one explicit actions fill, zero duplicates
    assert market.research.calls == [("vi2_inst", "actions", None, None)]


def test_baostock_actions_incremental_query_starts_from_last_stored_factor(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[], egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            source = BaostockSource(market)
            calls: list[tuple[str, tuple]] = []

            async def query(name, *args):
                calls.append((name, args))
                if name == "query_adjust_factor":
                    return (
                        ["code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"],
                        [
                            ["sh.600000", "2026-06-01", "0.9", "2.0", "2.0"],
                            ["sh.600000", "2026-12-15", "0.9", "2.5", "2.5"],
                        ],
                    )
                if name == "query_dividend_data":
                    return (
                        ["code", "dividPreNoticeDate", "dividAgmPumDate", "dividPlanAnnounceDate",
                         "dividPlanDate", "dividRegistDate", "dividOperateDate", "dividPayDate",
                         "dividStockMarketDate", "dividCashPsBeforeTax", "dividCashPsAfterTax",
                         "dividStocksPs", "dividCashStock", "dividReserveToStockPs"],
                        [],
                    )
                raise AssertionError(name)

            source.client.query = query  # type: ignore[method-assign]
            iid = market.identity.upsert_listings(
                "CN", [{"code": "600000.SH", "name": "浦发银行", "assetClass": "equity", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            record = market.identity.record(iid)
            prior_day = day_ns("2026-06-01")
            market.actions.write(
                iid,
                [{"exDate": str(prior_day), "kind": "factor", "ratio": "1",
                  "dividendFactor": "0.99", "basis": "source", "knownAt": str(prior_day)}],
                start=day_ns("2020-01-01"), end=day_ns("2026-06-02"), source="baostock", revision=1,
            )
            start = day_ns("2026-12-15")
            end = day_ns("2026-12-16")
            history = await source.history("baostock", Target(record, []), "actions", None, "last", start, end)
            adjust = [args for name, args in calls if name == "query_adjust_factor"]
            assert len(adjust) == 1
            assert adjust[0][0] == "sh.600000"
            assert adjust[0][1] == "2026-06-01"  # last stored factor before the gap seeds the chain, not 1990
            assert adjust[0][2] == "2026-12-16"  # query end is bounded to the requested span, not always today
            dividends = [args for name, args in calls if name == "query_dividend_data"]
            assert dividends and all(args[1] == "2026" for args in dividends)
            rows = history.extra["actions"]
            factor_rows = [row for row in rows if row["kind"] == "factor"]
            assert [row["exDate"] for row in factor_rows] == [str(start)]
            assert factor_rows[0]["dividendFactor"] == "0.8"  # 2.0 / 2.5 from the prior stored cumulative factor

            # No stored prior event: a first fetch queries the whole history and seeds the multiplier from scratch.
            calls.clear()

            async def empty_adjust(name, *args):
                calls.append((name, args))
                if name == "query_adjust_factor":
                    return ["code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"], [
                        ["sh.600001", "2026-12-15", "0.9", "2.0", "2.0"],
                        ["sh.600001", "2026-12-16", "0.9", "2.5", "2.5"],
                    ]
                if name == "query_dividend_data":
                    return (
                        ["code", "dividPreNoticeDate", "dividAgmPumDate", "dividPlanAnnounceDate",
                         "dividPlanDate", "dividRegistDate", "dividOperateDate", "dividPayDate",
                         "dividStockMarketDate", "dividCashPsBeforeTax", "dividCashPsAfterTax",
                         "dividStocksPs", "dividCashStock", "dividReserveToStockPs"],
                        [],
                    )
                raise AssertionError(name)

            source.client.query = empty_adjust  # type: ignore[method-assign]
            iid2 = market.identity.upsert_listings(
                "CN", [{"code": "600001.SH", "name": "邯郸钢铁", "assetClass": "equity", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            record2 = market.identity.record(iid2)
            await source.history("baostock", Target(record2, []), "actions", None, "last", start, end)
            first_adjust = [args for name, args in calls if name == "query_adjust_factor"]
            assert first_adjust[0][1] == "1990-01-01"

            # Stored actions from another source never seed this source's incremental query.
            seed = [{"exDate": str(prior_day), "kind": "factor", "ratio": "1",
                     "dividendFactor": "0.99", "basis": "source", "knownAt": str(prior_day)}]
            market.actions.write(iid2, seed, start=day_ns("2020-01-01"), end=day_ns("2026-06-02"),
                                 source="tushare", revision=2)
            calls.clear()
            await source.history("baostock", Target(record2, []), "actions", None, "last", start, end)
            other_source_adjust = [args for name, args in calls if name == "query_adjust_factor"]
            assert len(other_source_adjust) == 1 and other_source_adjust[0][1] == "1990-01-01"

            # A non-1990 incremental query that omits the seed row must automatically fall back to a full query.
            iid3 = market.identity.upsert_listings(
                "CN", [{"code": "600002.SH", "name": "白云机场", "assetClass": "equity", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            record3 = market.identity.record(iid3)
            market.actions.write(iid3, seed, start=day_ns("2020-01-01"), end=day_ns("2026-06-02"),
                                 source="baostock", revision=1)
            calls.clear()
            fallback_calls: list[tuple] = []

            async def fallback_query(name, *args):
                calls.append((name, args))
                if name == "query_adjust_factor":
                    fallback_calls.append(args)
                    if len(fallback_calls) == 1:
                        return (
                            ["code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"],
                            [["sh.600002", "2026-12-15", "0.9", "2.5", "2.5"]],
                        )
                    return (
                        ["code", "dividOperateDate", "foreAdjustFactor", "backAdjustFactor", "adjustFactor"],
                        [
                            ["sh.600002", "2026-06-01", "0.9", "2.0", "2.0"],
                            ["sh.600002", "2026-12-15", "0.9", "2.5", "2.5"],
                        ],
                    )
                if name == "query_dividend_data":
                    return (
                        ["code", "dividPreNoticeDate", "dividAgmPumDate", "dividPlanAnnounceDate",
                         "dividPlanDate", "dividRegistDate", "dividOperateDate", "dividPayDate",
                         "dividStockMarketDate", "dividCashPsBeforeTax", "dividCashPsAfterTax",
                         "dividStocksPs", "dividCashStock", "dividReserveToStockPs"],
                        [],
                    )
                raise AssertionError(name)

            source.client.query = fallback_query  # type: ignore[method-assign]
            history3 = await source.history("baostock", Target(record3, []), "actions", None, "last", start, end)
            assert [args[1] for args in fallback_calls] == ["2026-06-01", "1990-01-01"]
            factor3 = [row for row in history3.extra["actions"] if row["kind"] == "factor"]
            assert [row["exDate"] for row in factor3] == [str(start)]
            assert factor3[0]["dividendFactor"] == "0.8"
        finally:
            await market.close()

    asyncio.run(scenario())


def test_market_daily_update_script_daily_is_serial_incremental_and_bounded():
    script = _load_script()
    today = datetime(2026, 12, 17, 18, 30, tzinfo=script.TZ)
    daily = script.build_requests("daily", today)
    assert [name for name, _ in daily] == [
        "daily[000905.SH] members",
        "daily[000300.SH] members",
        "daily[510300.SH+159915.SZ] symbols",
    ]
    for _, request in daily:
        assert request["data"] == script.DATA == [{"kind": "bars", "timeframe": "1d"}, {"kind": "actions"}]
        assert request["start"] == "2026-12-02"
    assert daily[0][1]["index"] == {"symbol": "000905.SH", "at": "2026-12-17"}
    assert daily[1][1]["index"] == {"symbol": "000300.SH", "at": "2026-12-17"}
    assert daily[2][1]["symbols"] == ["510300.SH", "159915.SZ"]
    assert script.DAILY_DEADLINE == 10 * 3600
    assert script.MAINTENANCE_DEADLINE == 14 * 3600

    # Weekly/rebalance maintenance owns the full actions review + index shares backfill for both active pools.
    maintenance = script.build_requests("maintenance", today)
    assert [name for name, _ in maintenance] == [
        "maintenance[000905.SH] actions",
        "maintenance[000300.SH] actions",
        "maintenance[000905.SH] shares",
        "maintenance[000300.SH] shares",
    ]
    assert maintenance[0][1]["data"] == [{"kind": "actions"}] and maintenance[0][1]["start"] == "2018-01-01"
    assert maintenance[2][1]["data"] == [{"kind": "shares"}] and maintenance[2][1]["start"] == "2024-01-01"
    assert all(req["index"]["at"] == "2026-12-17" for _, req in maintenance)

    weekly = script.build_requests("weekly", today)
    assert weekly[0][1]["data"] == [{"kind": "bars", "timeframe": "1d"}, {"kind": "actions"}]
    assert weekly[0][1]["start"] == "2018-01-01"


def test_market_daily_update_tail_retry_recovers_transient_failures(monkeypatch):
    script = _load_script()
    monkeypatch.setattr(script, "log", lambda _message: None)
    monkeypatch.setattr(script, "TAIL_RETRY_WAIT_SECONDS", 0)
    calls: list[tuple[str, dict]] = []

    async def fake_call(_session, tool, args):
        calls.append((tool, args))
        if tool == "market_fetch":
            return {"taskId": f"t_{len(calls)}"}
        if tool == "platform_tasks_get":
            if len([c for c in calls if c[0] == "market_fetch"]) == 1:
                return {
                    "state": "completed",
                    "result": {
                        "jobId": "job_main",
                        "instruments": 500,
                        "completed": 498,
                        "failureCount": 3,
                        "failureCounts": {"source_unavailable": 3},
                        "failures": [
                            {"target": "000155.SZ", "kind": "bars:1d", "problem": {"code": "source_unavailable"}},
                            {"target": "000155.SZ", "kind": "actions", "problem": {"code": "source_unavailable"}},
                            {"target": "000400.SZ", "kind": "bars:1d", "problem": {"code": "source_unavailable"}},
                        ],
                        "rows": 1000,
                    },
                }
            return {
                "state": "completed",
                "result": {"jobId": "job_retry", "instruments": 2, "completed": 2, "failureCount": 0, "rows": 20},
            }
        raise AssertionError(tool)

    monkeypatch.setattr(script, "run_call", fake_call)
    state: dict = {}
    ok = asyncio.run(script.fetch_and_wait(
        None, "daily[000905.SH] members",
        {"index": {"symbol": "000905.SH", "at": "2026-12-18"}, "data": script.DATA, "start": "2026-12-03"},
        3600, state,
    ))
    assert ok is True
    fetch_reqs = [args for tool, args in calls if tool == "market_fetch"]
    assert len(fetch_reqs) == 2
    assert fetch_reqs[1]["symbols"] == ["000155.SZ", "000400.SZ"]
    assert state["stats"]["failures"] == 0
    assert state["stats"]["tailRecovered"] == 2


def test_market_daily_update_run_batch_is_strictly_serial(monkeypatch):
    script = _load_script()
    monkeypatch.setattr(script, "log", lambda _message: None)
    active = 0
    peak = 0
    calls: list[str] = []

    async def fake_fetch(_session, name, _request, _deadline, state=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append(name)
        await asyncio.sleep(0.005)
        active -= 1
        return True

    monkeypatch.setattr(script, "fetch_and_wait", fake_fetch)
    ok = asyncio.run(script.run_batch(None, [(f"step-{i}", {}) for i in range(4)], 10))
    assert ok is True
    assert peak == 1  # zero overlap: Baostock is strictly serial
    assert calls == ["step-0", "step-1", "step-2", "step-3"]


def test_market_daily_update_daily_receipt_is_accepted_by_forward_ready():
    script = _load_script()
    today = datetime(2026, 12, 17, 18, 30, tzinfo=script.TZ)
    daily = script.build_requests("daily", today)
    name, request = daily[0]
    assert name == "daily[000905.SH] members"
    session = date(2026, 12, 17)
    target = {
        "index": {"symbol": request["index"]["symbol"], "venueId": "CN"},
        "membersFrom": str(_sh_ns(2026, 12, 17, 0, 0, 0)),
        "membersUntil": str(_sh_ns(2026, 12, 18, 0, 0, 0)),
    }
    job = {
        "jobId": "job_daily_completed",
        "state": "completed",
        "createdAt": str(_sh_ns(2026, 12, 17, 20, 0, 0)),
        "request": {"targets": [target], "kinds": request["data"], "start": request["start"],
                    "environment": "production"},
        "done": 500, "total": 500, "failed": 0, "rows": 1000, "bytes": 1000,
        "interruption": None, "waitingFor": None,
    }
    source = _FakeForwardSource(sessions=_calendar_sessions_for(["2026-12-17"]), downloads=[job])
    ready = asyncio.run(forward_ready(source, "lowvol-daily-v1", session_date=session))
    assert ready["status"] == "ready", ready
    assert ready["receipt"]["kinds"] == ["actions", "bars:1d"]
    assert ready["receipt"]["jobId"] == "job_daily_completed"
