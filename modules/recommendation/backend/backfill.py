"""Overnight gap backfill helpers for the daily watch module.

The scheduler is the only place in this module that actively asks Market to fetch missing data, and it does so
strictly through the public ``market.fetch`` action (``fill="none"`` remains the rule for every read, dashboard
view, history replay and the pure compute engine). Asia/Shanghai calendar days drive the schedule: after a trading
day D closes, the first natural day (including Saturday for Friday's data) retries at 02:00, 04:00 and 07:00, then
a daily patrol keeps chasing the last five trading days. Targets are persisted by ``DeskStore`` so a restart catches
tasks whose time has passed; an active identical download is never started twice.
"""
from __future__ import annotations

import asyncio
import calendar
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .domain import DomainError
from .recipes import DailyWatchRecipe, pool_index_symbols

SH = ZoneInfo("Asia/Shanghai")
BACKFILL_FIRST_DAY_TIMES = ((2, 0), (4, 0), (7, 0))
DAILY_PATROL_HOUR = 7
DAILY_PATROL_DAYS = 7
TRACKING_TRADING_DAYS = 5
FETCH_TIMEOUT_SECONDS = 600

FIELD_TO_KIND = {
    "bars": {"kind": "bars", "timeframe": "1d"},
    "actions": {"kind": "actions"},
    "factors": {"kind": "factors"},
    "classification": {"kind": "classification"},
    "industry": {"kind": "classification"},
    "shares": {"kind": "shares"},
    "identity": {"kind": "members"},
}
RESEARCH_FIELDS = {"actions", "factors", "classification", "industry", "shares"}


def now_local() -> datetime:
    return datetime.now(UTC).astimezone(SH)


def _as_local(now: datetime | None) -> datetime:
    if now is None:
        return now_local()
    if now.tzinfo is None:
        return now.replace(tzinfo=SH)
    return now.astimezone(SH)


def _schedule_slots(day: date) -> list[datetime]:
    """All scheduled backfill moments: D+1 02:00/04:00/07:00, then a daily 07:00 patrol.

    The patrol keeps running across long holidays until the caller's five-trading-day limit drops the target;
    daily frequency is preserved so an unfinished holiday target is not hammered every poll.
    """
    first = day + timedelta(days=1)
    slots = [datetime(first.year, first.month, first.day, hour, minute, tzinfo=SH)
             for hour, minute in BACKFILL_FIRST_DAY_TIMES]
    for offset in range(2, 60):
        patrol_day = day + timedelta(days=offset)
        slots.append(datetime(patrol_day.year, patrol_day.month, patrol_day.day,
                              DAILY_PATROL_HOUR, 0, tzinfo=SH))
    return slots


def backfill_schedule_for(day: date, now: datetime | None = None) -> dict[str, Any]:
    """Return the next scheduled backfill moment for a target trading day D (daily patrol never returns None)."""
    current = _as_local(now)
    slots = _schedule_slots(day)
    upcoming = [moment for moment in slots if moment > current]
    if not upcoming:
        # Extremely late target beyond the generated 60-day horizon: continue the daily 07:00 patrol.
        patrol_day = current.date() + (timedelta(days=0) if current.hour < DAILY_PATROL_HOUR else timedelta(days=1))
        upcoming = [datetime(patrol_day.year, patrol_day.month, patrol_day.day,
                             DAILY_PATROL_HOUR, 0, tzinfo=SH)]
    chosen = upcoming[0]
    relative_day = (chosen.date() - day).days
    label = (f"{chosen.strftime('%H:%M')}"
             if relative_day == 1 and (chosen.hour, chosen.minute) in BACKFILL_FIRST_DAY_TIMES
             else f"{chosen.strftime('%Y-%m-%d %H:%M')}")
    return {"nextAt": chosen.isoformat(timespec="seconds"), "label": label, "slots": slots}


def next_backfill_at(day: date, now: datetime | None = None) -> str | None:
    return backfill_schedule_for(day, now)["nextAt"]


def next_backfill_iso(day: date, now: datetime | None = None) -> str | None:
    return next_backfill_at(day, now)


def _ms(moment: datetime) -> int:
    return int(moment.astimezone(UTC).timestamp() * 1000)


def schedule_ms(day: date, now: datetime | None = None) -> int:
    value = next_backfill_at(day, now)
    assert value is not None
    return _ms(datetime.fromisoformat(value))


