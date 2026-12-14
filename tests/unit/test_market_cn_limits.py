"""CN daily price limits: the board table, ST research backfill, and the sessions a backtest freezes."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import numpy as np

from modules.market.backend import calendars
from modules.market.backend.app import Market
from modules.market.backend.common import now_ns
from modules.market.backend.terms import cn_limit_pct, cn_price_limits
from tests.fixtures.market.replay import ReplayEgress
from vocabulary.instruments import MarketInstrument, ohlcv_series


def run(coro):
    return asyncio.run(coro)


def test_cn_limit_table_covers_boards_st_and_listing_windows():
    # Main board: ±10%, ST ±5% (and ±10% effective 2026-07-06).
    assert cn_limit_pct("600519.SH", "equity", "2024-06-03", False)[0] == Decimal("0.10")
    assert cn_limit_pct("000001.SZ", "equity", "2024-06-03", True, trading_days_since_listing=900)[0] == Decimal("0.05")
    assert cn_limit_pct("000001.SZ", "equity", "2026-07-06", True, trading_days_since_listing=900)[0] == Decimal("0.10")
    assert cn_limit_pct("000001.SZ", "equity", "2024-06-03", None)[0] is None
    # STAR: ±20% always; first five sessions free.
    assert cn_limit_pct("688981.SH", "equity", "2024-06-03", True, trading_days_since_listing=900)[0] == Decimal("0.20")
    pct, reason = cn_limit_pct("688981.SH", "equity", "2024-06-03", False, trading_days_since_listing=2)
    assert pct is None and "first 5 trading days" in reason
    # ChiNext: ±10% before the 2020-08-24 reform (ST ±5%), ±20% after (ST too); first 5 sessions free post-reform.
    assert cn_limit_pct("300750.SZ", "equity", "2020-08-21", False, trading_days_since_listing=900)[0] == Decimal("0.10")
    assert cn_limit_pct("300750.SZ", "equity", "2020-08-21", True, trading_days_since_listing=900)[0] == Decimal("0.05")
    assert cn_limit_pct("300750.SZ", "equity", "2020-08-24", True, trading_days_since_listing=900)[0] == Decimal("0.20")
    assert cn_limit_pct("301001.SZ", "equity", "2021-01-01", False, trading_days_since_listing=0)[0] is None
    # Beijing Stock Exchange: ±30%, listing day free.
    assert cn_limit_pct("920001.BJ", "equity", "2024-06-03", False, trading_days_since_listing=900)[0] == Decimal("0.30")
    assert cn_limit_pct("830001.BJ", "equity", "2024-06-03", False, trading_days_since_listing=0)[0] is None
    # Main board: registration-reform listings (2023-04-10+) trade five sessions free, then ±10%.
    assert cn_limit_pct("601138.SH", "equity", "2024-06-03", False, trading_days_since_listing=3)[0] is None
    assert cn_limit_pct("601138.SH", "equity", "2024-06-03", False, trading_days_since_listing=5)[0] == Decimal("0.10")
    assert cn_limit_pct("601138.SH", "equity", "2023-02-15", False, trading_days_since_listing=0)[0] is None
    # Half-up rounding to the 0.01 tick.
    lo, hi, _ = cn_price_limits("600000.SH", "equity", "2025-05-01", Decimal("10.15"), Decimal("0.01"), False)
    assert (lo, hi) == (Decimal("9.14"), Decimal("11.17"))


def _seed_bars(market, record, days):
    """Raw daily bars [(date, o, h, l, c), ...] into the plan key the terms read uses; returns the bar stamps."""
    raw = ohlcv_series(MarketInstrument.from_wire(record), "1d", adjustment="raw")
    plan = market.data.plan(record, raw, None, local_only=True)
    stamp = np.asarray([np.datetime64(day[0], "D") for day in days])
    opens, closes = calendars.daily_times(record["calendarId"], stamp)
    columns = {"time": opens, "close_time": closes,
               **{name: np.array([day[index] for day in days], dtype=np.float64)
                  for index, name in enumerate(("open", "high", "low", "close"), start=1)},
               "volume": np.ones(len(days))}
    market.data.store.write(plan.key, columns, fetched=[(0, now_ns())], source="baostock")
    return opens


def _window(opens, first: int, last: int):
    """A terms window over the seeded rows: [first bar's stamp, day after the last) in the bars' own convention."""
    return str(int(opens[first])), str(int(opens[last]) + 86_400 * 10**9)


def _sessions_of(found):
    return found["items"][0]["stock"]["sessions"]


def test_cn_sessions_freeze_st_aware_limits_from_a_backfilled_flag(tmp_path, monkeypatch):
    """Window bars stored without the ST flag: the terms read backfills research kind 'st', then bounds every session."""
    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress())
        await market.start(load_catalogs=False)
        source = market.registry.entry("baostock").source
        queries = []

        async def query(name, *args):
            queries.append((name, args))
            if name == "query_stock_basic":
                return [], [["sh.600519", "贵州茅台", "2001-08-27", "", "1", "1"],
                            ["sz.300750", "宁德时代", "2018-06-11", "", "1", "1"]]
            if name == "query_history_k_data_plus" and args[1] == "date,isST":
                return ["date", "isST"], [["2024-05-31", "0"], ["2024-06-03", "1"],
                                          ["2024-06-04", "1"], ["2024-06-05", "0"]]
            if name == "query_adjust_factor":
                return [], []
            raise AssertionError(f"unexpected query {name} {args}")

        monkeypatch.setattr(source.client, "query", query)
        try:
            source.after_catalog = lambda *_args: asyncio.sleep(0)
            await market.instruments.load("baostock", "CN", "listings")
            del source.after_catalog
            moutai = (await market.instruments.resolve({"text": "600519.SH"}))["instrument"]
            catl = (await market.instruments.resolve({"text": "300750.SZ"}))["instrument"]
            # 600519: 05-31 close 100 (seed reference), then 06-03 100 (ST), 06-04 102 (ST), 06-05 95 (non-ST).
            moutai_opens = _seed_bars(market, moutai, [("2024-05-31", 100, 100, 100, 100), ("2024-06-03", 100, 101, 99, 100),
                                                       ("2024-06-04", 102, 103, 101, 102), ("2024-06-05", 95, 96, 94, 95)])
            _seed_bars(market, catl, [("2024-05-31", 200, 200, 200, 200), ("2024-06-03", 200, 201, 199, 200),
                                      ("2024-06-04", 210, 211, 209, 210), ("2024-06-05", 210, 210, 210, 210)])
            start, end = _window(moutai_opens, 0, 3)
            series = [ohlcv_series(MarketInstrument.from_wire(record), "1d", adjustment="split").to_dict()
                      for record in (moutai, catl)]
            found = await market.terms.read({"instruments": [moutai, catl], "series": series,
                                             "start": str(start), "end": str(end)})
            sessions = _sessions_of(found)
            catl_sessions = found["items"][1]["stock"]["sessions"]
            _seed, first, second, third = sessions
            # ST days: ±5% of the previous close, half up to the tick; the reference is the stored close.
            assert first["rawReference"] == "100.00"
            assert (first["rawLower"], first["rawUpper"]) == ("95.00", "105.00")
            assert (Decimal(first["lower"]), Decimal(first["upper"])) == (Decimal("95.00"), Decimal("105.00"))
            assert "ST 5%" in first["priceLimitEvidence"]
            # Still ST, on the previous close 100 again: the same ±5% band.
            assert (second["rawLower"], second["rawUpper"]) == ("95.00", "105.00")
            assert "ST 5%" in second["priceLimitEvidence"]
            # The ST flag lapsed and the reference rolled to the last close 102: the board's ±10%.
            assert (third["rawLower"], third["rawUpper"]) == ("91.80", "112.20")
            assert "10%" in third["priceLimitEvidence"] and "ST" not in third["priceLimitEvidence"]
            # ChiNext after the reform: ±20%.
            catl_first = catl_sessions[1]
            assert catl_first["rawReference"] == "200.00"
            assert (catl_first["rawLower"], catl_first["rawUpper"]) == ("160.00", "240.00")
            assert "20%" in catl_first["priceLimitEvidence"]
            # The backfill answered and the research store keeps the ST document for next time.
            doc = market.research.stored(moutai["instrumentId"], "st")
            assert doc is not None and len(doc["rows"]) == 4
            assert any(len(args) > 1 and args[1] == "date,isST" for _name, args in queries)
            # A second read over the same window asks Baostock nothing for ST: the research store covers it.
            queries.clear()
            await market.terms.read({"instruments": [moutai], "series": [series[0]],
                                     "start": str(start), "end": str(end)})
            assert not any(len(args) > 1 and args[1] == "date,isST" for _name, args in queries)
        finally:
            await market.close()

    run(scenario())


def test_cn_sessions_leave_a_recent_listing_limit_free(tmp_path, monkeypatch):
    async def scenario():
        market = Market(None, tmp_path, egress=ReplayEgress())
        await market.start(load_catalogs=False)
        source = market.registry.entry("baostock").source

        async def query(name, *args):
            if name == "query_stock_basic":
                return [], [["sz.301333", "某新股份", "2024-06-03", "", "1", "1"]]
            if name == "query_history_k_data_plus" and args[1] == "date,isST":
                return ["date", "isST"], [["2024-06-03", "0"], ["2024-06-11", "0"]]
            if name == "query_adjust_factor":
                return [], []
            raise AssertionError(f"unexpected query {name} {args}")

        monkeypatch.setattr(source.client, "query", query)
        try:
            source.after_catalog = lambda *_args: asyncio.sleep(0)
            await market.instruments.load("baostock", "CN", "listings")
            del source.after_catalog
            recent = (await market.instruments.resolve({"text": "301333.SZ"}))["instrument"]
            recent_opens = _seed_bars(market, recent, [("2024-06-03", 10, 12, 10, 12), ("2024-06-04", 12, 13, 12, 13),
                                                       ("2024-06-05", 13, 14, 13, 14), ("2024-06-06", 14, 15, 14, 15),
                                                       ("2024-06-07", 15, 16, 15, 16), ("2024-06-11", 16, 17, 15, 16)])
            # The stored bars fix the listing day the same way a fetched history does.
            market.identity.observe_first_bar(recent["instrumentId"], int(recent_opens[0]))
            recent = (await market.instruments.resolve({"text": "301333.SZ"}))["instrument"]
            start, end = _window(recent_opens, 0, 5)
            series = ohlcv_series(MarketInstrument.from_wire(recent), "1d", adjustment="split").to_dict()
            found = await market.terms.read({"instruments": [recent], "series": [series],
                                             "start": str(start), "end": str(end)})
            sessions = _sessions_of(found)
            assert len(sessions) == 6
            # The listing day through the fifth session: no percentage limit.
            for session in sessions[:5]:
                assert session["rawLower"] is None and session["rawUpper"] is None
            for session in sessions[1:5]:
                assert "first 5 trading days" in session["priceLimitEvidence"]
            # The sixth session: ChiNext's ±20% from the last close 16 → 12.80 / 19.20.
            sixth = sessions[5]
            assert sixth["sessionDate"] == "2024-06-11"
            assert (sixth["rawLower"], sixth["rawUpper"]) == ("12.80", "19.20")
            assert "20%" in sixth["priceLimitEvidence"]
        finally:
            await market.close()

    run(scenario())
