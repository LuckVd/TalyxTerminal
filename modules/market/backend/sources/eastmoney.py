"""Eastmoney A-share research data: Dragon Tiger List (LHB), Margin Trading, and BSE listing fallback.

Rate-limit & timeout invariants:
- ``datacenter-web.eastmoney.com`` is strictly paced to **1 request/second with zero burst**
  (exceeding triggers a ~20-hour IP ban).
- Margin trading (``RPTA_WEB_RZRQ_GGMX``) scans a ~7M-row table and takes 8–9s per query:
  always uses timeout >= 15s (20s default) and pushes code/date filters to the server.
- Dragon Tiger List (``RPT_DAILYBILLBOARD_DETAILSNEW``) uses composite key
  ``(date, code, explanation, tradeId)`` so multiple listing reasons on one day never collide,
  exact to 0.01 CNY, with ``knownAt = T+1 08:00 CST``.
- Margin rows are exact to 1 CNY / 1 share, with ``knownAt = T+1 15:00 CST``.
- BSE listing fallback follows ``push2.eastmoney.com`` -> ``push2delay.eastmoney.com`` 302 redirects.
"""

from __future__ import annotations

import asyncio
import calendar
import time
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .. import calendars
from ..common import NS, MarketError
from .base import Source, Target, coverage, row

DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
BSE_LIST_URL = "https://push2delay.eastmoney.com/api/qt/clist/get"
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CENT = Decimal("0.01")
_ONE = Decimal("1")


def _cst_known_at(trade_day: str, hour: int) -> str:
    """Return epoch nanoseconds (string) for ``T+1 <hour>:00:00 Asia/Shanghai``."""
    d = date.fromisoformat(trade_day[:10]) + timedelta(days=1)
    dt = datetime(d.year, d.month, d.day, hour, 0, 0, tzinfo=_SHANGHAI)
    return str(int(dt.astimezone(UTC).timestamp()) * NS)


def _day_ns(trade_day: str) -> str:
    import numpy as np

    return str(
        int(calendars.local_midnight("XSHG", np.asarray([np.datetime64(trade_day[:10], "D")]))[0])
    )


def _safe_dec(value: Any, default: Decimal | None = None) -> Decimal | None:
    if value is None:
        return default
    raw = str(value).strip()
    if not raw or raw in ("-", "--", "N/A", "null", "None", "NaN", "nan"):
        return default
    try:
        dec = Decimal(raw)
    except (InvalidOperation, ValueError, TypeError):
        return default
    return dec if dec.is_finite() else default


def _quant(value: Any, step: Decimal) -> str | None:
    dec = _safe_dec(value, None)
    if dec is None:
        return None
    return str(dec.quantize(step, rounding=ROUND_HALF_UP))


# ── A-share quarterly reports (业绩报表) as point-in-time ``financials`` ─────────────────────────────────────────
# ``RPT_LICO_FN_CPD`` answers the whole market for one report period in ~13 pages of 500 rows (measured 2026-12-20:
# 6,023 rows for 2025-09-30), so one period costs ~13 requests for every stock at once, where Baostock's quarterly
# APIs answer one stock per request (``股票代码不能为空``) and would need ~100k requests for the CSI 300/500 history.
# Values are cumulative year-to-date as reported; ``knownAt`` is the publication instant (``EITIME`` when present,
# else the announcement date after the close), never the period end; a missing announcement date falls back to the
# statutory deadline (Q1/FY 04-30, H1 08-31, 9M 10-31, after the close). Trailing-twelve-month rows are derived per
# instrument from the year-to-date rows with the publication instant of their latest component.

PERFORMANCE_REPORT = "RPT_LICO_FN_CPD"
PERFORMANCE_PAGE_SIZE = 500
PERFORMANCE_FIRST_PERIOD = "2016-03-31"  # Q1 2016: the earliest period needed for a TTM at Q1 2017
_PERIOD_KIND_BY_MONTH_DAY = {"03-31": "Q1", "06-30": "H1", "09-30": "9M", "12-31": "FY"}
_STATUTORY_DEADLINE = {
    "Q1": (4, 30, 0),
    "H1": (8, 31, 0),
    "9M": (10, 31, 0),
    "FY": (4, 30, 1),
}  # month, day, year offset
_AFTER_CLOSE_HOUR = (
    20  # announcements come out after the close; usable from the next session's close
)

