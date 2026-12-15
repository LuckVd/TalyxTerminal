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
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .domain import DomainError
from .recipes import DailyWatchRecipe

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
    "shares": {"kind": "shares"},
    "identity": {"kind": "members"},
}
RESEARCH_FIELDS = {"actions", "factors", "classification", "shares"}


def now_local() -> datetime:
    return datetime.now(UTC).astimezone(SH)


def _as_local(now: datetime | None) -> datetime:
    if now is None:
        return now_local()
    if now.tzinfo is None:
        return now.replace(tzinfo=SH)
    return now.astimezone(SH)


def backfill_schedule_for(day: date, now: datetime | None = None) -> dict[str, Any]:
    """Return the next scheduled backfill moment for a target trading day D (or None if beyond daily patrol)."""
    current = _as_local(now)
    candidates: list[datetime] = []
    first = day + timedelta(days=1)
    for hour, minute in BACKFILL_FIRST_DAY_TIMES:
        candidates.append(datetime(first.year, first.month, first.day, hour, minute, tzinfo=SH))
    for offset in range(2, DAILY_PATROL_DAYS + 1):
        patrol_day = day + timedelta(days=offset)
        candidates.append(datetime(patrol_day.year, patrol_day.month, patrol_day.day,
                                   DAILY_PATROL_HOUR, 0, tzinfo=SH))
    upcoming = [moment for moment in candidates if moment > current]
    label = None
    if upcoming:
        chosen = upcoming[0]
        relative_day = (chosen.date() - day).days
        if relative_day == 1 and (chosen.hour, chosen.minute) in BACKFILL_FIRST_DAY_TIMES:
            label = f"{chosen.strftime('%H:%M')}"
        else:
            label = f"{chosen.strftime('%Y-%m-%d %H:%M')}"
        return {"nextAt": chosen.isoformat(timespec="seconds"), "label": label, "candidates": candidates}
    return {"nextAt": None, "label": None, "candidates": candidates}


def next_backfill_at(day: date, now: datetime | None = None) -> str | None:
    return backfill_schedule_for(day, now)["nextAt"]


def next_backfill_iso(day: date, now: datetime | None = None) -> str | None:
    return next_backfill_at(day, now)


def _ms(moment: datetime) -> int:
    return int(moment.astimezone(UTC).timestamp() * 1000)


def schedule_ms(day: date, now: datetime | None = None) -> int | None:
    value = next_backfill_at(day, now)
    return _ms(datetime.fromisoformat(value)) if value else None


def build_fetch_request(recipe: DailyWatchRecipe, day: date, missing_stocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the smallest public ``market.fetch`` request covering the known missing stocks/fields only.

    Bars are requested for the single trading day; research kinds (actions/factors/classification/shares) use a
    400-day lookback because those documents are keyed by report/ex-date and are only downloaded where missing.
    """
    fields: set[str] = set()
    symbols: list[str] = []
    for item in missing_stocks or []:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or item.get("code")
        if isinstance(symbol, str) and symbol and symbol not in symbols:
            symbols.append(symbol)
        for field_name in item.get("fields") or []:
            if isinstance(field_name, str):
                fields.add(field_name)
    kinds: list[dict[str, Any]] = []
    seen_kinds: set[str] = set()
    # 'actions' is the Market research kind backing point-in-time adjustment factors as well.
    mapped_fields = set()
    for name in fields:
        mapped_fields.add(name)
        if name == "factors":
            mapped_fields.add("actions")
    if not mapped_fields:
        mapped_fields = {"bars", "actions"}
    for name in sorted(mapped_fields):
        kind = FIELD_TO_KIND.get(name)
        if kind is None:
            continue
        key = f"{kind['kind']}:{kind.get('timeframe', '')}"
        if key in seen_kinds:
            continue
        seen_kinds.add(key)
        kinds.append(dict(kind))
    if not any(k["kind"] == "bars" for k in kinds):
        kinds.insert(0, {"kind": "bars", "timeframe": "1d"})
    research = bool(fields & RESEARCH_FIELDS)
    start_day = (day - timedelta(days=400)) if research else day
    request: dict[str, Any] = {
        "data": kinds,
        "start": start_day.isoformat(),
        "end": day.isoformat(),
        "billing": "free",
        "environment": "production",
    }
    if symbols:
        request["symbols"] = symbols
    elif recipe.index_symbol:
        request["index"] = {"symbol": recipe.index_symbol, "at": day.isoformat()}
    return request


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
    """Ask Market's public ``market.fetch`` for the exact missing symbols/fields and await its completion."""
    request = build_fetch_request(recipe, day, missing_stocks)
    fetch_fn = getattr(source, "fetch_gap", None)
    try:
        if callable(fetch_fn):
            result = await asyncio.wait_for(fetch_fn(request), timeout=timeout)
        else:
            client = getattr(source, "client", None)
            if client is None or not callable(getattr(client, "fetch", None)):
                return {"ok": False, "code": "fetch_unsupported",
                        "message": "当前行情来源没有提供公开的 market.fetch 取数入口，请前往行情模块手动补齐。",  # i18n: ignore
                        "request": request}
            workspace = getattr(source, "workspace", None)
            result = await asyncio.wait_for(client.fetch(request, workspace=workspace), timeout=timeout)
    except TimeoutError:
        return {"ok": False, "code": "fetch_timeout", "message": "行情补采超时，将在下一次补采时间重试。",
                "request": request}
    except DomainError as exc:
        return {**_describe_fetch_error(exc), "request": request}
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider errors are reported with a stable code, never a traceback
        return {**_describe_fetch_error(exc), "request": request}
    if not isinstance(result, dict):
        return {"ok": False, "code": "fetch_invalid_response", "message": "行情模块返回了无法识别的补采结果。",
                "request": request}
    state = result.get("state")
    failures = result.get("failures") or []
    failure_count = result.get("failureCount")
    if state in {"interrupted", "cancelled", "failed"}:
        return {"ok": False, "code": f"fetch_{state}",
                "message": f"行情补采未完成（状态：{state}），将在下一次补采时间继续。",  # i18n: ignore
                "jobId": result.get("jobId"), "failures": failures[:20], "request": request}
    if isinstance(failure_count, int) and failure_count > 0 and not result.get("completed"):
        return {"ok": False, "code": "fetch_partial_failure",
                "message": f"行情补采仍有 {failure_count} 项失败，缺口保留并继续重试。",  # i18n: ignore
                "jobId": result.get("jobId"), "failures": failures[:20], "request": request}
    return {"ok": True, "code": None, "jobId": result.get("jobId"), "state": state or "completed",
            "failures": failures[:20], "failureCount": failure_count if isinstance(failure_count, int) else 0,
            "rows": result.get("rows"), "completed": result.get("completed"), "request": request}
