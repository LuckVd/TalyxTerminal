"""Live, read-only post-close daily watch runner (``mode="forward"``).

Strictly separated from ``watch.run_watch_day_async`` (historical replay/backfill):

* ``forward_session`` checks the exchange calendar for today (in ``recipe.timezone``) and returns
  ``ready`` only when today is a verified trading session whose close has passed.
* ``forward_ready`` inspects the workspace's public ``market.downloads`` records (newest-first,
  read-only) and returns ``ready`` only when a completed, zero-failure, post-close batch for the
  recipe's index with ``1d bars + actions`` and at least the recipe's full-universe item lower bound
  exists (and no matching/ambiguous download is actively in flight). No ``completedAt`` timestamp is
  ever fabricated because ``market.downloads`` does not expose one.
* ``run_forward_watch`` runs session → receipts → ``source.collect`` (``fill="none"``) →
  ``ensure_slot`` / ``acquire_lease`` (off the event loop via ``asyncio.to_thread``) → readiness /
  computation on the event loop → ``_record_blocked_attempt`` or ``_persist_watch_bundle`` with
  ``mode=Mode.FORWARD``, ``held_lease``, ``prepared``, ``forward_evidence``, and ``valid_until_ms``.
"""
from __future__ import annotations

import asyncio
import inspect
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .backfill import next_backfill_iso
from .domain import (
    SUSPENSION_EVIDENCE_SOURCES,
    Channel,
    DomainError,
    JobState,
    Mode,
    Validity,
    to_utc_ms,
)
from .recipes import DailyWatchRecipe, get_recipe, pool_index_symbols
from .store import Lease, Store
from .watch import _LEASE_TTL_MS, _persist_watch_bundle, _record_blocked_attempt
from .watch_engine import (
    ReadinessVerdict,
    WatchComputation,
    WatchInputBundle,
    _parse_iso_date_strict,
    _parse_iso_ns_strict,
    compute_daily_watch,
    evaluate_watch_readiness,
)

