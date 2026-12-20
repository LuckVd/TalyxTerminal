"""Point-in-time A-share quarterly reports as ``financials``: Eastmoney 业绩报表 mapping, TTM derivation and the
source's per-period research parts (Route B, QAC-998, 2026-12-20)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from modules.market.backend.common import MarketError
from modules.market.backend.sources.eastmoney import (
    PERFORMANCE_FIRST_PERIOD,
    TTM_PERIOD_KIND,
    EastmoneySource,
    _day_ns,
    _performance_key,
    _prior_periods,
    financials_known_at,
    financials_rows,
    financials_ttm_rows,
    performance_report_params,
    report_period_kind,
    report_periods,
)

SH = ZoneInfo("Asia/Shanghai")
NS = 1_000_000_000


def _ns(y, m, d, h=0, minute=0, second=0):
    return int(datetime(y, m, d, h, minute, second, tzinfo=SH).timestamp()) * NS


def period_of(row):
    return datetime.fromtimestamp(int(row["periodEnd"]) // NS, tz=SH).date().isoformat()


def _row(**overrides):
    row = {
        "SECURITY_CODE": "600000",
        "SECUCODE": "600000.SH",
        "REPORTDATE": "2025-09-30 00:00:00",
        "NOTICE_DATE": "2025-10-25 00:00:00",
        "EITIME": "2025-10-24 19:32:01",
        "BASIC_EPS": 1.87,
        "DEDUCT_BASIC_EPS": None,
        "TOTAL_OPERATE_INCOME": 100668000000,
        "PARENT_NETPROFIT": 38339000000,
        "WEIGHTAVG_ROE": 8.28,
        "BPS": 23.084458414923,
        "MGJYXJJE": 3.699010615274,
        "SJLHZ": 25.0139,
        "YSTZ": -9.7811474969,
    }
    row.update(overrides)
    return row


def test_known_at_prefers_publication_instant_then_announcement_evening_then_statutory_deadline():
    assert financials_known_at(_row()) == _ns(2025, 10, 24, 19, 32, 1)  # EITIME wins, to the second
    assert financials_known_at(_row(EITIME=None)) == _ns(
        2025, 10, 25, 20
    )  # announcement date, after the close
    nine_months = {"EITIME": None, "NOTICE_DATE": None, "REPORTDATE": "2025-09-30 00:00:00"}
    assert financials_known_at(_row(**nine_months)) == _ns(2025, 10, 31, 20)
    assert financials_known_at(
        _row(EITIME=None, NOTICE_DATE=None, REPORTDATE="2025-12-31 00:00:00")
    ) == _ns(2026, 4, 30, 20)
    assert financials_known_at(
        _row(EITIME=None, NOTICE_DATE=None, REPORTDATE="2025-06-30 00:00:00")
    ) == _ns(2025, 8, 31, 20)
    assert financials_known_at(
        _row(EITIME=None, NOTICE_DATE=None, REPORTDATE="2025-03-31 00:00:00")
    ) == _ns(2025, 4, 30, 20)
    # never the period end; an unparsable instant falls through to the next rule; an unknown period kind is dropped
    assert financials_known_at(
        _row(EITIME="garbage", NOTICE_DATE=None, REPORTDATE="2025-09-30 00:00:00")
    ) == _ns(2025, 10, 31, 20)
    assert (
        financials_known_at(_row(EITIME=None, NOTICE_DATE=None, REPORTDATE="2025-08-30 00:00:00"))
        is None
    )


def test_financials_rows_are_year_to_date_exactly_as_reported():
    rows = financials_rows(_row())
    by_metric = {r["metric"]: r for r in rows}
    assert set(by_metric) == {
        "em:PARENT_NETPROFIT",
        "em:TOTAL_OPERATE_INCOME",
        "em:BASIC_EPS",
        "em:WEIGHTAVG_ROE",
        "em:BPS",
        "em:MGJYXJJE",
        "em:YOYNI",
        "em:YOYOR",
    }  # DEDUCT_BASIC_EPS is None → no row
    assert by_metric["em:PARENT_NETPROFIT"]["value"] == "38339000000"
    assert (
        by_metric["em:YOYNI"]["value"] == "25.0139" and by_metric["em:YOYNI"]["unit"] == "percent"
    )
    assert (
        by_metric["em:BPS"]["unit"] == "CNY/share"
        and by_metric["em:PARENT_NETPROFIT"]["currency"] == "CNY"
    )
    assert all(r["periodKind"] == "9M" and r["periodEnd"] == _day_ns("2025-09-30") for r in rows)
    assert all(
        r["knownAt"] == str(_ns(2025, 10, 24, 19, 32, 1)) and r["revision"] == 0 for r in rows
    )
    assert financials_rows(_row(REPORTDATE="2025-08-30 00:00:00")) == []


def _ytd(metric, period, kind, value, known_day):
    return {
        "metric": metric,
        "periodEnd": _day_ns(period),
        "periodKind": kind,
        "value": str(value),
        "unit": "CNY",
        "currency": "CNY",
        "knownAt": str(_ns(*known_day, 20)),
        "revision": 0,
    }


def test_ttm_rows_compose_from_ytd_and_take_the_latest_component_known_at():
    rows = [
        _ytd("em:PARENT_NETPROFIT", "2024-12-31", "FY", 100, (2025, 3, 28)),
        _ytd("em:PARENT_NETPROFIT", "2025-03-31", "Q1", 30, (2025, 4, 29)),
        _ytd("em:PARENT_NETPROFIT", "2024-03-31", "Q1", 20, (2024, 4, 27)),
        _ytd("em:PARENT_NETPROFIT", "2024-06-30", "H1", 40, (2024, 8, 30)),
        _ytd("em:PARENT_NETPROFIT", "2025-06-30", "H1", 65, (2025, 8, 27)),
        _ytd(
            "em:PARENT_NETPROFIT", "2025-09-30", "9M", 90, (2025, 10, 30)
        ),  # no 9M 2024 → no TTM for 9M
    ]
    np_ttm = {
        period_of(r): r
        for r in financials_ttm_rows(rows)
        if r["metric"] == "em:PARENT_NETPROFIT_TTM"
    }
    assert set(np_ttm) == {"2024-12-31", "2025-03-31", "2025-06-30"}
    assert np_ttm["2024-12-31"]["value"] == "100"  # FY passes through
    assert np_ttm["2025-03-31"]["value"] == "110"  # 30 + 100 − 20
    assert np_ttm["2025-06-30"]["value"] == "125"  # 65 + 100 − 40
    assert np_ttm["2025-06-30"]["knownAt"] == str(_ns(2025, 8, 27, 20))  # latest component
    assert np_ttm["2025-03-31"]["periodKind"] == TTM_PERIOD_KIND
    assert _prior_periods("2025-06-30", "H1") == ["2024-12-31", "2024-06-30"]
    assert _prior_periods("2025-12-31", "FY") == []


def test_report_periods_are_clipped_to_the_first_covered_period_and_end_exclusive():
    assert report_periods(_ns(2015, 1, 1), _ns(2017, 3, 31)) == [
        "2016-03-31",
        "2016-06-30",
        "2016-09-30",
        "2016-12-31",
    ]
    assert report_periods(None, None)[0] == PERFORMANCE_FIRST_PERIOD == "2016-03-31"
    assert report_periods(_ns(2025, 1, 15), _ns(2025, 12, 31)) == [
        "2025-03-31",
        "2025-06-30",
        "2025-09-30",
    ]
    assert report_period_kind("2025-09-30") == "9M" and report_period_kind("2025-12-31") == "FY"
    assert report_period_kind("x") is None
    assert _performance_key("000001.SZ") == ("000001", "SZ")
    params = performance_report_params("2025-09-30", 2)
    assert params["filter"] == "(REPORTDATE='2025-09-30')" and params["pageNumber"] == "2"


class _FakeEgress:
    def __init__(self, pages: dict[str, list[dict]]):
        self.pages = pages
        self.calls: list[tuple[str, dict]] = []

    async def json(self, source_id, url, *, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        items = self.pages.get(params["filter"]) or []
        page = int(params["pageNumber"])
        return {
            "success": True,
            "result": {
                "pages": max(1, -(-len(items) // 500)),
                "data": items[(page - 1) * 500 : page * 500],
            },
        }


def _source(pages):
    source = object.__new__(EastmoneySource)
    source.market = SimpleNamespace(egress=None)
    source.settings = {}
    source.egress = _FakeEgress(pages)
    source._dc_lock = asyncio.Lock()
    source._last_dc_at = 0.0
    source._performance = {}
    source.datacenter_interval_seconds = 0.0
    return source


def test_research_parts_and_part_share_market_pages_across_instruments():
    items_2024 = [
        _row(
            REPORTDATE="2024-12-31 00:00:00",
            NOTICE_DATE="2025-03-29 00:00:00",
            EITIME="2025-03-28 19:46:39",
            PARENT_NETPROFIT=45257000000,
            BASIC_EPS=1.36,
            MGJYXJJE=2.0,
            WEIGHTAVG_ROE=6.5,
            BPS=22.0,
            SJLHZ=5.0,
            YSTZ=1.0,
        ),
        _row(SECUCODE="000001.SZ", SECURITY_CODE="000001", REPORTDATE="2024-12-31 00:00:00"),
    ]
    items_2025q1 = [
        _row(
            REPORTDATE="2025-03-31 00:00:00",
            NOTICE_DATE="2025-04-29 00:00:00",
            EITIME="2025-04-29 19:16:00",
            PARENT_NETPROFIT=14320000000,
            BASIC_EPS=0.45,
            MGJYXJJE=1.1,
            WEIGHTAVG_ROE=2.0,
            BPS=22.64,
            SJLHZ=-1.0,
            YSTZ=-3.0,
        ),
    ]
    items_2024q1 = [
        _row(
            REPORTDATE="2024-03-31 00:00:00",
            NOTICE_DATE="2024-04-30 00:00:00",
            EITIME=None,
            PARENT_NETPROFIT=10000000000,
            BASIC_EPS=0.32,
            MGJYXJJE=0.9,
            WEIGHTAVG_ROE=1.5,
            BPS=21.0,
            SJLHZ=-5.0,
            YSTZ=-2.0,
        ),
    ]
    source = _source(
        {
            "(REPORTDATE='2025-03-31')": items_2025q1,
            "(REPORTDATE='2024-12-31')": items_2024,
            "(REPORTDATE='2024-03-31')": items_2024q1,
        }
    )
    target = SimpleNamespace(code_at=lambda: "600000.SH")
    assert (
        source.research_parts("eastmoney", target, "financials", None, None)[0]
        == PERFORMANCE_FIRST_PERIOD
    )
    assert source.research_parts("eastmoney", target, "margin", None, None) is None
    with pytest.raises(MarketError):
        asyncio.run(source.research("eastmoney", target, "financials"))

    async def scenario():
        rows_q1 = await source.research_part("eastmoney", target, "financials", "2025-03-31")
        # the FY2024 and Q1 2024 periods were pulled to complete the TTM, each exactly once
        requests = [c[1]["filter"] for c in source.egress.calls]
        assert requests.count("(REPORTDATE='2025-03-31')") == 1
        assert requests.count("(REPORTDATE='2024-12-31')") == 1
        assert requests.count("(REPORTDATE='2024-03-31')") == 1
        # a second instrument in the same period is served from the shared page cache: no new request
        before = len(source.egress.calls)
        other = SimpleNamespace(code_at=lambda: "000001.SZ")
        rows_other = await source.research_part("eastmoney", other, "financials", "2025-03-31")
        assert len(source.egress.calls) == before and rows_other == []
        return rows_q1

    rows = asyncio.run(scenario())
    metrics = {(r["metric"], r["periodKind"]) for r in rows}
    assert ("em:PARENT_NETPROFIT", "Q1") in metrics and (
        "em:PARENT_NETPROFIT_TTM",
        TTM_PERIOD_KIND,
    ) in metrics
    np_ttm = next(r for r in rows if r["metric"] == "em:PARENT_NETPROFIT_TTM")
    # 14.32B + 45.257B − 10.0B = 49.577B, known only once the Q1 2025 report is out (2025-04-29 19:16)
    assert np_ttm["value"] == "49577000000" and np_ttm["knownAt"] == str(_ns(2025, 4, 29, 19, 16))
    assert all(period_of(r) == "2025-03-31" for r in rows)
    # BPS is a period-end level, not year-to-date, so it has no TTM row
    assert not any(r["metric"] == "em:BPS_TTM" for r in rows)


def test_backfill_document_shape_matches_market_store(tmp_path):
    """The standalone backfill writes the exact document shape Market's DocumentStore keeps for stored kinds."""
    from modules.market.backend.store import DocumentStore

    store = DocumentStore(tmp_path, "financials")
    store.write(
        "vi2_x",
        {"source": "eastmoney", "fetchedAt": 1, "rows": financials_rows(_row()), "revision": 1},
    )
    doc = json.loads((tmp_path / "financials" / "vi2_x.json").read_text(encoding="utf-8"))
    assert set(doc) == {"source", "fetchedAt", "rows", "revision"} and doc["rows"][0][
        "metric"
    ].startswith("em:")