# (metric, report field, unit, currency): year-to-date values stored exactly as the report gives them.
_YTD_METRICS: tuple[tuple[str, str, str, str | None], ...] = (
    ("em:PARENT_NETPROFIT", "PARENT_NETPROFIT", "CNY", "CNY"),  # 归母净利润，累计
    ("em:TOTAL_OPERATE_INCOME", "TOTAL_OPERATE_INCOME", "CNY", "CNY"),  # 营业总收入，累计
    ("em:BASIC_EPS", "BASIC_EPS", "CNY/share", None),  # 每股收益，累计
    ("em:DEDUCT_BASIC_EPS", "DEDUCT_BASIC_EPS", "CNY/share", None),  # 扣非每股收益，累计
    ("em:WEIGHTAVG_ROE", "WEIGHTAVG_ROE", "percent", None),  # 加权平均净资产收益率，累计 %
    ("em:BPS", "BPS", "CNY/share", None),  # 每股净资产（期末）
    ("em:MGJYXJJE", "MGJYXJJE", "CNY/share", None),  # 每股经营现金流量，累计
    ("em:YOYNI", "SJLHZ", "percent", None),  # 净利润同比增长 %
    ("em:YOYOR", "YSTZ", "percent", None),  # 营业总收入同比增长 %
)
# Cumulative metrics that become trailing-twelve-month rows: (ytd metric, ttm metric)
_TTM_METRICS: tuple[tuple[str, str], ...] = (
    ("em:PARENT_NETPROFIT", "em:PARENT_NETPROFIT_TTM"),
    ("em:TOTAL_OPERATE_INCOME", "em:TOTAL_OPERATE_INCOME_TTM"),
    ("em:BASIC_EPS", "em:BASIC_EPS_TTM"),
    ("em:MGJYXJJE", "em:MGJYXJJE_TTM"),
    ("em:WEIGHTAVG_ROE", "em:WEIGHTAVG_ROE_TTM"),
)
TTM_PERIOD_KIND = "TTM"


def performance_report_params(period_end: str, page: int) -> dict[str, str]:
    """Datacenter query for one page of the whole market's reports for the period ending ``period_end``."""
    return {
        "reportName": PERFORMANCE_REPORT,
        "columns": "ALL",
        "pageSize": str(PERFORMANCE_PAGE_SIZE),
        "sortColumns": "SECURITY_CODE",
        "sortTypes": "1",
        "filter": f"(REPORTDATE='{period_end}')",
        "pageNumber": str(page),
        "source": "WEB",
        "client": "WEB",
    }


def report_period_kind(period_end: str) -> str | None:
    return (
        _PERIOD_KIND_BY_MONTH_DAY.get(period_end[5:7] + period_end[7:10])
        if len(period_end) == 10
        else None
    )