DEFAULT_FORWARD_ACTOR = "daily-watch"
_NEXT_SESSION_LOOKAHEAD_DAYS = 30
_FALLBACK_VALID_UNTIL_HOUR = 9
_FALLBACK_VALID_UNTIL_MINUTE = 0
_DOWNLOAD_MAX_PAGES = 100
_DOWNLOAD_PAGE_LIMIT = 200
_ACTIVE_DOWNLOAD_STATES = frozenset({"queued", "running", "waiting"})
_REQUIRED_KINDS_COUNT = 2  # 1d bars + actions


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _ns_to_local(ns: int, zone: ZoneInfo) -> datetime:
    secs, rem_ns = divmod(ns, 1_000_000_000)
    return datetime.fromtimestamp(secs, tz=UTC).replace(microsecond=rem_ns // 1_000).astimezone(zone)


def _parse_ns(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            val = int(text)
            return val if val > 0 else None
    return None


def _parse_moment(raw: Any, zone: ZoneInfo) -> tuple[datetime, int] | None:
    ns = _parse_ns(raw)
    if ns is not None:
        try:
            return _ns_to_local(ns, zone), ns
        except (ValueError, OverflowError, OSError):
            return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed_ns = _parse_iso_ns_strict(raw, field_name="timestamp")
        return _ns_to_local(parsed_ns, zone), parsed_ns
    except (DomainError, ValueError, OverflowError, OSError):
        return None


def _is_verified_calendar_for_day(calendar: Any, recipe: DailyWatchRecipe, day_iso: str) -> bool:
    if not isinstance(calendar, dict):
        return False
    if calendar.get("evidence") != "verified":
        return False
    cal_id = calendar.get("calendarId")
    if cal_id is not None and str(cal_id) != recipe.calendar_id:
        return False
    covered_until = _parse_iso_date_strict(str(calendar.get("coveredUntil") or "")[:10])
    if covered_until is None or covered_until < day_iso:
        return False
    raw_from = calendar.get("coveredFrom")
    if raw_from is not None:
        covered_from = _parse_iso_date_strict(str(raw_from)[:10])
        if covered_from is None or covered_from > day_iso:
            return False
    return isinstance(calendar.get("sessions"), (list, tuple))


async def _calendar_window(source: Any, recipe: DailyWatchRecipe, *, start: date, end: date) -> dict[str, Any]:
    reader = getattr(source, "_calendar_sessions", None) or getattr(source, "calendar", None)
    if not callable(reader):
        raise DomainError(code="calendar_unknown", message="Market source exposes no exchange calendar reader")
    return await reader(recipe.calendar_id, start, end)


async def _next_open_after(source: Any, recipe: DailyWatchRecipe, day: date,
                           day_close: datetime) -> datetime:
    """Next verified trading session open strictly after ``day`` (fallback: next calendar day 09:00 local)."""
    zone = ZoneInfo(recipe.timezone)
    next_open: datetime | None = None
    try:
        cal = await _calendar_window(source, recipe, start=day + timedelta(days=1),
                                     end=day + timedelta(days=_NEXT_SESSION_LOOKAHEAD_DAYS))
        if isinstance(cal, dict) and cal.get("evidence") == "verified" \
                and isinstance(cal.get("sessions"), (list, tuple)):
            guarded = sorted(
                (s for s in cal["sessions"] if isinstance(s, dict)
                 and str(s.get("date") or "") > day.isoformat()),
                key=lambda s: str(s.get("date") or ""),
            )
            future = next((s for s in guarded if str(s.get("date") or "") > day.isoformat()), None)
            if future is not None:
                parsed = _parse_moment(future.get("open"), zone)
                if parsed is not None and parsed[0] > day_close:
                    next_open = parsed[0]
    except DomainError as exc:
        if exc.code != "calendar_unknown":
            raise
    except Exception:  # noqa: BLE001 - fallback deadline is safe
        next_open = None
    if next_open is not None:
        return next_open
    tomorrow = day + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, _FALLBACK_VALID_UNTIL_HOUR,
                    _FALLBACK_VALID_UNTIL_MINUTE, 0, tzinfo=zone)


def _calendar_verified(calendar: Any, recipe: DailyWatchRecipe, day_iso: str) -> bool:
    return _is_verified_calendar_for_day(calendar, recipe, day_iso)


async def _session_for_day(source: Any, recipe: DailyWatchRecipe, day: date) -> dict:
    """Evaluate one explicit exchange day against the verified calendar and the current local clock."""
    zone = ZoneInfo(recipe.timezone)
    now_local = _now_utc().astimezone(zone)
    day_iso = day.isoformat()
    unknown = {"sessionDate": None, "status": "calendar_unknown", "closeAt": None, "validUntil": None}
    try:
        calendar = await _calendar_window(source, recipe, start=day, end=day)
    except DomainError as exc:
        if exc.code == "calendar_unknown":
            return unknown
        raise
    except Exception as exc:  # noqa: BLE001
        raise DomainError(code="calendar_unknown", message="exchange calendar could not be read",
                          details={"calendarId": recipe.calendar_id, "reason": type(exc).__name__}) from exc
    if not _calendar_verified(calendar, recipe, day_iso):
        return unknown
    sessions = sorted((s for s in calendar.get("sessions") or [] if isinstance(s, dict)),
                      key=lambda s: str(s.get("date") or ""))
    session_row = next((s for s in sessions if str(s.get("date") or "") == day_iso), None)
    if session_row is None:
        return {"sessionDate": None, "status": "closed", "closeAt": None, "validUntil": None}
    parsed_close = _parse_moment(session_row.get("close"), zone)
    if parsed_close is None or parsed_close[0].date() != day:
        return unknown
    close_local = parsed_close[0]
    close_iso = close_local.isoformat()
    if now_local < close_local:
        return {"sessionDate": day_iso, "status": "waiting_market", "closeAt": close_iso, "validUntil": None}
    valid_until = await _next_open_after(source, recipe, day, close_local)
    return {"sessionDate": day_iso, "status": "ready", "closeAt": close_iso,
            "validUntil": valid_until.isoformat()}


async def forward_session(source, recipe_id: str, target_date: date | None = None,
                          recipe: DailyWatchRecipe | None = None) -> dict:
    """Evaluate today's (or one explicit day's) exchange session in ``recipe.timezone``.

    Returns ``{sessionDate, status, closeAt, validUntil}`` where ``status`` is one of
    ``'ready'``, ``'closed'``, ``'waiting_market'``, or ``'calendar_unknown'``. All returned ISO
    timestamps carry the recipe timezone offset (e.g. ``+08:00`` for XSHG).
    """
    resolved = recipe or get_recipe(recipe_id)
    if target_date is not None:
        return await _session_for_day(source, resolved, target_date)
    zone = ZoneInfo(resolved.timezone)
    now_local = _now_utc().astimezone(zone)
    today = now_local.date()
    return await _session_for_day(source, resolved, today)


async def forward_target(source, recipe_id: str, recipe: DailyWatchRecipe | None = None) -> dict:
    """The actual target date for a manual/watch run: the most recent verified closed trading session.

    Intraday (before today's close) or on a weekend/holiday this returns the previous closed trading session, so a
    user can still look at the most recent close list; ``realtime`` is true only when the target is today's session
    and still before the next trading day's open.
    """
    resolved = recipe or get_recipe(recipe_id)
    zone = ZoneInfo(resolved.timezone)
    now_local = _now_utc().astimezone(zone)
    today = now_local.date()
    lookback_start = today - timedelta(days=45)
    unknown = {"sessionDate": None, "status": "calendar_unknown", "closeAt": None,
               "validUntil": None, "realtime": False, "isLatestClosed": False}
    try:
        calendar = await _calendar_window(source, resolved, start=lookback_start, end=today)
    except DomainError as exc:
        if exc.code == "calendar_unknown":
            return unknown
        raise
    except Exception as exc:  # noqa: BLE001
        raise DomainError(code="calendar_unknown", message="exchange calendar could not be read",
                          details={"calendarId": resolved.calendar_id, "reason": type(exc).__name__}) from exc
    if not isinstance(calendar, dict) or calendar.get("evidence") != "verified":
        return unknown
    if calendar.get("calendarId") is not None and str(calendar.get("calendarId")) != resolved.calendar_id:
        return unknown
    covered_until = _parse_iso_date_strict(str(calendar.get("coveredUntil") or "")[:10])
    if covered_until is None or covered_until < today.isoformat():
        return unknown
    covered_from = _parse_iso_date_strict(str(calendar.get("coveredFrom") or "")[:10]) if calendar.get("coveredFrom") else None
    if covered_from is not None and covered_from > lookback_start.isoformat():
        # The verified calendar does not cover the lookback window; still use what is covered.
        lookback_start = covered_from
    sessions = sorted((s for s in calendar.get("sessions") or [] if isinstance(s, dict)),
                      key=lambda s: str(s.get("date") or ""))
    today_row = next((s for s in sessions if str(s.get("date") or "") == today.isoformat()), None)
    today_close = _parse_moment(today_row.get("close"), zone) if today_row else None
    today_closed = bool(today_close and now_local >= today_close[0])
    candidates: list[tuple[str, datetime]] = []
    for row in sessions:
        day_iso = str(row.get("date") or "")
        if day_iso > today.isoformat():
            continue
        parsed_close = _parse_moment(row.get("close"), zone)
        if parsed_close is None:
            continue
        if now_local >= parsed_close[0]:
            candidates.append((day_iso, parsed_close[0]))
    if not candidates:
        if today_row is not None:
            close_iso = today_close[0].isoformat() if today_close else None
            return {"sessionDate": today.isoformat(), "status": "waiting_market", "closeAt": close_iso,
                    "validUntil": None, "realtime": False, "isLatestClosed": False}
        return {"sessionDate": None, "status": "closed", "closeAt": None, "validUntil": None,
                "realtime": False, "isLatestClosed": False}
    chosen_day_iso, close_local = candidates[-1]
    chosen_day = date.fromisoformat(chosen_day_iso)
    valid_until = await _next_open_after(source, resolved, chosen_day, close_local)
    realtime = bool(chosen_day == today and today_closed and now_local < valid_until)
    return {
        "sessionDate": chosen_day_iso,
        "status": "ready",
        "closeAt": close_local.isoformat(),
        "validUntil": valid_until.isoformat(),
        "realtime": realtime,
        "isLatestClosed": True,
    }


# ── Public market.downloads receipt verification ───────────────────────────────────────────────────────────────────

async def _read_download_jobs(source: Any) -> tuple[dict[str, Any], ...]:
    """Read workspace download jobs newest-first via public ``market.downloads`` (never triggers fetches)."""
    receipts_fn = getattr(source, "download_receipts", None)
    if callable(receipts_fn):
        return tuple(await receipts_fn() or ())
    read_fn = getattr(source, "_read_downloads", None)
    if callable(read_fn):
        try:
            return tuple(await read_fn(complete=True) or ())
        except TypeError:
            return tuple(await read_fn() or ())
    client = getattr(source, "client", None)
    downloads_fn = getattr(client, "downloads", None) if client is not None else None
    if not callable(downloads_fn):
        raise DomainError(code="market_incomplete", message="Market source exposes no downloads reader")
    workspace = getattr(source, "workspace", None)
    jobs: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(_DOWNLOAD_MAX_PAGES):
        op: dict[str, Any] = {"op": "list", "limit": _DOWNLOAD_PAGE_LIMIT}
        if cursor is not None:
            op["cursor"] = cursor
        page = await downloads_fn({"operation": op}, workspace=workspace)
        if not isinstance(page, dict):
            raise DomainError(code="market_incomplete", message="invalid downloads response")
        jobs.extend(page.get("jobs") or [])
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        if not cursor or cursor in seen:
            raise DomainError(code="market_incomplete", message="incomplete downloads pagination")
        seen.add(cursor)
    if cursor is not None:
        raise DomainError(code="market_incomplete", message="downloads pagination limit reached")
    return tuple(jobs)


def _index_target_symbol(target: Any, expected_market: str) -> str | None:
    """Extract the index symbol ONLY from an index-expansion target (``{"index": ...}``)."""
    if not isinstance(target, dict) or "index" not in target:
        return None
    idx = target["index"]
    if isinstance(idx, str):
        return idx.strip() or None
    if isinstance(idx, dict):
        venue = idx.get("venueId")
        if venue is not None and str(venue) != expected_market:
            return None
        sym = idx.get("symbol") or idx.get("displaySymbol")
        return str(sym).strip() if sym else None
    return None


def _normalized_kinds(raw_kinds: Any) -> tuple[str, ...] | None:
    if not isinstance(raw_kinds, (list, tuple)) or not raw_kinds:
        return None
    labels: list[str] = []
    for item in raw_kinds:
        if not isinstance(item, dict):
            return None
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind:
            return None
        tf = item.get("timeframe")
        if kind == "bars":
            if not isinstance(tf, str) or not tf:
                return None
            price_basis = item.get("priceBasis")
            if price_basis is not None and price_basis != "trade":
                return None
            labels.append(f"bars:{tf.lower()}")
        else:
            labels.append(kind.lower())
    return tuple(sorted(set(labels)))


def _parse_bound_date_or_ns(raw: Any, zone: ZoneInfo) -> tuple[str | None, int | None, bool]:
    """Parse an optional request date/timestamp bound. Returns ``(local_date, ns, valid)``."""
    if raw is None or raw == "":
        return None, None, True
    if isinstance(raw, bool):
        return None, None, False
    if isinstance(raw, str):
        strict_day = _parse_iso_date_strict(raw)
        if strict_day is not None:
            return strict_day, None, True
    parsed = _parse_moment(raw, zone)
    if parsed is None:
        return None, None, False
    dt, ns = parsed
    return dt.date().isoformat(), ns, True


def _is_index_job(job: dict[str, Any], recipe: DailyWatchRecipe) -> bool:
    request = job.get("request")
    if not isinstance(request, dict):
        return False
    targets = request.get("targets")
    if not isinstance(targets, (list, tuple)) or not targets:
        return False
    return recipe.index_symbol is not None and _index_target_symbol(targets[0], recipe.market) == recipe.index_symbol


def _job_target_index_symbols(job: dict[str, Any], recipe: DailyWatchRecipe) -> list[str]:
    request = job.get("request")
    if not isinstance(request, dict):
        return []
    targets = request.get("targets")
    if not isinstance(targets, (list, tuple)):
        return []
    out: list[str] = []
    for target in targets:
        symbol = _index_target_symbol(target, recipe.market)
        if symbol:
            out.append(symbol)
    return out


def _active_job_conflicts(job: dict[str, Any], recipe: DailyWatchRecipe) -> bool:
    """An active download for the same index (or an ambiguous single/multi-target CN job) blocks a fast receipt."""
    if str(job.get("state") or "") not in _ACTIVE_DOWNLOAD_STATES:
        return False
    request = job.get("request")
    if not isinstance(request, dict):
        return True
    targets = request.get("targets")
    if not isinstance(targets, (list, tuple)) or not targets:
        return True
    symbols = _job_target_index_symbols(job, recipe)
    if symbols:
        wanted = set(pool_index_symbols(recipe.index_symbol))
        return bool(wanted) and bool(wanted.intersection(symbols))
    # Resolve the market from explicit instrument targets before falling back to the job-level market so a US
    # single-stock fetch cannot be treated as a CN job when ``recipe.index_symbol`` is None.
    venues: set[str] = set()
    for target in targets:
        if not isinstance(target, dict):
            continue
        inst = target.get("instrument")
        if isinstance(inst, dict):
            venue = inst.get("venueId") or inst.get("market")
            if venue is not None:
                venues.add(str(venue))
        if target.get("market") is not None:
            venues.add(str(target["market"]))
    if venues:
        return recipe.market in venues
    # A symbol-level active fetch without a resolvable market cannot be proven unrelated to our constituents;
    # treat same-market active jobs conservatively as in progress.
    return str(job.get("market") or recipe.market) == recipe.market


def _evaluate_receipt(
    job: dict[str, Any],
    recipe: DailyWatchRecipe,
    *,
    zone: ZoneInfo,
    session_iso: str,
    close_ns: int,
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Evaluate one ``market.downloads`` record as a *clue* that D's data may be present.

    The receipt is deliberately not authoritative: a single-index, merged multi-index or batched/symbol-level
    completed job that covers D with 1d bars + actions all count as a useful clue. Actual point-in-time coverage is
    verified later by the read-only collector and readiness gate.
    """
    if not isinstance(job, dict):
        return None, ("download_receipt_invalid", "download record is not an object")
    job_id = job.get("jobId")
    if not isinstance(job_id, str) or not job_id.strip():
        return None, ("download_receipt_invalid", "download record lacks a valid jobId")
    created_raw = job.get("createdAt")
    created_ns = _parse_ns(created_raw)
    created_iso = None
    if created_ns is not None:
        try:
            created_iso = _ns_to_local(created_ns, zone).isoformat()
        except (ValueError, OverflowError, OSError):
            created_iso = None
    request = job.get("request")
    if not isinstance(request, dict):
        return None, ("download_receipt_invalid", "download record lacks request metadata")
    env = request.get("environment")
    if env is not None and env != "production":
        return None, ("download_non_production", "download did not target the production environment")
    targets = request.get("targets")
    target_count = request.get("targetCount")
    if not isinstance(targets, (list, tuple)) or not targets:
        return None, ("download_target_mismatch", "download has no targets")
    is_symbol_batch = all(isinstance(t, dict) and "instrument" in t and "index" not in t for t in targets)
    if target_count is not None and (
        isinstance(target_count, bool)
        or not isinstance(target_count, int)
        or target_count < len(targets)
        or (not is_symbol_batch and target_count != len(targets))
    ):
        return None, ("download_target_mismatch", "download targetCount does not match its targets")
    matching_targets = [
        t for t in targets
        if recipe.index_symbol is not None and _index_target_symbol(t, recipe.market) == recipe.index_symbol
    ]
    if not matching_targets:
        # Symbol-level batched receipts are clues too when the window covers D, the kinds are right and the target
        # belongs to the recipe's market (a US single-stock job never matches a CN index/symbol pool).
        symbol_targets = []
        for target in targets:
            if not isinstance(target, dict) or "instrument" not in target:
                continue
            inst = target.get("instrument") if isinstance(target.get("instrument"), dict) else {}
            venue = inst.get("venueId") or inst.get("market") or target.get("market")
            if venue is not None and str(venue) != recipe.market:
                continue
            if venue is None and str(job.get("market") or recipe.market) != recipe.market:
                continue
            symbol_targets.append(target)
        if not symbol_targets:
            return None, ("download_target_mismatch", f"download target does not match index {recipe.index_symbol}")
    for target in matching_targets[:1]:
        mem_from_day, _, mem_from_ok = _parse_bound_date_or_ns(target.get("membersFrom"), zone)
        mem_until_day, _, mem_until_ok = _parse_bound_date_or_ns(target.get("membersUntil"), zone)
        if not mem_from_ok or not mem_until_ok:
            return None, ("download_range_incomplete", "download constituent window is invalid")
        if mem_from_day is not None and mem_from_day > session_iso:
            return None, ("download_range_incomplete", "download constituent window starts after sessionDate")
        if mem_until_day is not None and mem_until_day < session_iso:
            return None, ("download_range_incomplete", "download constituent window ended before sessionDate")
    kinds = _normalized_kinds(request.get("kinds"))
    if kinds is None or "bars:1d" not in kinds or "actions" not in kinds:
        return None, ("download_kinds_incomplete", "download must include both 1d bars and actions")
    start_day, _, start_ok = _parse_bound_date_or_ns(request.get("start"), zone)
    end_day, end_ns, end_ok = _parse_bound_date_or_ns(request.get("end"), zone)
    if not start_ok or not end_ok:
        return None, ("download_range_incomplete", "download start/end bounds are invalid")
    if start_day is not None and start_day > session_iso:
        return None, ("download_range_incomplete", "download start is after the session")
    if end_day is not None and end_day < session_iso:
        return None, ("download_range_incomplete", "download end is before the session")
    if end_day is None and end_ns is None:
        # Without an explicit end, use creation day >= session as a clue only.
        if created_iso is None or created_iso[:10] < session_iso:
            return None, ("download_range_incomplete", "download end is not stated and creation is before the session")
    if end_ns is not None and end_ns < close_ns:
        return None, ("download_range_incomplete", "download end is before the session close")
    state = str(job.get("state") or "")
    if state != "completed":
        return None, ("download_not_completed", f"download job state is '{state}', not 'completed'")
    if job.get("interruption") is not None or job.get("waitingFor") is not None:
        return None, ("download_not_completed", "download job carries an unresolved interruption or wait state")
    done, total, failed = job.get("done"), job.get("total"), job.get("failed")
    if (isinstance(done, bool) or not isinstance(done, int) or isinstance(total, bool)
            or not isinstance(total, int) or isinstance(failed, bool) or not isinstance(failed, int)):
        return None, ("download_progress_unknown", "download progress counters are missing or invalid")
    if failed != 0:
        return None, ("download_has_failures", f"download job recorded {failed} failed item(s)")
    if total <= 0 or done != total:
        return None, ("download_incomplete", f"download job finished {done}/{total} items")
    receipt: dict[str, Any] = {
        "jobId": job_id,
        "state": state,
        "createdAt": created_iso,
        "indexSymbol": (_index_target_symbol(matching_targets[0], recipe.market) if matching_targets else recipe.index_symbol) or recipe.index_symbol,
        "targetCount": target_count if isinstance(target_count, int) else len(targets),
        "kinds": list(kinds),
        "start": start_day,
        "end": end_day,
        "done": done,
        "total": total,
        "failed": failed,
        "clueOnly": True,
    }
    rows = job.get("rows")
    bytes_count = job.get("bytes")
    if isinstance(rows, int) and not isinstance(rows, bool):
        receipt["rows"] = rows
    if isinstance(bytes_count, int) and not isinstance(bytes_count, bool):
        receipt["bytes"] = bytes_count
    return receipt, None


async def forward_ready(source, recipe_id: str, *, session_date: date | None = None,
                        recipe: DailyWatchRecipe | None = None) -> dict:
    """Low-cost read-only clues from public ``market.downloads`` for the target session.

    Returns ``{status:'ready', receipt}`` when a completed covering download clue exists, otherwise
    ``{status:'verify', code, message}``; the caller must still verify actual point-in-time data coverage. Only a
    related active download yields ``waiting_market``.
    """
    resolved = recipe or get_recipe(recipe_id)
    session = await forward_session(source, recipe_id, target_date=session_date, recipe=resolved)
    if session["status"] != "ready":
        return {
            "status": "waiting_market",
            "code": f"session_{session['status']}",
            "message": t("Exchange session is not ready for a live run ({status}).", status=session["status"]),
        }
    zone = ZoneInfo(resolved.timezone)
    session_iso = str(session["sessionDate"])
    close_ns = _parse_iso_ns_strict(session["closeAt"], field_name="closeAt")
    try:
        jobs = await _read_download_jobs(source)
    except DomainError as exc:
        if exc.code == "market_incomplete":
            return {"status": "verify", "code": "market_incomplete",
                    "message": t("The market's download records could not be read completely.")}
        raise
    if not jobs:
        return {"status": "verify", "code": "no_download_receipt",
                "message": t("This workspace has no market download records yet.")}
    for job in jobs:
        if isinstance(job, dict) and _active_job_conflicts(job, resolved):
            return {"status": "waiting_market", "code": "download_in_progress",
                    "message": t("A related market download is still in progress.")}
    indexed = list(enumerate(jobs))
    indexed.sort(key=lambda pair: (_parse_ns(pair[1].get("createdAt")) if isinstance(pair[1], dict) else -1, -pair[0]),
                 reverse=True)
    component_symbols = pool_index_symbols(resolved.index_symbol)
    if len(component_symbols) > 1:
        # Composite pool (e.g. CSI 800 = CSI 300 ∪ CSI 500) is ready only when completed covering receipts for
        # BOTH component member downloads exist; one missing/truncated component remains verify.
        component_recipes = {
            symbol: replace(resolved, index_symbol=symbol) for symbol in component_symbols
        }
        component_receipts: dict[str, dict[str, Any]] = {}
        last_failure: tuple[str, str] | None = None
        for _, job in indexed:
            for symbol in component_symbols:
                if symbol in component_receipts:
                    continue
                receipt, failure = _evaluate_receipt(
                    job, component_recipes[symbol], zone=zone, session_iso=session_iso, close_ns=close_ns,
                )
                if receipt is not None:
                    component_receipts[symbol] = receipt
                elif failure is not None and failure[0] != "download_target_mismatch" and last_failure is None:
                    last_failure = (failure[0], f"{symbol}: {failure[1]}")
            if len(component_receipts) == len(component_symbols):
                break
        if len(component_receipts) == len(component_symbols):
            receipts = [component_receipts[symbol] for symbol in component_symbols]
            created_values = [r.get("createdAt") for r in receipts if isinstance(r.get("createdAt"), str)]
            starts = [r.get("start") for r in receipts if isinstance(r.get("start"), str)]
            ends = [r.get("end") for r in receipts if isinstance(r.get("end"), str)]
            combined: dict[str, Any] = {
                "jobId": "+".join(str(r["jobId"]) for r in receipts),
                "state": "completed",
                "createdAt": max(created_values) if created_values else None,
                "indexSymbol": resolved.index_symbol,
                "componentIndexSymbols": list(component_symbols),
                "componentReceipts": receipts,
                "targetCount": sum(int(r.get("targetCount") or 0) for r in receipts),
                "kinds": sorted({kind for r in receipts for kind in (r.get("kinds") or [])}),
                "start": min(starts) if starts else None,
                "end": max(ends) if ends else None,
                "done": sum(int(r.get("done") or 0) for r in receipts),
                "total": sum(int(r.get("total") or 0) for r in receipts),
                "failed": sum(int(r.get("failed") or 0) for r in receipts),
                "clueOnly": True,
            }
            if all(isinstance(r.get("rows"), int) for r in receipts):
                combined["rows"] = sum(int(r["rows"]) for r in receipts)
            if all(isinstance(r.get("bytes"), int) for r in receipts):
                combined["bytes"] = sum(int(r["bytes"]) for r in receipts)
            return {"status": "ready", "receipt": combined}
        code, message = last_failure or (
            "no_download_receipt",
            f"no completed download clue for {resolved.index_symbol} "
            f"({' ∪ '.join(component_symbols)}) on {session_iso}",
        )
        return {"status": "verify", "code": code, "message": message}
    last_failure: tuple[str, str] | None = None
    for _, job in indexed:
        receipt, failure = _evaluate_receipt(job, resolved, zone=zone, session_iso=session_iso, close_ns=close_ns)
        if receipt is not None:
            return {"status": "ready", "receipt": receipt}
        if failure is not None and last_failure is None:
            last_failure = failure
    code, message = last_failure or ("no_download_receipt", f"no completed download clue for {resolved.index_symbol} on {session_iso}")
    return {"status": "verify", "code": code, "message": message}


def forward_evidence_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Compact, desensitized summary of one forward watch result (published or blocked)."""
    payload = result.get("payload") or {}
    evidence = result.get("forwardEvidence") or {}
    session = evidence.get("session") or {}
    receipt = evidence.get("receipt") or {}
    return {
        "status": result.get("status"),
        "published": bool(result.get("published")),
        "reused": bool(result.get("reused")),
        "snapshotId": result.get("snapshotId"),
        "sessionDate": payload.get("sessionDate") or result.get("sessionDate") or session.get("sessionDate"),
        "closeAt": session.get("closeAt"),
        "validUntil": session.get("validUntil"),
        "observedAt": evidence.get("observedAt") or payload.get("observedAt"),
        "receiptJobId": receipt.get("jobId"),
        "receiptCreatedAt": receipt.get("createdAt"),
        "outcome": payload.get("outcome"),
        "selectedCount": payload.get("selectedCount", result.get("selectedCount", 0)),
        "blockingCodes": list(result.get("blockingCodes") or []),
    }


# ── Live forward watch runner ──────────────────────────────────────────────────────────────────────────────────────

def _blocked_result(
    *,
    code: str,
    message: str,
    workspace_id: str,
    binding_id: str,
    revision: int,
    recipe: DailyWatchRecipe,
    session_date: date | None,
    session: dict[str, Any] | None,
    forward_evidence: dict[str, Any] | None = None,
    missing_stocks: list[dict[str, Any]] | None = None,
    next_backfill_at: str | None = None,
) -> dict[str, Any]:
    day_iso = (
        session_date.isoformat()
        if session_date is not None
        else (session.get("sessionDate") if isinstance(session, dict) else None)
    )
    data_cutoff = session.get("closeAt") if isinstance(session, dict) else None
    result: dict[str, Any] = {
        "status": "blocked",
        "published": False,
        "reused": False,
        "jobState": JobState.BLOCKED.value,
        "evidenceStatus": "blocked",
        "workspaceId": workspace_id,
        "bindingId": binding_id,
        "bindingRevision": revision,
        "market": recipe.market,
        "channel": Channel.WATCH.value,
        "mode": Mode.FORWARD.value,
        "validity": Validity.CURRENT.value,
        "sessionDate": day_iso,
        "dataCutoffAt": data_cutoff,
        "dataThrough": None,
        "strategyName": recipe.strategy_name,
        "recipeId": recipe.recipe_id,
        "recipeVersion": recipe.recipe_version,
        "recipeDigest": recipe.digest(),
        "slotId": None,
        "attemptId": None,
        "snapshotId": None,
        "manifestId": None,
        "universeCount": 0,
        "rankedCount": 0,
        "selectedCount": 0,
        "excludedCount": 0,
        "blockingCodes": [code],
        "blockingReasons": [{"code": code, "message": message}],
        "dataQuality": {
            "status": "blocked",
            "validInputCount": 0,
            "unknownMissingCount": 0,
            "blockingCodes": [code],
        },
        "exclusions": [],
        "lastValidSnapshot": None,
        "falseExitsReported": False,
        "payload": None,
        "missingStocks": missing_stocks or [],
        "nextBackfillAt": next_backfill_at,
        "realtime": False,
    }
    if forward_evidence is not None:
        result["forwardEvidence"] = forward_evidence
    return result


def _store_now_ms(store: Any) -> int:
    clock = getattr(store, "_now", None)
    if callable(clock):
        return int(clock())
    return to_utc_ms(_now_utc())


def _release_quietly(store: Store, workspace_id: str, slot_id: int, token: int) -> None:
    """Release a held lease if still active; ignore already-released/expired/stale fencing errors."""
    try:
        store.release_lease(workspace_id, slot_id, token)
    except DomainError as exc:
        if exc.code not in {"lease_stale", "lease_expired"}:
            raise


async def _emit(progress, update: dict[str, Any]) -> None:
    if progress is None:
        return
    try:
        outcome = progress(update)
        if inspect.isawaitable(outcome):
            await outcome
    except Exception:  # noqa: BLE001 - progress reporting must never fail the job
        pass


async def _check_cancelled(should_cancel, store: Store, workspace_id: str, actor: str) -> None:
    cancelled = False
    if should_cancel is not None:
        try:
            outcome = should_cancel()
            cancelled = bool(await outcome) if inspect.isawaitable(outcome) else bool(outcome)
        except Exception:  # noqa: BLE001
            cancelled = False
    if cancelled:
        raise DomainError(code="attempt_cancelled", message="the job was cancelled by the user")
    if actor.startswith("desk:"):
        try:
            job = store.job(workspace_id, actor[5:])
            cancelled = job.get("state") == "cancelled"
        except Exception:  # noqa: BLE001
            cancelled = False
    if cancelled:
        raise DomainError(code="attempt_cancelled", message="the job was cancelled by the user")


async def _collect_bundle(source: Any, recipe: DailyWatchRecipe, day: date, *,
                          progress=None, should_cancel=None) -> WatchInputBundle:
    kwargs: dict[str, Any] = {}
    try:
        sig = inspect.signature(source.collect)
        names = set(sig.parameters)
        if "progress" in names or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs["progress"] = progress
        if "should_cancel" in names or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            kwargs["should_cancel"] = should_cancel
    except (TypeError, ValueError):
        pass
    timeout = float(os.environ.get("TALYX_RECOMMENDATION_COLLECT_TIMEOUT", "900"))
    bundle = await asyncio.wait_for(source.collect(recipe, day, **kwargs), timeout=timeout)
    return bundle


async def run_forward_watch(
    store: Store,
    *,
    workspace_id: str,
    binding_id: str,
    revision: int,
    recipe_id: str,
    source,
    session_date: date | None = None,
    actor: str = DEFAULT_FORWARD_ACTOR,
    recipe: DailyWatchRecipe | None = None,
    allow_tentative: bool = True,
    manual: bool = False,
    progress=None,
    should_cancel=None,
    quant_provider=None,
) -> dict:
    """Run the read-only daily watch for the latest closed session (or an explicit target day).

    The publication gate verifies actual point-in-time Market coverage; download receipts are clues only. Isolated
    per-stock gaps within ``min(5, floor(M×1%))`` publish a clearly marked tentative list with the missing fields
    and next backfill time. Publication happens after readiness/compute (and is lease-fenced); cancellation during
    collection or compute aborts cleanly and prevents any late write.
    """
    if getattr(source, "workspace", None) != workspace_id:
        raise DomainError(code="workspace_context_mismatch",
                          message="the Market source's trusted workspace does not match this watch run")
    if session_date is not None and (isinstance(session_date, datetime) or not isinstance(session_date, date)):
        raise DomainError(code="invalid_input", message="session_date must be a date")

    resolved = await asyncio.to_thread(_resolve_recipe_placeholder, store, workspace_id, recipe_id, recipe)
    zone = ZoneInfo(resolved.timezone)

    latest = await forward_target(source, recipe_id, recipe=resolved)
    if session_date is None:
        if latest.get("status") != "ready" or latest.get("sessionDate") is None:
            return _blocked_result(
                code=f"session_{latest.get('status')}",
                message=t("Today's exchange session is not ready ({status}).", status=latest.get("status")),
                workspace_id=workspace_id, binding_id=binding_id, revision=revision, recipe=resolved,
                session_date=None, session=latest,
            )
        target_day = date.fromisoformat(str(latest["sessionDate"]))
        session = await forward_session(source, recipe_id, target_date=target_day, recipe=resolved)
        if session["status"] != "ready":
            return _blocked_result(
                code=f"session_{session['status']}",
                message=t("Today's exchange session is not ready ({status}).", status=session["status"]),
                workspace_id=workspace_id, binding_id=binding_id, revision=revision, recipe=resolved,
                session_date=target_day, session=session,
            )
    else:
        target_day = session_date
        session = await forward_session(source, recipe_id, target_date=target_day, recipe=resolved)
        if session["status"] != "ready":
            code = f"session_{session['status']}"
            detail = session.get("sessionDate")
            return _blocked_result(
                code=code,
                message=(f"目标交易日 {target_day.isoformat()} 尚未收盘或不是交易日（{session['status']}）。"
                         if code == "session_waiting_market" else
                         f"目标交易日 {target_day.isoformat()} 不是已验证的交易日（{session['status']}）。"),
                workspace_id=workspace_id, binding_id=binding_id, revision=revision, recipe=resolved,
                session_date=date.fromisoformat(detail) if isinstance(detail, str) else target_day, session=session,
            )

    day_iso = target_day.isoformat()
    valid_until = datetime.fromisoformat(str(session["validUntil"]))
    now_local = _now_utc().astimezone(zone)
    realtime = bool(latest.get("status") == "ready" and latest.get("sessionDate") == day_iso
                    and now_local < valid_until)
    # Publication deadline only applies to an initial real-time current-day publication. Late data/backfill
    # revisions of an existing or historical day are allowed and are marked non-realtime below.
    valid_until_ms = to_utc_ms(valid_until)

    # Read receipts as a clue only; absence or a non-qualifying receipt never blocks actual coverage verification.
    receipt = None
    receipt_hint = None
    try:
        ready = await forward_ready(source, recipe_id, session_date=target_day, recipe=resolved)
        if ready.get("status") == "ready":
            receipt = ready.get("receipt")
        else:
            receipt_hint = {"status": ready.get("status"), "code": ready.get("code"),
                            "message": ready.get("message")}
    except DomainError as exc:
        if exc.code != "calendar_unknown":
            receipt_hint = {"status": "unknown", "code": exc.code, "message": exc.message}
    except Exception as exc:  # noqa: BLE001 - receipts are clues, not gates
        receipt_hint = {"status": "unknown", "code": type(exc).__name__, "message": str(exc)}

    await _emit(progress, {"phase": "reading", "done": 0, "total": None,
                           "message": "读取行情数据准备中"})
    is_quant = getattr(resolved, "source_kind", "builtin") == "quant_signal"
    computation: WatchComputation | None = None
    if is_quant:
        from .providers.quant_signal import (
            QuantSignalProvider,
            collect_quant_suspension_evidence,
            quant_evaluate,
        )

        provider = quant_provider
        if provider is None and hasattr(source, "score") and hasattr(source, "workspace"):
            provider = source
        if provider is None:
            source_ctx = getattr(source, "ctx", None) or getattr(getattr(source, "client", None), "ctx", None)
            if source_ctx is not None:
                provider = QuantSignalProvider(source_ctx, workspace_id)
        if provider is None:
            return _blocked_result(code="quant_unavailable", message="Quant signal provider is unavailable.",
                                   workspace_id=workspace_id, binding_id=binding_id, revision=revision,
                                   recipe=resolved, session_date=target_day, session=session)
        try:
            await _check_cancelled(should_cancel, store, workspace_id, actor)
            score = await provider.score(resolved, target_day)
        except DomainError as exc:
            if exc.code == "attempt_cancelled":
                raise
            return _blocked_result(code=exc.code, message=exc.message, workspace_id=workspace_id,
                                   binding_id=binding_id, revision=revision, recipe=resolved,
                                   session_date=target_day, session=session)
        except Exception as exc:  # noqa: BLE001 - scoring failure is a stable blocked code
            return _blocked_result(code="quant_signal_error", message=str(exc) or type(exc).__name__,
                                   workspace_id=workspace_id, binding_id=binding_id, revision=revision,
                                   recipe=resolved, session_date=target_day, session=session)
        suspension_evidence = await collect_quant_suspension_evidence(source, resolved, score, target_day)
        await _check_cancelled(should_cancel, store, workspace_id, actor)
        await _emit(progress, {"phase": "validating", "message": "校验 Quant 评分与数据完整性"})  # i18n: ignore
        bundle, verdict, computation = await asyncio.to_thread(
            quant_evaluate, resolved, score, allow_tentative=allow_tentative,
            suspension_evidence=suspension_evidence,
        )
    else:
        try:
            await _check_cancelled(should_cancel, store, workspace_id, actor)
            bundle: WatchInputBundle = await _collect_bundle(source, resolved, target_day,
                                                             progress=progress, should_cancel=should_cancel)
        except DomainError as exc:
            if exc.code == "attempt_cancelled":
                raise
            return _blocked_result(code=exc.code, message=exc.message, workspace_id=workspace_id,
                                   binding_id=binding_id, revision=revision, recipe=resolved,
                                   session_date=target_day, session=session)
        if bundle.session_date != target_day:
            raise DomainError(
                code="session_date_mismatch",
                message="bundle sessionDate does not match the target session",
                details={"bundle": bundle.session_date.isoformat(), "target": day_iso},
            )
        await _check_cancelled(should_cancel, store, workspace_id, actor)

    observed_at = _now_utc().astimezone(zone).isoformat(timespec="seconds")
    forward_evidence: dict[str, Any] = {
        "session": {
            "sessionDate": session["sessionDate"],
            "closeAt": session["closeAt"],
            "validUntil": session["validUntil"],
        },
        "observedAt": observed_at,
        "realtime": realtime,
        "receiptHint": receipt_hint,
    }
    if receipt is not None:
        forward_evidence["receipt"] = receipt

    if not is_quant:
        await _emit(progress, {"phase": "validating", "message": "校验股票池与数据完整性"})
        verdict: ReadinessVerdict = await asyncio.to_thread(
            evaluate_watch_readiness, bundle, resolved, allow_tentative=allow_tentative,
        )
    await _check_cancelled(should_cancel, store, workspace_id, actor)

    if not verdict.ready:
        next_at = None
        missing_list = list(verdict.missing_stocks)
        if any(code in {"coverage_unexplained", "market_incomplete", "signal_stale"} for code in verdict.blocking_codes):
            next_at = next_backfill_iso(target_day, now_local)
        await _emit(progress, {"phase": "blocked", "message": "数据校验未通过",
                               "blockingCodes": list(verdict.blocking_codes)})
        slot_id = await asyncio.to_thread(
            store.ensure_slot, workspace_id, binding_id, revision, resolved.market, target_day,
            Channel.WATCH, Mode.FORWARD,
        )
        blocked = await asyncio.to_thread(
            _record_blocked_attempt, store,
            workspace_id=workspace_id, binding_id=binding_id, revision=revision, market=resolved.market,
            session_date=target_day, mode=Mode.FORWARD, recipe=resolved, verdict=verdict, actor=actor,
            lease_ttl_ms=_LEASE_TTL_MS, explicit_validation=manual,
            members_revision=(bundle.members_meta or {}).get("revision"),
        )
        return {**blocked, "forwardEvidence": forward_evidence, "missingStocks": missing_list,
                "nextBackfillAt": next_at, "realtime": realtime}

    if computation is None:
        await _emit(progress, {"phase": "computing", "message": "计算全榜排名与匹配分"})
        computation = await asyncio.to_thread(
            compute_daily_watch, bundle, resolved, readiness=verdict, allow_tentative=allow_tentative,
        )
    await _check_cancelled(should_cancel, store, workspace_id, actor)

    previous = await asyncio.to_thread(
        store.latest_watch_snapshot_before,
        workspace_id, binding_id=binding_id, revision=revision, market=resolved.market,
        channel=Channel.WATCH, mode=Mode.FORWARD, before_date=target_day,
        recipe_id=resolved.recipe_id, recipe_digest=resolved.digest(),
    )
    gap_days: list[str] | None = None
    if previous is not None:
        prev_day = date.fromisoformat(previous["sessionDate"])
        try:
            gap_days = await source.trading_days_between(resolved.calendar_id, prev_day, target_day)
        except Exception:  # noqa: BLE001 - comparison gap can be derived from bundle calendar later
            gap_days = None

    # Re-evaluate the realtime window now (compute/collect may have crossed the next open).
    observed_local = _now_utc().astimezone(zone)
    realtime = bool(realtime and observed_local < valid_until)
    deadline_ms = valid_until_ms if realtime else None
    next_at = next_backfill_iso(target_day, observed_local) if verdict.tentative else None

    await _emit(progress, {"phase": "writing", "message": "写入榜单快照"})
    slot_id = await asyncio.to_thread(
        store.ensure_slot, workspace_id, binding_id, revision, resolved.market, target_day,
        Channel.WATCH, Mode.FORWARD,
    )
    await _check_cancelled(should_cancel, store, workspace_id, actor)
    lease: Lease = await asyncio.to_thread(
        store.acquire_lease, workspace_id, slot_id, actor, _LEASE_TTL_MS, explicit_validation=manual,
    )
    try:
        try:
            persisted = await asyncio.to_thread(
                _persist_watch_bundle,
                store,
                workspace_id=workspace_id,
                binding_id=binding_id,
                revision=revision,
                session_date=target_day,
                recipe=resolved,
                bundle=bundle,
                mode=Mode.FORWARD,
                actor=actor,
                lease_ttl_ms=_LEASE_TTL_MS,
                explicit_validation=manual,
                trusted_suspension_sources=SUSPENSION_EVIDENCE_SOURCES,
                strict_fact_coverage=True,
                gap_days_override=gap_days,
                observed_at=observed_at,
                held_lease=lease,
                prepared=computation,
                forward_evidence=forward_evidence,
                valid_until_ms=deadline_ms,
                allow_tentative=allow_tentative,
                next_backfill_at=next_at,
                realtime=realtime,
            )
        except DomainError as exc:
            if exc.code == "publication_expired":
                # The live window closed mid-write; retry as a non-realtime revision/backfill without deadline.
                persisted = await asyncio.to_thread(
                    _persist_watch_bundle,
                    store,
                    workspace_id=workspace_id,
                    binding_id=binding_id,
                    revision=revision,
                    session_date=target_day,
                    recipe=resolved,
                    bundle=bundle,
                    mode=Mode.FORWARD,
                    actor=actor,
                    lease_ttl_ms=_LEASE_TTL_MS,
                    explicit_validation=manual,
                    trusted_suspension_sources=SUSPENSION_EVIDENCE_SOURCES,
                    strict_fact_coverage=True,
                    gap_days_override=gap_days,
                    observed_at=observed_at,
                    held_lease=lease,
                    prepared=computation,
                    forward_evidence=forward_evidence,
                    valid_until_ms=None,
                    allow_tentative=allow_tentative,
                    next_backfill_at=next_at,
                    realtime=False,
                )
                realtime = False
            else:
                raise
    finally:
        await asyncio.to_thread(_release_quietly, store, workspace_id, slot_id, lease.token)
    await _emit(progress, {"phase": "done", "message": "榜单已写入", "snapshotId": persisted.get("snapshotId")})
    return {**persisted, "forwardEvidence": forward_evidence, "realtime": realtime,
            "nextBackfillAt": next_at if persisted.get("tentative") else persisted.get("nextBackfillAt")}



def _resolve_recipe_placeholder(store: Any, workspace_id: str, recipe_id: str,
                                recipe: DailyWatchRecipe | None) -> DailyWatchRecipe:
    if recipe is not None:
        return recipe
    if hasattr(store, "get_custom_recipe"):
        try:
            found = store.get_custom_recipe(workspace_id, recipe_id)
            if found is not None:
                return found
        except Exception:  # noqa: BLE001
            pass
    return get_recipe(recipe_id)
