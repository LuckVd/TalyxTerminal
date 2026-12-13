"""Targeted Market point-in-time regression tests for adjustment factors (asOf & knownAt semantics)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from modules.market.backend import calendars
from modules.market.backend.actions import Actions
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, MarketError, ns_of_date
from modules.market.backend.store import DocumentStore, SeriesKey, SeriesStore
from vocabulary.instruments import MarketInstrument, ohlcv_series

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _shanghai_day_ns(day_iso: str) -> int:
    d = date.fromisoformat(day_iso)
    return int(datetime(d.year, d.month, d.day, tzinfo=SHANGHAI).timestamp()) * 1_000_000_000


def _seed_cn_equity_local(
    market: Market, *, code: str, closes: list[tuple[str, float]],
    fetched: list[tuple[int, int]] | None = None,
) -> dict:
    """Register one CN equity with exchange-local XSHG midnights and actual session closes."""
    ids = market.identity.upsert_listings(
        "CN",
        [{
            "code": code,
            "name": f"Test {code}",
            "assetClass": "equity",
            "currency": "CNY",
            "calendarId": "XSHG",
            "listedFrom": _shanghai_day_ns("2020-01-01"),
        }],
        source="test",
    )
    iid = ids[0]
    record = market.identity.record(iid)
    series = ohlcv_series(MarketInstrument.from_wire(record), "1d")
    key = market.data.plan(record, series, None, local_only=True).key
    cal = calendars.sessions("XSHG", date.fromisoformat(closes[0][0]), date.fromisoformat(closes[-1][0]))
    close_by_day = {s["date"]: int(s["close"]) for s in cal["sessions"]}
    times = np.array([_shanghai_day_ns(day) for day, _ in closes], dtype=np.int64)
    close_times = np.array([close_by_day[day] for day, _ in closes], dtype=np.int64)
    vals = np.array([price for _, price in closes], dtype=float)
    market.store.write(
        key,
        {
            "time": times,
            "close_time": close_times,
            "open": vals,
            "high": vals,
            "low": vals,
            "close": vals,
            "volume": np.full(len(closes), 1000.0),
        },
        fetched=fetched if fetched is not None else [(int(times[0]), int(close_times[-1]))],
    )
    return record


def run(coro):
    return asyncio.run(coro)


def _seed_cn_equity(market: Market, *, code: str, closes: list[tuple[str, float]]) -> dict:
    """Register one CN equity in the local Market store with daily raw bars."""
    ids = market.identity.upsert_listings(
        "CN",
        [{
            "code": code,
            "name": f"Test {code}",
            "assetClass": "equity",
            "currency": "CNY",
            "calendarId": "XSHG",
            "listedFrom": ns_of_date("2020-01-01"),
        }],
        source="test",
    )
    iid = ids[0]
    record = market.identity.record(iid)
    series = ohlcv_series(MarketInstrument.from_wire(record), "1d")
    key = market.data.plan(record, series, None, local_only=True).key
    times = np.array([ns_of_date(day) for day, _ in closes], dtype=np.int64)
    close_times = times + DAY_NS
    vals = np.array([price for _, price in closes], dtype=float)
    market.store.write(
        key,
        {
            "time": times,
            "close_time": close_times,
            "open": vals,
            "high": vals,
            "low": vals,
            "close": vals,
            "volume": np.full(len(closes), 1000.0),
        },
        fetched=[(int(times[0]), int(close_times[-1]))],
    )
    return record


def test_source_factor_preserves_original_known_at_and_respects_as_of_boundaries(tmp_path: Path):
    """Source factors must keep original knownAt (never overwrite with exDate) and filter strictly by knownAt <= asOf."""

    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            rec = _seed_cn_equity(
                market,
                code="600001.SH",
                closes=[("2026-12-08", 10.0), ("2026-12-09", 10.0), ("2026-12-10", 10.0), ("2026-12-11", 10.0)],
            )
            iid = rec["instrumentId"]
            ex = ns_of_date("2026-12-09")
            known_exact = ns_of_date("2026-12-11") + 7 * 3600 * 10**9  # 2026-12-11T07:00:00Z (15:00+08:00)

            market.actions.write(
                iid,
                [{
                    "exDate": str(ex),
                    "knownAt": str(known_exact),
                    "kind": "factor",
                    "ratio": 2.0,
                    "dividendFactor": 0.95,
                }],
                start=ns_of_date("2026-12-01"),
                end=ns_of_date("2026-12-20"),
                source="baostock",
                revision=1,
            )

            # 1) knownAt > asOf (1 ns before knownAt) -> excluded
            before = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "start": str(ns_of_date("2026-12-01")),
                "end": str(ns_of_date("2026-12-20")),
                "asOf": str(known_exact - 1),
                "fill": "none",
            })
            assert before["total"] == 0
            assert before["columns"]["exDate"] == []

            # 2) knownAt == asOf -> included, with original knownAt preserved (NOT exDate)
            equal = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "start": str(ns_of_date("2026-12-01")),
                "end": str(ns_of_date("2026-12-20")),
                "asOf": str(known_exact),
                "fill": "none",
            })
            assert equal["total"] == 1
            assert equal["columns"]["exDate"] == [str(ex)]
            assert equal["columns"]["knownAt"] == [str(known_exact)]
            assert equal["columns"]["knownAt"] != [str(ex)]
            assert equal["columns"]["splitFactor"] == ["2"]
            assert equal["columns"]["dividendFactor"] == ["0.95"]
            assert equal["columns"]["basis"] == ["source"]

            # 3) knownAt < asOf (1 ns after knownAt) -> included with original knownAt
            after = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "start": str(ns_of_date("2026-12-01")),
                "end": str(ns_of_date("2026-12-20")),
                "asOf": str(known_exact + 1),
                "fill": "none",
            })
            assert after["columns"] == equal["columns"]

            # 4) No asOf -> backward-compatible full read, still preserving original knownAt
            undated = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "fill": "none",
            })
            assert undated["columns"] == equal["columns"]

            # 5) Public research endpoint formats original knownAt as ISO UTC and filters by asOf
            pub_before = await market.public.research({
                "data": "factors",
                "symbols": [iid],
                "start": "2026-12-01",
                "end": "2026-12-20",
                "asOf": "2026-12-11T14:59:59+08:00",
                "fill": "none",
            })
            assert pub_before["rows"] == []

            pub_equal = await market.public.research({
                "data": "factors",
                "symbols": [iid],
                "start": "2026-12-01",
                "end": "2026-12-20",
                "asOf": "2026-12-11T15:00:00+08:00",
                "fill": "none",
            })
            cols = [c["name"] for c in pub_equal["columns"]]
            rows = [dict(zip(cols, r, strict=True)) for r in pub_equal["rows"]]
            assert len(rows) == 1
            assert rows[0]["exDate"] == "2026-12-09"
            assert rows[0]["knownAt"] == "2026-12-11T07:00:00Z"
            assert rows[0]["basis"] == "source"
        finally:
            await market.close()

    run(scenario())


def test_same_day_multi_actions_d_d1_d_no_lookahead_and_no_cache_pollution(tmp_path: Path):
    """Same exDate D: cash_dividend 0.1 known on D, cash_dividend 0.5 known on D+1, 2x split known on D+1.

    Querying D -> D+1 -> D (plus un-dated) must never leak D+1 events into D or pollute caches across asOf values.
    """

    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            rec = _seed_cn_equity(
                market,
                code="600002.SH",
                closes=[("2026-12-08", 10.0), ("2026-12-09", 10.0), ("2026-12-10", 10.0)],
            )
            iid = rec["instrumentId"]
            day_d = ns_of_date("2026-12-09")
            day_d1 = ns_of_date("2026-12-10")

            market.actions.write(
                iid,
                [
                    {"exDate": str(day_d), "knownAt": str(day_d), "kind": "cash_dividend", "amount": "0.1"},
                    {"exDate": str(day_d), "knownAt": str(day_d1), "kind": "cash_dividend", "amount": "0.5"},
                    {"exDate": str(day_d), "knownAt": str(day_d1), "kind": "split", "ratio": "2"},
                ],
                start=ns_of_date("2026-12-01"),
                end=ns_of_date("2026-12-20"),
                source="yahoo",
                revision=1,
            )

            async def query(as_of: int | None):
                req = {
                    "kind": "factors",
                    "instruments": [rec],
                    "start": str(ns_of_date("2026-12-01")),
                    "end": str(ns_of_date("2026-12-20")),
                    "fill": "none",
                }
                if as_of is not None:
                    req["asOf"] = str(as_of)
                return await market.research.read(req)

            # Warm un-dated cache first to also verify un-dated cache never bleeds into asOf=D
            res_undated = await query(None)
            assert res_undated["total"] == 2
            assert res_undated["columns"]["splitFactor"] == ["1", "2"]
            assert res_undated["columns"]["dividendFactor"] == ["0.94", "1"]

            # Query 1: asOf = D -> ONLY 0.1 cash dividend (1 - 0.1/10 = 0.99), NO 0.5 dividend, NO 2x split
            res_d_first = await query(day_d)
            assert res_d_first["total"] == 1
            assert res_d_first["columns"]["exDate"] == [str(day_d)]
            assert res_d_first["columns"]["splitFactor"] == ["1"]
            assert res_d_first["columns"]["dividendFactor"] == ["0.99"]
            assert res_d_first["columns"]["knownAt"] == [str(day_d)]
            assert res_d_first["columns"]["basis"] == ["computed"]

            # Query 2: asOf = D+1 -> merged cash dividend 0.6 (1 - 0.6/10 = 0.94) + 2x split, both knownAt=D+1
            res_d1 = await query(day_d1)
            assert res_d1["total"] == 2
            assert res_d1["columns"]["exDate"] == [str(day_d), str(day_d)]
            assert res_d1["columns"]["splitFactor"] == ["1", "2"]
            assert res_d1["columns"]["dividendFactor"] == ["0.94", "1"]
            assert res_d1["columns"]["knownAt"] == [str(day_d1), str(day_d1)]
            assert res_d1["columns"]["basis"] == ["computed", "computed"]

            # Query 3: asOf = D again -> must remain identical to Query 1 (no cache pollution from D+1 or undated)
            res_d_second = await query(day_d)
            assert res_d_second["columns"] == res_d_first["columns"]

            # Direct Actions.factors(as_of=...) D -> D+1 -> D -> None cache isolation check
            daily = market.research._daily_key(rec)
            t_d, r_d, div_d = market.actions.factors(iid, daily, "XSHG", as_of=day_d)
            t_d1, r_d1, div_d1 = market.actions.factors(iid, daily, "XSHG", as_of=day_d1)
            t_d_again, r_d_again, div_d_again = market.actions.factors(iid, daily, "XSHG", as_of=day_d)
            t_all, r_all, div_all = market.actions.factors(iid, daily, "XSHG")

            assert r_d.tolist() == [1.0] and pytest.approx(div_d.tolist()) == [0.99]
            assert r_d1.tolist() == [1.0, 2.0] and pytest.approx(div_d1.tolist()) == [0.94, 1.0]
            assert np.array_equal(t_d, t_d_again) and np.array_equal(r_d, r_d_again) and np.array_equal(div_d, div_d_again)
            assert r_all.tolist() == [1.0, 2.0] and pytest.approx(div_all.tolist()) == [0.94, 1.0]
        finally:
            await market.close()

    run(scenario())


def test_same_day_future_source_factor_does_not_suppress_known_computed_actions(tmp_path: Path):
    """A source factor known on D+1 must not suppress same-day cash_dividend/stock_dividend already known on D."""

    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            rec = _seed_cn_equity(
                market,
                code="600003.SH",
                closes=[("2026-12-08", 10.0), ("2026-12-09", 10.0), ("2026-12-10", 10.0)],
            )
            iid = rec["instrumentId"]
            day_d = ns_of_date("2026-12-09")
            day_d1 = ns_of_date("2026-12-10")

            market.actions.write(
                iid,
                [
                    {"exDate": str(day_d), "knownAt": str(day_d), "kind": "cash_dividend", "amount": "0.2"},
                    {"exDate": str(day_d), "knownAt": str(day_d), "kind": "stock_dividend", "ratio": "1.5"},
                    {
                        "exDate": str(day_d),
                        "knownAt": str(day_d1),
                        "kind": "factor",
                        "ratio": "1.5",
                        "dividendFactor": "0.975",
                    },
                ],
                start=ns_of_date("2026-12-01"),
                end=ns_of_date("2026-12-20"),
                source="baostock",
                revision=1,
            )

            # At D: future source factor is not known yet -> computed from cash_dividend + stock_dividend
            at_d = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "start": str(ns_of_date("2026-12-01")),
                "end": str(ns_of_date("2026-12-20")),
                "asOf": str(day_d),
                "fill": "none",
            })
            assert at_d["total"] == 2
            assert at_d["columns"]["basis"] == ["computed", "computed"]
            assert at_d["columns"]["splitFactor"] == ["1", "1.5"]
            assert at_d["columns"]["dividendFactor"] == ["0.98", "1"]
            assert at_d["columns"]["knownAt"] == [str(day_d), str(day_d)]

            # At D+1: source factor is now known and overrides the same-day raw actions
            at_d1 = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "start": str(ns_of_date("2026-12-01")),
                "end": str(ns_of_date("2026-12-20")),
                "asOf": str(day_d1),
                "fill": "none",
            })
            assert at_d1["total"] == 1
            assert at_d1["columns"]["basis"] == ["source"]
            assert at_d1["columns"]["splitFactor"] == ["1.5"]
            assert at_d1["columns"]["dividendFactor"] == ["0.975"]
            assert at_d1["columns"]["knownAt"] == [str(day_d1)]

            # At D again: back to computed (no cache cross-contamination)
            at_d_again = await market.research.read({
                "kind": "factors",
                "instruments": [rec],
                "start": str(ns_of_date("2026-12-01")),
                "end": str(ns_of_date("2026-12-20")),
                "asOf": str(day_d),
                "fill": "none",
            })
            assert at_d_again["columns"] == at_d["columns"]
        finally:
            await market.close()

    run(scenario())


def test_actions_unit_undated_cache_unaffected_by_as_of_queries(tmp_path: Path):
    """Low-level Actions unit check: un-dated cache slot is untouched by as_of queries."""
    store = SeriesStore(tmp_path)
    actions = Actions(DocumentStore(tmp_path, "actions"), store)
    daily = SeriesKey("i1", "ohlcv", "last", "regular", "1d")
    day0 = 0
    day1 = DAY_NS
    day2 = 2 * DAY_NS
    store.write(
        daily,
        {
            "time": np.array([day0, day1, day2], dtype=np.int64),
            "close_time": np.array([day1, day2, 3 * DAY_NS], dtype=np.int64),
            "open": np.array([10.0, 10.0, 10.0]),
            "high": np.array([10.0, 10.0, 10.0]),
            "low": np.array([10.0, 10.0, 10.0]),
            "close": np.array([10.0, 10.0, 10.0]),
            "volume": np.array([1.0, 1.0, 1.0]),
        },
        fetched=[(day0, 3 * DAY_NS)],
    )
    actions.write(
        "i1",
        [
            {"exDate": str(day1), "knownAt": str(day1), "kind": "cash_dividend", "amount": "0.1"},
            {"exDate": str(day1), "knownAt": str(day2), "kind": "cash_dividend", "amount": "0.5"},
            {"exDate": str(day1), "knownAt": str(day2), "kind": "split", "ratio": "2"},
        ],
        start=day0,
        end=3 * DAY_NS,
        source="s",
        revision=1,
    )
    undated = actions.factors("i1", daily)
    assert undated[1].tolist() == [1.0, 2.0]
    assert pytest.approx(undated[2].tolist()) == [0.94, 1.0]

    at_d1 = actions.factors("i1", daily, as_of=day1)
    assert at_d1[1].tolist() == [1.0]
    assert pytest.approx(at_d1[2].tolist()) == [0.99]

    at_d2 = actions.factors("i1", daily, as_of=day2)
    assert at_d2[1].tolist() == [1.0, 2.0]
    assert pytest.approx(at_d2[2].tolist()) == [0.94, 1.0]

    at_d1_again = actions.factors("i1", daily, as_of=day1)
    assert at_d1_again[1].tolist() == [1.0]
    assert pytest.approx(at_d1_again[2].tolist()) == [0.99]

    undated_again = actions.factors("i1", daily)
    assert all(np.array_equal(a, b) for a, b in zip(undated, undated_again, strict=True))


def test_as_of_missing_or_unparseable_known_at_reports_problem_and_four_control_groups(tmp_path: Path):
    """Handover A: effective events in window missing/invalid knownAt must surface via meta.problem (no_data),
    never silently drop or forge knownAt=exDate; test all 4 control groups (partial missing, all missing,
    legitimate late-known, collected genuinely empty) plus out-of-window & multi-symbol isolation."""

    async def scenario():
        market = Market(None, tmp_path)
        await market.start(load_catalogs=False)
        try:
            closes = [
                ("2026-05-26", 50.0),
                ("2026-05-27", 50.0),
                ("2026-05-28", 48.0),
                ("2026-12-08", 50.0),
                ("2026-12-09", 50.0),
                ("2026-12-10", 50.0),
            ]
            ex_may = str(_shanghai_day_ns("2026-05-28"))
            ex_dec = str(_shanghai_day_ns("2026-12-09"))
            as_of_d = "2026-12-10T15:00:00+08:00"
            as_of_d_ns = int(datetime(2026, 12, 10, 15, 0, 0, tzinfo=SHANGHAI).timestamp()) * 1_000_000_000
            span_lo = _shanghai_day_ns("2025-01-01")
            span_hi = _shanghai_day_ns("2026-12-20")

            # Group 1: All missing on effective exDate (Supor pattern: both cash_dividend and factor have knownAt=None)
            rec_all_missing = _seed_cn_equity_local(market, code="002032.SZ", closes=closes)
            market.actions.write(
                rec_all_missing["instrumentId"],
                [
                    {"exDate": ex_may, "knownAt": None, "kind": "cash_dividend", "amount": "2.76"},
                    {"exDate": ex_may, "knownAt": None, "kind": "factor", "ratio": "1", "dividendFactor": "0.9476418935"},
                ],
                start=span_lo, end=span_hi, source="baostock", revision=1,
            )
            pub_all = await market.public.research({
                "data": "factors", "symbols": [rec_all_missing["instrumentId"]],
                "start": "2025-10-24", "end": "2026-12-10", "asOf": as_of_d, "fill": "none",
            })
            assert pub_all["rows"] == []
            assert pub_all["meta"][0]["problem"] is not None
            assert pub_all["meta"][0]["problem"]["code"] == "no_data"
            assert pub_all["meta"][0]["problem"]["sourceId"] == "baostock"
            daily_all = market.research._daily_key(rec_all_missing)
            with pytest.raises(MarketError) as exc_f:
                market.actions.factors(rec_all_missing["instrumentId"], daily_all, "XSHG",
                                       _shanghai_day_ns("2025-10-24") - 1, _shanghai_day_ns("2026-12-11"),
                                       as_of=as_of_d_ns)
            assert exc_f.value.code == "no_data"
            with pytest.raises(MarketError) as exc_r:
                market.actions.factor_rows(rec_all_missing["instrumentId"], daily_all, "XSHG",
                                           _shanghai_day_ns("2025-10-24") - 1, _shanghai_day_ns("2026-12-11"),
                                           as_of=as_of_d_ns)
            assert exc_r.value.code == "no_data"

            # Un-dated hot path (as_of=None) remains intact and never forges knownAt=exDate
            t_und, r_und, d_und = market.actions.factors(rec_all_missing["instrumentId"], daily_all, "XSHG")
            assert len(t_und) == 1 and pytest.approx(d_und.tolist()) == [0.9476418935]
            undated_pub = await market.public.research({
                "data": "factors", "symbols": [rec_all_missing["instrumentId"]],
                "start": "2025-10-24", "end": "2026-12-10", "fill": "none",
            })
            assert undated_pub["meta"][0]["problem"] is None
            u_cols = [c["name"] for c in undated_pub["columns"]]
            u_rows = [dict(zip(u_cols, r, strict=True)) for r in undated_pub["rows"]]
            assert len(u_rows) == 1 and u_rows[0]["knownAt"] is None

            # Group 2: Same-day partial missing across all combinations + unparseable knownAt values
            partial_cases = [
                ("600011.SH", [
                    {"exDate": ex_may, "knownAt": ex_may, "kind": "cash_dividend", "amount": "1.0"},
                    {"exDate": ex_may, "knownAt": None, "kind": "cash_dividend", "amount": "0.5"},
                ]),
                ("600012.SH", [
                    {"exDate": ex_may, "knownAt": ex_may, "kind": "cash_dividend", "amount": "1.0"},
                    {"exDate": ex_may, "knownAt": None, "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600013.SH", [
                    {"exDate": ex_may, "knownAt": None, "kind": "cash_dividend", "amount": "1.0"},
                    {"exDate": ex_may, "knownAt": ex_may, "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600014.SH", [
                    {"exDate": ex_may, "knownAt": ex_may, "kind": "cash_dividend", "amount": "1.0"},
                    {"exDate": ex_may, "knownAt": None, "kind": "split", "ratio": "2.0"},
                ]),
                ("600015.SH", [
                    {"exDate": ex_may, "knownAt": "not-a-timestamp", "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600016.SH", [
                    {"exDate": ex_may, "knownAt": "", "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600017.SH", [
                    {"exDate": ex_may, "knownAt": True, "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600018.SH", [
                    {"exDate": ex_may, "knownAt": "-100", "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600019.SH", [
                    {"exDate": ex_may, "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},  # key omitted
                ]),
                # Unrepresentable nanoseconds are not evidence of a legitimate late disclosure.
                ("600024.SH", [
                    {"exDate": ex_may, "knownAt": str(2**63), "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                ]),
                ("600025.SH", [
                    {"exDate": ex_may, "knownAt": 2**63, "kind": "split", "ratio": "2"},
                ]),
                ("600026.SH", [
                    {"exDate": ex_may, "knownAt": "9" * 5000, "kind": "cash_dividend", "amount": "1.0"},
                ]),
            ]
            for code, bad_rows in partial_cases:
                rec = _seed_cn_equity_local(market, code=code, closes=closes)
                market.actions.write(rec["instrumentId"], bad_rows, start=span_lo, end=span_hi, source="baostock", revision=1)
                pub = await market.public.research({
                    "data": "factors", "symbols": [rec["instrumentId"]],
                    "start": "2025-10-24", "end": "2026-12-10", "asOf": as_of_d, "fill": "none",
                })
                assert pub["rows"] == [], code
                assert pub["meta"][0]["problem"] is not None, code
                assert pub["meta"][0]["problem"]["code"] == "no_data", code

            # Group 3: Legitimate late-known (exDate <= asOf, valid knownAt > asOf) -> cleanly ignored, no problem
            rec_late = _seed_cn_equity_local(market, code="600021.SH", closes=closes)
            market.actions.write(
                rec_late["instrumentId"],
                [{
                    "exDate": ex_dec,
                    "knownAt": str(_shanghai_day_ns("2026-12-11")),
                    "kind": "factor", "ratio": "2.0", "dividendFactor": "1.0",
                }, {
                    "exDate": ex_may, "knownAt": str(2**63 - 1), "kind": "split", "ratio": "2",
                }],
                start=span_lo, end=span_hi, source="baostock", revision=1,
            )
            pub_late = await market.public.research({
                "data": "factors", "symbols": [rec_late["instrumentId"]],
                "start": "2025-10-24", "end": "2026-12-10", "asOf": as_of_d, "fill": "none",
            })
            assert pub_late["rows"] == []
            assert pub_late["meta"][0]["problem"] is None
            assert pub_late["meta"][0]["source"]["sourceId"] == "baostock"

            # Group 4: Collected and genuinely no events -> empty rows, problem=None, valid coverage
            rec_empty = _seed_cn_equity_local(market, code="600022.SH", closes=closes)
            market.actions.write(
                rec_empty["instrumentId"], [],
                start=span_lo, end=span_hi, source="baostock", revision=1,
            )
            pub_empty = await market.public.research({
                "data": "factors", "symbols": [rec_empty["instrumentId"]],
                "start": "2025-10-24", "end": "2026-12-10", "asOf": as_of_d, "fill": "none",
            })
            assert pub_empty["rows"] == []
            assert pub_empty["meta"][0]["problem"] is None
            assert pub_empty["meta"][0]["source"]["sourceId"] == "baostock"
            assert pub_empty["meta"][0]["start"] is not None and pub_empty["meta"][0]["end"] is not None

            # Out-of-window (< start) and future (> asOf) missing knownAt must NOT fail the queried window
            rec_outside = _seed_cn_equity_local(market, code="600023.SH", closes=closes)
            market.actions.write(
                rec_outside["instrumentId"],
                [
                    {"exDate": str(_shanghai_day_ns("2024-05-15")), "knownAt": None, "kind": "factor", "ratio": "1", "dividendFactor": "0.9"},
                    {"exDate": ex_may, "knownAt": ex_may, "kind": "factor", "ratio": "1", "dividendFactor": "0.95"},
                    {"exDate": str(_shanghai_day_ns("2026-12-15")), "knownAt": None, "kind": "factor", "ratio": "2", "dividendFactor": "1.0"},
                ],
                start=span_lo, end=span_hi, source="baostock", revision=1,
            )
            pub_out = await market.public.research({
                "data": "factors", "symbols": [rec_outside["instrumentId"]],
                "start": "2025-10-24", "end": "2026-12-15", "asOf": as_of_d, "fill": "none",
            })
            assert pub_out["meta"][0]["problem"] is None
            assert len(pub_out["rows"]) == 1

            # Multi-symbol query isolates bad instrument problem without aborting clean instrument
            pub_multi = await market.public.research({
                "data": "factors", "symbols": [rec_all_missing["instrumentId"], rec_outside["instrumentId"]],
                "start": "2025-10-24", "end": "2026-12-10", "asOf": as_of_d, "fill": "none",
            })
            meta_by_id = {m["instrumentId"]: m for m in pub_multi["meta"]}
            assert meta_by_id[rec_all_missing["instrumentId"]]["problem"]["code"] == "no_data"
            assert meta_by_id[rec_outside["instrumentId"]]["problem"] is None
            assert len(pub_multi["rows"]) == 1
        finally:
            await market.close()

    run(scenario())


def test_preannounced_future_ex_date_does_not_read_future_close_or_fail_when_missing(tmp_path: Path):
    """Handover B: cash_dividend announced on 2026-06-01 with exDate=2026-06-03 must NOT read 2026-06-02 close
    when queried at asOf=2026-06-01T15:00:00+08:00 (with wide end or no end). Result at D must be identical
    whether 06-02 close is 10, 20, or missing; at D+2 (06-03) it computes 0.9 / 0.95 / problem=no_data.
    Covers D -> D+2 -> D, no-end, factor_rows vs factors(as_of=...), undated hot path, and raw actions query."""

    async def run_variant(sub: Path, close_0602: float | None):
        market = Market(None, sub)
        await market.start(load_catalogs=False)
        try:
            if close_0602 is None:
                # Bars only fetched through 2026-06-01: future 06-02 reference price is genuinely missing.
                cal = calendars.sessions("XSHG", date(2026, 5, 29), date(2026, 6, 5))
                close_by_day = {s["date"]: int(s["close"]) for s in cal["sessions"]}
                closes = [("2026-05-29", 10.0), ("2026-06-01", 10.0)]
                rec = _seed_cn_equity_local(
                    market, code="600100.SH", closes=closes,
                    fetched=[(_shanghai_day_ns("2026-05-29"), close_by_day["2026-06-01"])],
                )
            else:
                closes = [
                    ("2026-05-29", 10.0),
                    ("2026-06-01", 10.0),
                    ("2026-06-02", close_0602),
                    ("2026-06-03", 9.0),
                    ("2026-06-04", 9.0),
                    ("2026-06-05", 9.0),
                ]
                rec = _seed_cn_equity_local(market, code="600100.SH", closes=closes)
            iid = rec["instrumentId"]

            known_0601 = _shanghai_day_ns("2026-06-01")
            ex_0603 = _shanghai_day_ns("2026-06-03")
            market.actions.write(
                iid,
                [{"exDate": str(ex_0603), "knownAt": str(known_0601), "kind": "cash_dividend", "amount": "1.0"}],
                start=_shanghai_day_ns("2026-05-01"), end=_shanghai_day_ns("2026-06-20"),
                source="yahoo", revision=1,
            )

            as_of_d_iso = "2026-06-01T15:00:00+08:00"
            as_of_d1_iso = "2026-06-02T15:00:00+08:00"
            as_of_d2_iso = "2026-06-03T15:00:00+08:00"
            as_of_d_ns = int(datetime(2026, 6, 1, 15, 0, 0, tzinfo=SHANGHAI).timestamp()) * 1_000_000_000
            as_of_d2_ns = int(datetime(2026, 6, 3, 15, 0, 0, tzinfo=SHANGHAI).timestamp()) * 1_000_000_000
            daily = market.research._daily_key(rec)

            # Warm undated cache when close exists
            if close_0602 is not None:
                t_u, _, d_u = market.actions.factors(iid, daily, "XSHG")
                assert len(t_u) == 1 and pytest.approx(d_u.tolist()) == [1.0 - 1.0 / close_0602]

            # D (wide end)
            res_d_wide = await market.public.research({
                "data": "factors", "symbols": [iid],
                "start": "2026-05-29", "end": "2026-06-05", "asOf": as_of_d_iso, "fill": "none",
            })
            assert res_d_wide["rows"] == []
            assert res_d_wide["meta"][0]["problem"] is None

            # D (no end)
            res_d_no_end = await market.public.research({
                "data": "factors", "symbols": [iid],
                "start": "2026-05-29", "asOf": as_of_d_iso, "fill": "none",
            })
            assert res_d_no_end["rows"] == []
            assert res_d_no_end["meta"][0]["problem"] is None

            # D+1 (06-02 close, still before exDate 06-03)
            res_d1 = await market.public.research({
                "data": "factors", "symbols": [iid],
                "start": "2026-05-29", "end": "2026-06-05", "asOf": as_of_d1_iso, "fill": "none",
            })
            assert res_d1["rows"] == []
            assert res_d1["meta"][0]["problem"] is None

            # Direct Actions.factors(as_of=D) and Actions.factor_rows(as_of=D) match and never fail even when 06-02 missing
            assert market.actions.factor_rows(iid, daily, "XSHG", as_of=as_of_d_ns) == []
            t_d, r_d, div_d = market.actions.factors(iid, daily, "XSHG", as_of=as_of_d_ns)
            assert len(t_d) == 0 and len(r_d) == 0 and len(div_d) == 0
            # Exact exDate - 1 ns boundary still excluded; exact exDate boundary included
            assert market.actions.factor_rows(iid, daily, "XSHG", as_of=ex_0603 - 1) == []
            if close_0602 is not None:
                at_ex = market.actions.factor_rows(iid, daily, "XSHG", as_of=ex_0603)
                assert len(at_ex) == 1 and pytest.approx(at_ex[0]["dividendFactor"]) == 1.0 - 1.0 / close_0602

            # Raw announcement query (`data="actions"`) preserves pre-announced visibility at D
            raw_act = await market.public.research({
                "data": "actions", "symbols": [iid],
                "start": "2026-05-29", "end": "2026-06-05", "asOf": as_of_d_iso, "fill": "none",
            })
            a_cols = [c["name"] for c in raw_act["columns"]]
            a_rows = [dict(zip(a_cols, r, strict=True)) for r in raw_act["rows"]]
            assert len(a_rows) == 1
            assert a_rows[0]["exDate"] == "2026-06-03"
            assert a_rows[0]["knownAt"] == "2026-05-31T16:00:00Z"

            # D+2 (06-03): now effective
            res_d2 = await market.public.research({
                "data": "factors", "symbols": [iid],
                "start": "2026-05-29", "end": "2026-06-05", "asOf": as_of_d2_iso, "fill": "none",
            })
            if close_0602 is None:
                assert res_d2["rows"] == []
                assert res_d2["meta"][0]["problem"] is not None
                assert res_d2["meta"][0]["problem"]["code"] == "no_data"
                with pytest.raises(MarketError) as exc_miss:
                    market.actions.factors(iid, daily, "XSHG", as_of=as_of_d2_ns)
                assert exc_miss.value.code == "no_data"
            else:
                assert res_d2["meta"][0]["problem"] is None
                cols = [c["name"] for c in res_d2["columns"]]
                rows = [dict(zip(cols, r, strict=True)) for r in res_d2["rows"]]
                assert len(rows) == 1
                assert rows[0]["exDate"] == "2026-06-03"
                assert rows[0]["basis"] == "computed"
                assert pytest.approx(float(rows[0]["dividendFactor"])) == 1.0 - 1.0 / close_0602
                # Computed factor knownAt must NOT precede the 06-02 reference close (2026-06-02T07:00:00Z)
                assert rows[0]["knownAt"] == "2026-06-02T07:00:00Z"
                t_2, r_2, div_2 = market.actions.factors(iid, daily, "XSHG", as_of=as_of_d2_ns)
                assert r_2.tolist() == [1.0] and pytest.approx(div_2.tolist()) == [1.0 - 1.0 / close_0602]

            # D -> D+2 -> D (re-query D after D+2, both wide end and no end -> still empty, no cache leak)
            res_d_again = await market.public.research({
                "data": "factors", "symbols": [iid],
                "start": "2026-05-29", "end": "2026-06-05", "asOf": as_of_d_iso, "fill": "none",
            })
            assert res_d_again["rows"] == [] and res_d_again["meta"][0]["problem"] is None
            res_d_no_end_again = await market.public.research({
                "data": "factors", "symbols": [iid],
                "start": "2026-05-29", "asOf": as_of_d_iso, "fill": "none",
            })
            assert res_d_no_end_again["rows"] == [] and res_d_no_end_again["meta"][0]["problem"] is None
            return res_d_wide["rows"], res_d_no_end["rows"]
        finally:
            await market.close()

    async def scenario():
        r10 = await run_variant(tmp_path / "p10", 10.0)
        r20 = await run_variant(tmp_path / "p20", 20.0)
        rmiss = await run_variant(tmp_path / "pmiss", None)
        assert r10 == r20 == rmiss == ([], [])

    run(scenario())