def _ns_to_date(moment: int) -> date:
    # integer division on purpose: float ns lose the sub-second part and push ``end - 1`` into the next day
    return datetime.fromtimestamp(moment // NS, tz=_SHANGHAI).date()


def report_periods(start_ns: int | None, end_ns: int | None) -> list[str]:
    """Quarter-end report periods (ISO dates) intersecting ``[start_ns, end_ns)``, from the first covered period."""
    first = date.fromisoformat(PERFORMANCE_FIRST_PERIOD)
    begin = _ns_to_date(start_ns) if start_ns is not None else first
    stop = _ns_to_date(end_ns - 1) if end_ns is not None else date.today()
    begin = max(begin, first)
    periods: list[str] = []
    year, quarter = begin.year, (begin.month - 1) // 3 + 1
    while True:
        month = quarter * 3
        period = date(year, month, calendar.monthrange(year, month)[1])
        if period.isoformat() > stop.isoformat():
            break
        periods.append(period.isoformat())
        year, quarter = (year + 1, 1) if quarter == 4 else (year, quarter + 1)
    return periods


def _performance_key(code: str) -> tuple[str, str]:
    number, _, suffix = str(code or "").strip().upper().partition(".")

    return number, suffix


def _cst_evening_ns(day: date, hour: int = _AFTER_CLOSE_HOUR) -> int:
    return (
        int(datetime(day.year, day.month, day.day, hour, 0, 0, tzinfo=_SHANGHAI).timestamp()) * NS
    )


def financials_known_at(item: dict[str, Any]) -> int | None:
    """Publication instant (ns) of one report row: EITIME, else NOTICE_DATE after the close, else the statutory deadline."""
    for key, evening in (("EITIME", False), ("NOTICE_DATE", True)):
        raw = str(item.get(key) or "").strip()
        if not raw:
            continue
        try:
            if evening:
                return _cst_evening_ns(date.fromisoformat(raw[:10]))
            moment = datetime.fromisoformat(raw[:19]).replace(tzinfo=_SHANGHAI)
            return int(moment.timestamp()) * NS
        except ValueError:
            continue
    kind = report_period_kind(str(item.get("REPORTDATE") or "")[:10])
    if kind is None:
        return None
    period = date.fromisoformat(str(item.get("REPORTDATE"))[:10])
    month, day, offset = _STATUTORY_DEADLINE[kind]
    return _cst_evening_ns(date(period.year + offset, month, day))


def financials_rows(item: dict[str, Any]) -> list[dict[str, Any]]:
    """``financials`` schema rows for one whole-market report row: the year-to-date metrics exactly as reported."""
    period_text = str(item.get("REPORTDATE") or "")[:10]
    kind = report_period_kind(period_text)
    known = financials_known_at(item)
    if kind is None or known is None:
        return []
    period_end = _day_ns(period_text)
    out: list[dict[str, Any]] = []
    for metric, field, unit, currency in _YTD_METRICS:
        value = _safe_dec(item.get(field))
        if value is None:
            continue
        out.append(
            {
                "metric": metric,
                "periodEnd": period_end,
                "periodKind": kind,
                "value": str(value),
                "unit": unit,
                "currency": currency,
                "knownAt": str(known),
                "revision": 0,
                "sourceId": "eastmoney",
            }
        )
    return out


def _prior_periods(period_end: str, kind: str) -> list[str]:
    """The periods whose year-to-date values complete a trailing twelve months ending at ``period_end``."""
    if kind == "FY":
        return []
    year = int(period_end[:4])
    return [f"{year - 1}-12-31", f"{year - 1}{period_end[4:]}"]


def financials_ttm_rows(ytd_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trailing-twelve-month rows per metric and period from one instrument's year-to-date rows.

    TTM(P) = YTD(P) + YTD(FY of the previous year) − YTD(same period last year) for Q1/H1/9M, and TTM(FY) = FY. The
    weighted-average ROE is summed the same way (an approximation that treats the four quarters' average equity as
    equal). A TTM row is only produced when every component is present; its ``knownAt`` is the latest component's, so
    it never becomes visible before the last number it needs was published.
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for ytd_row in ytd_rows:
        by_key[(ytd_row["metric"], str(_period_date(ytd_row)))] = ytd_row
    out: list[dict[str, Any]] = []
    periods = sorted(
        {
            str(_period_date(ytd_row))
            for ytd_row in ytd_rows
            if ytd_row.get("periodKind") in ("Q1", "H1", "9M", "FY")
        }
    )
    for period in periods:
        kind = report_period_kind(period)
        if kind is None:
            continue
        for ytd_metric, ttm_metric in _TTM_METRICS:
            base = by_key.get((ytd_metric, period))
            if base is None:
                continue
            components = [base] + [
                by_key.get((ytd_metric, p)) for p in _prior_periods(period, kind)
            ]
            if any(component is None for component in components):
                continue
            value = _safe_dec(components[0]["value"])
            if kind != "FY":
                # components = [this period, previous fiscal year, same period last year]
                value = (
                    value + _safe_dec(components[1]["value"]) - _safe_dec(components[2]["value"])
                )
            if value is None:
                continue
            out.append(
                {
                    "metric": ttm_metric,
                    "periodEnd": components[0]["periodEnd"],
                    "periodKind": TTM_PERIOD_KIND,
                    "value": str(value),
                    "unit": components[0]["unit"],
                    "currency": components[0]["currency"],
                    "knownAt": str(max(int(component["knownAt"]) for component in components)),
                    "revision": 0,
                    "sourceId": "eastmoney",
                }
            )
    return out


def _period_date(row: dict[str, Any]) -> str:
    return _ns_to_date(int(row["periodEnd"])).isoformat()


def summarize_lhb_seats(
    market: str, buy_seats: list[dict[str, Any]], sell_seats: list[dict[str, Any]]
) -> dict[str, str]:
    """Summarize LHB top-5 seats exact to 0.01 CNY.

    - Shenzhen (``SZ``): deduplicates seats appearing on both buy-5 and sell-5 (buy5 ∪ sell5)
      by seat name/code so each seat's buy and sell amounts are summed once.
    - Shanghai (``SH``): sums top-5 buy seats and top-5 sell seats independently (single-sided).
    """
    zero = Decimal("0")
    if market.upper() == "SZ":
        seen: dict[str, tuple[Decimal, Decimal]] = {}
        for item in (*buy_seats, *sell_seats):
            key = str(
                item.get("seatId")
                or item.get("OPERATEDEPT_CODE")
                or item.get("OPERATEDEPT_NAME")
                or item.get("seat")
                or ""
            )
            buy = (
                _safe_dec(item.get("buy") if item.get("buy") is not None else item.get("BUY"), zero)
                or zero
            )
            sell = (
                _safe_dec(
                    item.get("sell") if item.get("sell") is not None else item.get("SELL"), zero
                )
                or zero
            )
            if key not in seen:
                seen[key] = (buy, sell)
            else:
                prev_b, prev_s = seen[key]
                seen[key] = (max(prev_b, buy), max(prev_s, sell))
        total_buy = sum((b for b, _ in seen.values()), zero)
        total_sell = sum((s for _, s in seen.values()), zero)
    else:
        total_buy = sum(
            (
                _safe_dec(item.get("buy") if item.get("buy") is not None else item.get("BUY"), zero)
                or zero
                for item in buy_seats[:5]
            ),
            zero,
        )
        total_sell = sum(
            (
                _safe_dec(
                    item.get("sell") if item.get("sell") is not None else item.get("SELL"), zero
                )
                or zero
                for item in sell_seats[:5]
            ),
            zero,
        )
    net = total_buy - total_sell
    return {
        "buyAmount": str(total_buy.quantize(_CENT, rounding=ROUND_HALF_UP)),
        "sellAmount": str(total_sell.quantize(_CENT, rounding=ROUND_HALF_UP)),
        "netAmount": str(net.quantize(_CENT, rounding=ROUND_HALF_UP)),
    }


def parse_dragon_tiger(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``RPT_DAILYBILLBOARD_DETAILSNEW`` JSON payload with composite deduplication."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    seen: set[tuple[str, str, str, str]] = set()
    rows: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_date = str(item.get("TRADE_DATE") or "")[:10]
        secucode = str(item.get("SECUCODE") or "").strip().upper()
        if not secucode and item.get("SECURITY_CODE"):
            mkt = str(item.get("MARKET") or "").strip().upper()
            secucode = f"{item['SECURITY_CODE']}.{mkt}" if mkt else str(item["SECURITY_CODE"])
        explanation = str(item.get("EXPLANATION") or "").strip()
        trade_id = str(item.get("TRADE_ID") or "").strip()
        if len(raw_date) != 10 or not secucode:
            continue
        key = (raw_date, secucode, explanation, trade_id)
        if key in seen:
            continue
        seen.add(key)
        buy_amt = (
            item.get("BILLBOARD_BUY_AMT")
            if item.get("BILLBOARD_BUY_AMT") is not None
            else item.get("SUM_BUY_AMT")
        )
        sell_amt = (
            item.get("BILLBOARD_SELL_AMT")
            if item.get("BILLBOARD_SELL_AMT") is not None
            else item.get("SUM_SELL_AMT")
        )
        net_amt = (
            item.get("BILLBOARD_NET_AMT")
            if item.get("BILLBOARD_NET_AMT") is not None
            else item.get("NET_BS_AMT")
        )
        deal_amt = item.get("BILLBOARD_DEAL_AMT")
        rows.append(
            {
                "date": _day_ns(raw_date),
                "code": secucode,
                "tradeId": trade_id or None,
                "reason": explanation,
                "buyAmount": _quant(buy_amt, _CENT),
                "sellAmount": _quant(sell_amt, _CENT),
                "netAmount": _quant(net_amt, _CENT),
                "dealAmount": _quant(deal_amt, _CENT),
                "close": _quant(item.get("CLOSE_PRICE"), _CENT),
                "changePct": _quant(item.get("CHANGE_RATE"), _CENT),
                "turnoverRate": _quant(item.get("TURNOVERRATE"), _CENT),
                "knownAt": _cst_known_at(raw_date, 8),
            }
        )
    return rows


def parse_margin(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``RPTA_WEB_RZRQ_GGMX`` JSON payload exact to 1 CNY / 1 share."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    seen: set[tuple[str, str]] = set()
    rows: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        raw_date = str(item.get("DATE") or "")[:10]
        secucode = str(item.get("SECUCODE") or "").strip().upper()
        if not secucode and item.get("SCODE"):
            secucode = str(item["SCODE"]).strip()
        if len(raw_date) != 10 or not secucode:
            continue
        key = (raw_date, secucode)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "date": _day_ns(raw_date),
                "code": secucode,
                "financingBalance": _quant(item.get("RZYE"), _ONE),
                "financingBuy": _quant(item.get("RZMRE"), _ONE),
                "financingRepay": _quant(item.get("RZCHE"), _ONE),
                "financingNetBuy": _quant(item.get("RZJME"), _ONE),
                "lendingVolume": _quant(item.get("RQYL"), _ONE),
                "lendingBalance": _quant(item.get("RQYE"), _ONE),
                "lendingSell": _quant(item.get("RQMCL"), _ONE),
                "lendingRepay": _quant(item.get("RQCHL"), _ONE),
                "lendingNetSell": _quant(item.get("RQJMG"), _ONE),
                "totalBalance": _quant(item.get("RZRQYE"), _ONE),
                "knownAt": _cst_known_at(raw_date, 15),
            }
        )
    return rows


def parse_bse_listings(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney BSE stock list (``push2delay``) into Market listing candidates."""
    diff = ((payload or {}).get("data") or {}).get("diff")
    if isinstance(diff, dict):
        items = list(diff.values())
    elif isinstance(diff, list):
        items = diff
    else:
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("f12") or "").strip()
        name = str(item.get("f14") or "").strip()
        if not code or not code.isdigit():
            continue
        if not code.startswith(("92", "8", "4")):
            continue
        out.append(
            {
                "type": "listing",
                "market": "CN",
                "code": f"{code}.BJ",
                "name": name or None,
                "assetClass": "equity",
                "securityType": "common_stock",
                "currency": "CNY",
                "mic": "XBSE",
                "calendarId": "XSHG",
            }
        )
    return out


class EastmoneySource(Source):
    """Eastmoney A-share Dragon Tiger List, Margin Trading, BSE listings and quarterly reports (financials)."""

    id = "eastmoney"
    catalog_family = "bse_listings"
    descriptor = {
        "name": "Eastmoney",
        "sourceIds": ["eastmoney"],
        "kinds": ["listings", "dragon_tiger", "margin", "financials"],
        "assetClasses": ["equity"],
        "credentials": "none",
        "paid": False,
        "supports": ["catalog", "research"],
    }

    datacenter_url = DATACENTER_URL
    bse_list_url = BSE_LIST_URL
    datacenter_interval_seconds = 1.0  # strict 1 req/s, zero burst
    margin_timeout_seconds = 20.0  # >= 15s for 7M-row RPTA_WEB_RZRQ_GGMX

    def __init__(self, market):
        super().__init__(market)
        self._dc_lock = asyncio.Lock()
        self._last_dc_at = 0.0
        # period end -> (SECURITY_CODE, suffix) -> report row; whole-market pages are shared by every instrument
        self._performance: dict[str, dict[str, dict[str, Any]]] = {}

    async def describe(self, source_id: str) -> dict:
        cn_eq = {"markets": ["CN"], "assetClasses": ["equity"]}
        return coverage(
            [
                row(cn_eq, "listings"),
                row(cn_eq, "dragon_tiger", point_in_time=True),
                row(cn_eq, "margin", point_in_time=True),
                row(cn_eq, "financials", [("1d", PERFORMANCE_FIRST_PERIOD, 1)], point_in_time=True),
            ],
            concurrency=1,
            rpm=60,
        )

    async def _dc_json(self, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """Strictly serialized 1 req/s no-burst request to ``datacenter-web.eastmoney.com``."""
        async with self._dc_lock:
            now_mono = time.monotonic()
            wait = self.datacenter_interval_seconds - (now_mono - self._last_dc_at)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_dc_at = time.monotonic()
            return await self.egress.json(
                self.id, self.datacenter_url, params=params, timeout=timeout
            )

    async def catalog(
        self, source_id: str, scope: dict, environment: str, cursor: str | None
    ) -> tuple[list[dict], str | None]:
        params = {
            "pn": "1",
            "pz": "500",
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fid": "f12",
            "fs": "m:0+t:81+s:2048",
            "fields": "f12,f14",
        }
        payload = await self.egress.json(self.id, self.bse_list_url, params=params, timeout=20)
        return parse_bse_listings(payload), None

    async def _dc_pages(
        self, base_params: dict[str, Any], *, timeout: float, max_pages: int = 100
    ) -> list[dict[str, Any]]:
        """Fetch every page of a datacenter-web report using ``result.pages``."""
        all_items: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            payload = await self._dc_json({**base_params, "pageNumber": str(page)}, timeout=timeout)
            result = payload.get("result") if isinstance(payload, dict) else None
            data = (result or {}).get("data") if isinstance(result, dict) else None
            if not isinstance(data, list) or not data:
                break
            all_items.extend(data)
            total_pages = int((result or {}).get("pages") or 1)
            if page >= total_pages:
                break
            page += 1
        return all_items

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict]:
        code = target.code_at()
        number = code.split(".", 1)[0]
        if kind == "dragon_tiger":
            items = await self._dc_pages(
                {
                    "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
                    "columns": "ALL",
                    "pageSize": "500",
                    "sortColumns": "TRADE_DATE",
                    "sortTypes": "-1",
                    "filter": f'(SECURITY_CODE="{number}")',
                },
                timeout=15.0,
            )
            return parse_dragon_tiger({"result": {"data": items}})
        if kind == "margin":
            items = await self._dc_pages(
                {
                    "reportName": "RPTA_WEB_RZRQ_GGMX",
                    "columns": "ALL",
                    "pageSize": "500",
                    "sortColumns": "DATE",
                    "sortTypes": "-1",
                    "filter": f'(SCODE="{number}")',
                },
                timeout=self.margin_timeout_seconds,
            )
            return parse_margin({"result": {"data": items}})
        if kind == "financials":
            raise MarketError(
                "unsupported",
                t("Eastmoney gives {kind} only in parts", kind=kind),
                source_id=self.id,
            )
        raise MarketError(
            "unsupported", t("Eastmoney does not provide {kind}", kind=kind), source_id=self.id
        )

    def research_parts(
        self, source_id: str, target, kind: str, start: int | None, end: int | None
    ) -> list[str] | None:
        """Quarterly reports come per report period: one part (≈13 shared requests) per period in [start, end)."""
        if kind != "financials":
            return None
        return report_periods(start, end)

    async def research_part(self, source_id: str, target, kind: str, part: str) -> list[dict]:
        if kind != "financials":
            raise MarketError(
                "unsupported", t("Eastmoney does not provide {kind}", kind=kind), source_id=self.id
            )
        code = target.code_at()
        key = _performance_key(code)
        rows: list[dict[str, Any]] = []
        # The year-to-date rows of this period plus the two periods that complete its trailing twelve months.
        kind_of_part = report_period_kind(part)
        needed = _prior_periods(part, kind_of_part) + [part] if kind_of_part else [part]
        items: list[dict[str, Any]] = []
        for period in needed:
            item = (await self._performance_report(period)).get(key)
            if item is not None:
                items.append(item)
        for item in items:
            rows.extend(financials_rows(item))
        rows.extend(
            financials_ttm_rows([row for row in rows if row["periodKind"] != TTM_PERIOD_KIND])
        )
        return [row for row in rows if _period_date(row) == part]

    async def _performance_report(self, period_end: str) -> dict[str, dict[str, Any]]:
        """The whole market's report rows for one period, keyed by (code number, suffix); fetched once per process."""
        cached = self._performance.get(period_end)
        if cached is not None:
            return cached
        items = await self._dc_pages(performance_report_params(period_end, 1), timeout=15.0)
        table: dict[str, dict[str, Any]] = {}
        for item in items:
            table[_performance_key(str(item.get("SECUCODE") or ""))] = item
        self._performance[period_end] = table
        return table
