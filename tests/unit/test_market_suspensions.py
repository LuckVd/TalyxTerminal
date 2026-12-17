"""Baostock tradestatus=0 -> Market suspension evidence -> recommendation MarketWatchSource -> watch_engine.

Synthetic in-process Market/Recommendation fixtures only: no network, no production data, no Baostock session.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import date

import numpy as np

from modules.market.backend import calendars, public_inputs, public_results
from modules.market.backend import models as market_models
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, now_ns
from modules.market.backend.sources.baostock import day_ns
from modules.market.backend.sources.base import Target
from modules.market.backend.store import SeriesKey
from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    LongOnlyEqualBudget,
    SignalPin,
)
from modules.recommendation.backend.providers.market_watch import MarketWatchSource
from modules.recommendation.backend.recipes import LOWVOL_DAILY_V1
from modules.recommendation.backend.store import Store
from modules.recommendation.backend.watch import run_watch_day
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series

WORKSPACE = "ws-suspension-e2e"
N_STOCKS = 25


class _MarketCtx:
    """In-process ctx exposing validated public Market actions to MarketWatchSource's generated client."""

    def __init__(self, market: Market, workspace: str = WORKSPACE):
        self.market = market
        self.workspace = workspace
        self.calls: list[tuple[str, dict]] = []
        self.actions = {
            "market.instruments.get": (public_inputs.Get, market.public.get, public_results.Matches),
            "market.read_series": (public_inputs.ReadSeries, market.public.series, market_models.DataReadOutput),
            "market.read_research": (public_inputs.Research, market.public.research, public_results.Research),
            "market.calendar.sessions": (public_inputs.Sessions, market.public.sessions, public_results.Sessions),
        }

    async def call(self, name, args, workspace=None):
        self.calls.append((name, dict(args)))
        if name == "market.downloads":
            return {"jobs": [], "nextCursor": None}
        request, handler, response = self.actions[name]
        data = await handler(request.model_validate(args).model_dump(mode="json", exclude_unset=True))
        return json.loads(response.model_validate(data).model_dump_json(exclude_unset=True))


def _listing(market: Market, number: int, symbol: str, listed_from: int, **overrides) -> MarketInstrument:
    inst = MarketInstrument(**{
        "instrumentId": f"vi2_{number:032x}", "identityVersion": 2, "venueId": "CN",
        "symbol": symbol, "displaySymbol": symbol, "assetClass": "equity", "marketType": "spot",
        "calendarId": "XSHG", "currency": "CNY", "listedFrom": str(listed_from),
        "adjustmentEligible": True, **overrides,
    })
    market.identity.adopt(inst.to_dict())
    return inst


def _seed_bars(market: Market, inst: MarketInstrument, times: np.ndarray, closes: np.ndarray,
               fetched_until: int) -> None:
    series = ohlcv_series(inst, "1d", adjustment="raw")
    key = SeriesKey(inst.instrumentId, "ohlcv", "last", series.sessionScope, "1d")
    days = calendars.trading_day("XSHG", times)
    close_time = calendars.session_closes("XSHG", days)
    values = {field: np.asarray(closes, dtype=float) for field in ("open", "high", "low", "close")}
    market.store.write(
        key,
        {"time": np.asarray(times, dtype=np.int64), "close_time": close_time,
         **values, "volume": np.full(len(times), 1000.0)},
        fetched=[(int(times[0]), int(fetched_until))],
        source="baostock",
    )


def _market_session_days() -> list[str]:
    rows = calendars.sessions("XSHG", date(2025, 1, 2), date(2026, 12, 16))["sessions"]
    days = sorted(str(row["date"]) for row in rows)
    return days[-300:]