def due_ms_on_discovery(day: date, now: datetime | None = None, *, attempts: int = 0,
                        last_attempt_ms: int | None = None) -> int:
    """Next attempt timestamp when a target is created/upserted.

    If the service was offline across a scheduled slot (e.g. D+1 02:00) and this target has never been attempted,
    catch up immediately instead of waiting for the next 04:00 slot; otherwise fall back to the next future slot.
    """
    current = _as_local(now)
    now_ms = _ms(current)
    if attempts == 0 and last_attempt_ms is None:
        missed = any(_ms(slot) <= now_ms for slot in _schedule_slots(day)[:3])
        if missed:
            return now_ms
    return schedule_ms(day, current)


def _research_window(day: date) -> tuple[date, date]:
    """Stable lookback window for research documents so adjacent trading days share one Market job key.

    The window intentionally covers two calendar years and ends on the quarter boundary containing ``day``. Rows are
    always filtered by ``knownAt``/``asOf`` on read, so a wider stable fetch window never leaks future information.
    """
    start = date(day.year - 2, 1, 1)
    quarter_end_month = ((day.month - 1) // 3 + 1) * 3
    end = date(day.year, quarter_end_month, calendar.monthrange(day.year, quarter_end_month)[1])
    return start, end


def build_fetch_requests(recipe: DailyWatchRecipe, day: date,
                         missing_stocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group missing stocks/fields into the smallest public ``market.fetch`` requests.

    Bars are requested only for the missing trading day; research kinds need their lookback documents. Different
    fields (and the bar day vs research lookback) are separate requests, so a stock missing bars never pulls another
    stock's 400-day shares history and vice versa.
    """
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in missing_stocks or []:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or item.get("code")
        fields = [f for f in item.get("fields") or [] if isinstance(f, str)]
        if not fields:
            fields = ["bars", "actions"]
        for field_name in fields:
            if field_name == "identity":
                continue
            kind = FIELD_TO_KIND.get(field_name)
            if kind is None:
                kind = FIELD_TO_KIND.get("bars")
            assert kind is not None
            research = field_name in RESEARCH_FIELDS
            if research:
                start_day, end_day = _research_window(day)
            else:
                start_day = end_day = day
            range_key = "research" if research else "day"
            group_key = (kind["kind"], str(kind.get("timeframe") or ""), range_key)
            group = groups.get(group_key)
            if group is None:
                group = {"data": [dict(kind)], "start": start_day.isoformat(), "end": end_day.isoformat(),
                         "symbols": []}
                groups[group_key] = group
            if isinstance(symbol, str) and symbol and symbol not in group["symbols"]:
                group["symbols"].append(symbol)
    requests: list[dict[str, Any]] = []
    quant_symbols = [symbol for symbol in (getattr(recipe, "quant_symbols", ()) or ()) if isinstance(symbol, str) and symbol]
    index_symbols = pool_index_symbols(recipe.index_symbol)
    for group in groups.values():
        req = {k: v for k, v in group.items() if k != "symbols"}
        if group["symbols"]:
            req["symbols"] = group["symbols"]
        elif index_symbols:
            # Composite pools (000906.SH = 000300.SH ∪ 000905.SH) have no fetchable index document in Market:
            # pull each component index's members instead of emitting an invalid 000906.SH fetch request.
            for symbol in index_symbols:
                requests.append({
                    **req,
                    "index": {"symbol": symbol, "at": day.isoformat()},
                    "billing": "free", "environment": "production",
                })
            continue
        elif quant_symbols:
            req["symbols"] = list(quant_symbols)
        else:
            continue
        req["billing"] = "free"
        req["environment"] = "production"
        requests.append(req)
    if not requests:
        # No resolvable per-stock fields: fetch the index day (bars + actions) or the fixed symbol pool as the
        # general clue/repair. Never emit a target-less market.fetch request.
        if not index_symbols and not quant_symbols:
            return []
        base: dict[str, Any] = {
            "data": [{"kind": "bars", "timeframe": "1d"}, {"kind": "actions"}],
            "start": day.isoformat(), "end": day.isoformat(), "billing": "free",
            "environment": "production",
        }
        if index_symbols:
            for symbol in index_symbols:
                requests.append({**base, "index": {"symbol": symbol, "at": day.isoformat()}})
        else:
            requests.append({**base, "symbols": list(quant_symbols)})
    return requests


def build_fetch_request(recipe: DailyWatchRecipe, day: date,
                        missing_stocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Backward-compatible name: returns the grouped request list (one request per field/date group)."""
    return build_fetch_requests(recipe, day, missing_stocks)


def _describe_fetch_error(exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "code", None) or type(exc).__name__
    message = getattr(exc, "message", None) or str(exc)
    if code in {"payment_required"}:
        friendly = "当前行情来源需要付费，未执行收费取数；请在行情模块中启用可用的免费来源或手动补齐。"
    elif code in {"forbidden", "unauthorized", "permission_denied", "access_denied"}:
        friendly = "缺少行情取数权限，请在行情模块中检查来源授权后手动补齐。"
    elif code in {"unsupported", "not_found", "invalid_input"}:
        friendly = "行情来源不支持该指数或数据类型的自动补采，请在行情模块中手动补齐。"
    elif code in {"insufficient_space"}:
        friendly = "行情数据盘空间不足，无法自动补采，请清理空间后手动补齐。"
    else:
        friendly = f"自动补采失败（{code}）：{message}"
    return {"ok": False, "code": str(code), "message": friendly}


async def fetch_missing(source: Any, recipe: DailyWatchRecipe, day: date,
                        missing_stocks: list[dict[str, Any]], *, timeout: float = FETCH_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Ask Market's public ``market.fetch`` for each grouped missing request and await completion."""
    requests = build_fetch_requests(recipe, day, missing_stocks)
    fetch_fn = getattr(source, "fetch_gap", None)
    client = getattr(source, "client", None)
    job_ids: list[str] = []
    completed_rows = 0
    for request in requests:
        try:
            if callable(fetch_fn):
                result = await asyncio.wait_for(fetch_fn(request), timeout=timeout)
            elif client is not None and callable(getattr(client, "fetch", None)):
                workspace = getattr(source, "workspace", None)
                result = await asyncio.wait_for(client.fetch(request, workspace=workspace), timeout=timeout)
            else:
                return {"ok": False, "code": "fetch_unsupported",
                        "message": "当前行情来源没有提供公开的 market.fetch 取数入口，请前往行情模块手动补齐。",  # i18n: ignore
                        "requests": requests}
        except TimeoutError:
            return {"ok": False, "code": "fetch_timeout", "message": "行情补采超时，将在下一次补采时间重试。",  # i18n: ignore
                    "requests": requests, "jobIds": job_ids}
        except DomainError as exc:
            return {**_describe_fetch_error(exc), "requests": requests, "jobIds": job_ids}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return {**_describe_fetch_error(exc), "requests": requests, "jobIds": job_ids}
        if not isinstance(result, dict):
            return {"ok": False, "code": "fetch_invalid_response", "message": "行情模块返回了无法识别的补采结果。",
                    "requests": requests, "jobIds": job_ids}
        state = result.get("state")
        failures = result.get("failures") or []
        failure_count = result.get("failureCount")
        terminal_error_states = {"interrupted", "cancelled", "failed"}
        if result.get("taskId") and state not in terminal_error_states | {"completed"}:
            return {"ok": False, "code": "fetch_not_completed",
                    "message": t("Market backfill is still running; it will retry at the next backfill time."),
                    "taskId": result.get("taskId"), "jobIds": job_ids, "requests": requests}
        if state in terminal_error_states:
            error = result.get("error")
            error_code = result.get("errorCode")
            if isinstance(error, dict) and error.get("code"):
                error_code = error_code or error.get("code")
            return {"ok": False, "code": f"fetch_{state}",
                    "message": t("Market backfill did not complete ({state}); it will continue at the next backfill time.", state=state),
                    "jobId": result.get("jobId"), "jobIds": job_ids + [result.get("jobId")],
                    "taskId": result.get("taskId"), "errorCode": error_code,
                    "failures": failures[:20], "requests": requests}
        if state not in {"completed", None}:
            return {"ok": False, "code": "fetch_not_completed",
                    "message": t("Market backfill is still running; it will retry at the next backfill time."),
                    "taskId": result.get("taskId"), "jobIds": job_ids, "requests": requests}
        explicitly_completed = state == "completed" or result.get("completed") is True
        if not explicitly_completed:
            return {"ok": False, "code": "fetch_not_completed",
                    "message": t("Market backfill is still running; it will retry at the next backfill time."),
                    "taskId": result.get("taskId"), "jobIds": job_ids, "requests": requests}
        if (isinstance(failure_count, int) and not isinstance(failure_count, bool) and failure_count > 0) or (
                failure_count is None and failures):
            count = failure_count if isinstance(failure_count, int) and not isinstance(failure_count, bool) else len(failures)
            return {"ok": False, "code": "fetch_partial_failure",
                    "message": f"行情补采仍有 {count} 项失败，缺口保留并继续重试。",  # i18n: ignore
                    "jobId": result.get("jobId"), "jobIds": job_ids + [result.get("jobId")],
                    "failures": failures[:20], "requests": requests}
        if result.get("jobId"):
            job_ids.append(str(result.get("jobId")))
        if isinstance(result.get("rows"), int):
            completed_rows += result["rows"]
    return {"ok": True, "code": None, "jobId": job_ids[0] if job_ids else None, "jobIds": job_ids,
            "state": "completed", "rows": completed_rows, "completed": True,
            "failureCount": 0, "failures": [], "requests": requests}
