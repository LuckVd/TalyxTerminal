"""Serial A-share daily update: no duplicate bars/actions fills, incremental actions window, script plan budget."""
from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from modules.market.backend.app import Market
from modules.market.backend.jobs import Job, Jobs
from modules.market.backend.sources.baostock import BaostockSource, day_ns
from modules.market.backend.sources.base import Target
from tests.fixtures.market.replay import ReplayEgress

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
        def __init__(self):
            self.calls = []

        async def fetch(self, instrument, kind, start, end, environment, *, include_previous_shares=False):
            self.calls.append((instrument["instrumentId"], kind["kind"], start, end))
            return 0

    market = SimpleNamespace(data=data, research=_Research())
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
    both = _job([_bars_item(), _actions_item()])
    asyncio.run(jobs.fill_item(both, both.record["items"][0]))
    assert data.fill_calls == 1 and data.actions_calls == 0  # bars item left actions to the explicit item
    asyncio.run(jobs.fill_item(both, both.record["items"][1]))
    assert data.fill_calls == 1 and data.actions_calls == 0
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
        assert request["data"] == [{"kind": "bars", "timeframe": "1d"}]  # bars job refreshes recent actions once
        assert request["start"] == "2026-12-02"
    for name, request in daily[:2]:
        assert request["index"] == {"symbol": name[6:15], "at": "2026-12-17"}  # current members at today's date
    assert daily[2][1]["symbols"] == ["510300.SH", "159915.SZ"]
    assert script.DAILY_DEADLINE <= 3600

    # Weekly/rebalance maintenance owns the full actions review + index shares backfill.
    maintenance = script.build_requests("maintenance", today)
    assert [name for name, _ in maintenance] == [
        "maintenance[000905.SH] actions",
        "maintenance[000300.SH] actions",
        "maintenance[000905.SH] shares",
        "maintenance[000300.SH] shares",
    ]
    assert [req["data"] for _, req in maintenance[:2]] == [[{"kind": "actions"}], [{"kind": "actions"}]]
    assert all(req["start"] == "2018-01-01" for _, req in maintenance[:2])
    assert all(req["data"] == [{"kind": "shares"}] and req["start"] == "2024-01-01" for _, req in maintenance[2:])
    assert all(req["index"]["at"] == "2026-12-17" for _, req in maintenance)

    weekly = script.build_requests("weekly", today)
    assert weekly[0][1]["data"] == [{"kind": "bars", "timeframe": "1d"}, {"kind": "actions"}]
    assert weekly[0][1]["start"] == "2018-01-01"

    # Theoretical normal incremental night (500 CSI500 + 300 CSI300 + 2 ETF, strictly serial at 30 RPM):
    # each instrument needs 1 bars page + 1 adjust-factor page => ~1604 requests ÷ 30 RPM ≈ 54 min <= 60 min.
    instruments = 500 + 300 + 2
    requests = instruments * 2
    theoretical_seconds = requests / 30 * 60
    assert theoretical_seconds <= 3600
    assert theoretical_seconds == 3208.0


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