def test_baostock_suspended_rows_are_persisted_and_exposed_without_absence_guessing(tmp_path, monkeypatch):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[], egress=ReplayEgress())
        await market.start(load_catalogs=False)
        try:
            from modules.market.backend.sources.baostock import BaostockSource
            source = BaostockSource(market)
            calls: list[tuple[str, tuple]] = []

            async def query(name, *args):
                calls.append((name, args))
                if name == "query_history_k_data_plus":
                    return (
                        ["date", "open", "high", "low", "close", "volume", "amount", "tradestatus"],
                        [
                            ["2026-12-09", "9.00", "9.10", "8.90", "9.00", "100", "900", "1"],
                            ["2026-12-10", "", "", "", "", "0", "", "0"],
                            ["2026-12-11", "9.20", "9.30", "9.10", "9.20", "200", "1840", "1"],
                        ],
                    )
                if name == "query_adjust_factor":
                    return [], []
                raise AssertionError(f"unexpected Baostock query {name} {args}")

            monkeypatch.setattr(source.client, "query", query)
            start_day = day_ns("2026-12-09")
            iid = market.identity.upsert_listings(
                "CN",
                [{"code": "600000.SH", "name": "浦发银行", "assetClass": "equity", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            record = market.identity.record(iid)
            history = await source.history(
                "baostock", Target(record, []), "bars", "1d", "last", start_day, day_ns("2026-12-12"),
            )
            # Suspended day stays out of price bars, but its explicit tradestatus=0 fact is persisted.
            assert history.columns["time"].tolist() == [day_ns("2026-12-09"), day_ns("2026-12-11")]
            doc = market.research.stored(iid, "suspensions")
            assert doc is not None and doc["source"] == "baostock" and doc["revision"] == 1
            assert [row["from"] for row in doc["rows"]] == [str(day_ns("2026-12-10"))]
            assert doc["rows"][0]["until"] == str(day_ns("2026-12-10") + DAY_NS - 1)
            assert doc["rows"][0]["sourceId"] == "baostock"
            assert int(doc["rows"][0]["fetchedAt"]) == int(doc["fetchedAt"]) > 0

            page = await market.public.research({
                "data": "suspensions", "symbols": ["600000.SH"],
                "start": "2026-12-10", "end": "2026-12-10", "fill": "none",
            })
            names = [column["name"] for column in page["columns"]]
            row = dict(zip(names, page["rows"][0], strict=True))
            assert page["data"] == "suspensions" and page["total"] == 1
            assert row["symbol"] == "600000.SH" and row["sourceId"] == "baostock"
            assert (row["start"], row["end"]) == ("2026-12-10", "2026-12-10")
            assert row["knownAt"] and row["fetchedAt"]
            assert page["meta"][0]["source"]["sourceId"] == "baostock"
            assert page["meta"][0]["revision"] == 1
            # A point-in-time read before that session's close cannot see it.
            earlier = await market.public.research({
                "data": "suspensions", "symbols": ["600000.SH"],
                "at": "2026-12-10", "asOf": "2026-12-09T15:59:59Z", "fill": "none",
            })
            assert earlier["total"] == 0
            # ``at`` selects only rows covering that date.
            at_hit = await market.public.research({
                "data": "suspensions", "symbols": ["600000.SH"],
                "at": "2026-12-10", "fill": "none",
            })
            assert at_hit["total"] == 1
            at_miss = await market.public.research({
                "data": "suspensions", "symbols": ["600000.SH"],
                "at": "2026-12-05", "fill": "none",
            })
            assert at_miss["total"] == 0

            # An empty result or a query failure never signs a suspension: only explicit tradestatus=0 rows do.
            async def empty_query(name, *args):
                return ["date", "open", "high", "low", "close", "volume", "amount", "tradestatus"], []

            iid2 = market.identity.upsert_listings(
                "CN",
                [{"code": "600001.SH", "name": "邯郸钢铁", "assetClass": "equity", "calendarId": "XSHG"}],
                source="baostock",
            )[0]
            record2 = market.identity.record(iid2)
            monkeypatch.setattr(source.client, "query", empty_query)
            empty = await source.history(
                "baostock", Target(record2, []), "bars", "1d", "last", start_day, day_ns("2026-12-12"),
            )
            assert empty.empty_reason == "source_has_none"
            assert market.research.stored(iid2, "suspensions") is None

            async def refused_query(name, *args):
                from modules.market.backend.common import MarketError
                raise MarketError("source_unavailable", "network down", source_id="baostock")

            monkeypatch.setattr(source.client, "query", refused_query)
            try:
                await source.history(
                    "baostock", Target(record2, []), "bars", "1d", "last", start_day, day_ns("2026-12-12"),
                )
                raise AssertionError("expected network failure to propagate")
            except Exception:
                pass
            assert market.research.stored(iid2, "suspensions") is None
        finally:
            await market.close()

    asyncio.run(scenario())


def test_suspended_stock_is_confirmed_suspended_not_tentative_or_backfilled(tmp_path, monkeypatch):
    """End-to-end: Baostock tradestatus=0 -> stored research doc -> MarketWatchSource -> run_watch_day."""
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[], egress=ReplayEgress())
        await market.start(load_catalogs=False)
        store = Store(tmp_path / "recommendation.sqlite3")
        store.migrate()
        try:
            days = _market_session_days()
            day_iso = days[-1]
            session_day = date.fromisoformat(day_iso)
            day_list = np.array(days, dtype="datetime64[D]")
            times = calendars.local_midnight("XSHG", day_list)
            close_days = calendars.trading_day("XSHG", times)
            close_times = calendars.session_closes("XSHG", close_days)
            listed_from = int(times[0])
            index = _listing(
                market, 900, "000905.SH", listed_from,
                assetClass="index", securityType="index", adjustmentEligible=False,
            )
            instruments = []
            for i in range(N_STOCKS):
                symbol = f"600{i:03d}.SH"
                inst = _listing(market, 100 + i, symbol, listed_from)
                instruments.append((inst, symbol))
                closes = 10.0 + i * 0.5 + np.arange(len(times), dtype=float) * 0.01 * (1 + i % 3) \
                    + np.sin(np.arange(len(times), dtype=float) / (7 + i)) * 0.2
                if i == 0:
                    # Missing bar on the session date; the pointer says the range was fetched because
                    # Baostock answered that day with tradestatus=0.
                    _seed_bars(market, inst, times[:-1], closes[:-1], int(close_times[-1]))
                else:
                    _seed_bars(market, inst, times, closes, int(close_times[-1]))
                market.actions.write(
                    inst.instrumentId, [], start=int(times[0]),
                    end=int(day_ns(day_iso)) + DAY_NS, source="baostock", revision=1,
                )
                market.research.documents["classification"].write(inst.instrumentId, {
                    "source": "baostock", "fetchedAt": now_ns(), "revision": 1,
                    "rows": [{"scheme": "csrc", "level": "industry",
                              "code": "C1" if i % 2 == 0 else "C2",
                              "name": "制造业" if i % 2 == 0 else "信息技术",
                              "from": None, "until": None, "knownAt": str(times[0])}],
                })
                market.research.documents["shares"].write(inst.instrumentId, {
                    "source": "baostock", "fetchedAt": now_ns(), "revision": 1,
                    "rows": [{"date": str(times[0]), "shares": "1000000000",
                              "kind": "outstanding", "knownAt": str(times[0])}],
                })
            members = [{"code": symbol, "from": str(int(times[0])), "until": None,
                        "knownAt": str(int(times[0]))} for _inst, symbol in instruments]
            market.research.documents["members"].write(index.instrumentId, {
                "source": "baostock", "fetchedAt": now_ns(), "revision": 1, "rows": members,
            })

            # Drive the real BaostockSource.history to record tradestatus="0" for the session date.
            from modules.market.backend.sources.baostock import BaostockSource
            source = BaostockSource(market)

            async def suspended_query(name, *args):
                assert name == "query_history_k_data_plus"
                return (
                    ["date", "open", "high", "low", "close", "volume", "amount", "tradestatus"],
                    [[day_iso, "", "", "", "", "0", "", "0"]],
                )

            monkeypatch.setattr(source.client, "query", suspended_query)
            suspended_record = market.identity.record(instruments[0][0].instrumentId)
            history = await source.history(
                "baostock", Target(suspended_record, []), "bars", "1d", "last",
                day_ns(day_iso), day_ns(day_iso) + DAY_NS,
            )
            assert history.columns["time"].size == 0
            assert market.research.stored(instruments[0][0].instrumentId, "suspensions") is not None

            recipe = dataclasses.replace(
                LOWVOL_DAILY_V1, recipe_id="test-suspension-daily-v1",
                expected_constituent_count=N_STOCKS, top_n=10,
            )
            ctx = _MarketCtx(market)
            watch_source = MarketWatchSource(ctx, workspace=WORKSPACE, suspension_evidence={})
            bundle = await watch_source.collect(recipe, session_day)
            suspended_id = instruments[0][0].instrumentId
            assert suspended_id in bundle.suspension_evidence
            detail = bundle.suspension_evidence[suspended_id]["evidence"]
            assert detail["source"] == "baostock"
            assert (detail["from"], detail["to"]) == (day_iso, day_iso)
            assert detail["receipt"]["revision"] == 1 and detail["receipt"]["fetchedAt"]

            binding_id = str(uuid.uuid4())
            cfg = BindingConfig(
                binding_id=binding_id,
                object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
                baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
                source_digest="src-digest-1", params_digest="params-digest-1",
                settings_digest="settings-digest-1", engine_identity="python-3.13",
                adapter_kind=AdapterKind.RANKED_TARGETS,
                signal_pins=(SignalPin(parameter="signal", version_id="ver-5165bcf4042e"),),
                market="CN", timezone="Asia/Shanghai", channels=frozenset({Channel.WATCH}),
                budget=LongOnlyEqualBudget(weight_each=0.0475, cash_weight=0.05),
            )
            store.create_binding(WORKSPACE, cfg)
            result = run_watch_day(
                store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                session_date=session_day, recipe=recipe, bundle=bundle,
            )
            assert result["status"] == "published", (result.get("blockingCodes"), result.get("blockingReasons"), result.get("dataQuality"))
            assert result.get("missingStocks") in (None, [])
            assert result["payload"]["tentative"] is False
            assert result["payload"]["evidenceStatus"] != "tentative"
            exclusions = {item["symbol"]: item for item in result["payload"]["exclusions"]}
            assert exclusions["600000.SH"]["coverageClass"] == "confirmed_suspended"
            assert exclusions["600000.SH"]["exclusionCode"] == "confirmed_suspended"
            assert result["dataQuality"]["unknownMissingCount"] == 0
            assert result["dataQuality"]["validInputCount"] == N_STOCKS - 1
            # Other 24 constituents are ranked and the top list publishes normally.
            assert result["payload"]["rankedCount"] == N_STOCKS - 1
            assert len(result["payload"]["targets"]) == 10
        finally:
            store.close()
            await market.close()

    asyncio.run(scenario())
