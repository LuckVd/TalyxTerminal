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
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import t

from .domain import (
    SUSPENSION_EVIDENCE_SOURCES,
    Channel,
    DomainError,
    JobState,
    Mode,
    Validity,
    to_utc_ms,
)
from .recipes import DailyWatchRecipe, get_recipe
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


async def forward_session(source, recipe_id: str) -> dict:
    """Evaluate today's exchange session in ``recipe.timezone``.

    Returns ``{sessionDate, status, closeAt, validUntil}`` where ``status`` is one of
    ``'ready'``, ``'closed'``, ``'waiting_market'``, or ``'calendar_unknown'``. All returned ISO
    timestamps carry the recipe timezone offset (e.g. ``+08:00`` for XSHG).
    """
    recipe = get_recipe(recipe_id)
    zone = ZoneInfo(recipe.timezone)
    now_local = _now_utc().astimezone(zone)
    today = now_local.date()
    today_iso = today.isoformat()
    unknown = {"sessionDate": None, "status": "calendar_unknown", "closeAt": None, "validUntil": None}

    try:
        calendar = await _calendar_window(source, recipe, start=today, end=today)
    except DomainError as exc:
        if exc.code == "calendar_unknown":
            return unknown
        raise
    except Exception as exc:  # noqa: BLE001 - unreadable calendar has no verified evidence
        raise DomainError(
            code="calendar_unknown",
            message="exchange calendar could not be read",
            details={"calendarId": recipe.calendar_id, "reason": type(exc).__name__},
        ) from exc

    if not _is_verified_calendar_for_day(calendar, recipe, today_iso):
        return unknown

    sessions = sorted(
        (s for s in calendar["sessions"] if isinstance(s, dict)),
        key=lambda s: str(s.get("date") or ""),
    )
    today_session = next((s for s in sessions if str(s.get("date") or "") == today_iso), None)
    if today_session is None:
        return {"sessionDate": None, "status": "closed", "closeAt": None, "validUntil": None}

    parsed_close = _parse_moment(today_session.get("close"), zone)
    if parsed_close is None:
        return unknown
    close_local, _ = parsed_close
    if close_local.date() != today:
        return unknown

    close_iso = close_local.isoformat()
    if now_local < close_local:
        return {"sessionDate": today_iso, "status": "waiting_market", "closeAt": close_iso, "validUntil": None}

    # Determine validUntil: next verified trading session open when available, else tomorrow 09:00 local.
    next_open: datetime | None = None
    next_session = next((s for s in sessions if str(s.get("date") or "") > today_iso), None)
    if next_session is None:
        covered_until_str = _parse_iso_date_strict(str(calendar.get("coveredUntil") or "")[:10])
        if covered_until_str is not None and covered_until_str > today_iso:
            next_start = today + timedelta(days=1)
            next_end = min(date.fromisoformat(covered_until_str), today + timedelta(days=_NEXT_SESSION_LOOKAHEAD_DAYS))
            if next_end >= next_start:
                try:
                    future_cal = await _calendar_window(source, recipe, start=next_start, end=next_end)
                    if (
                        isinstance(future_cal, dict)
                        and future_cal.get("evidence") == "verified"
                        and isinstance(future_cal.get("sessions"), (list, tuple))
                    ):
                        future_sessions = sorted(
                            (s for s in future_cal["sessions"] if isinstance(s, dict)),
                            key=lambda s: str(s.get("date") or ""),
                        )
                        next_session = next((s for s in future_sessions if str(s.get("date") or "") > today_iso), None)
                except DomainError as exc:
                    if exc.code != "calendar_unknown":
                        raise

    if next_session is not None:
        parsed_open = _parse_moment(next_session.get("open"), zone)
        if parsed_open is not None and parsed_open[0] > close_local:
            next_open = parsed_open[0]

    tomorrow = today + timedelta(days=1)
    fallback_until = datetime(
        tomorrow.year, tomorrow.month, tomorrow.day,
        _FALLBACK_VALID_UNTIL_HOUR, _FALLBACK_VALID_UNTIL_MINUTE, 0,
        tzinfo=zone,
    )
    valid_until = next_open if next_open is not None else fallback_until
    return {
        "sessionDate": today_iso,
        "status": "ready",
        "closeAt": close_iso,
        "validUntil": valid_until.isoformat(),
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
    return _index_target_symbol(targets[0], recipe.market) == recipe.index_symbol


def _active_job_conflicts(job: dict[str, Any], recipe: DailyWatchRecipe) -> bool:
    if str(job.get("state") or "") not in _ACTIVE_DOWNLOAD_STATES:
        return False
    request = job.get("request")
    if not isinstance(request, dict):
        return True
    target_count = request.get("targetCount")
    if isinstance(target_count, bool) or not isinstance(target_count, int) or target_count != 1:
        return True
    return _is_index_job(job, recipe)


def _evaluate_receipt(
    job: dict[str, Any],
    recipe: DailyWatchRecipe,
    *,
    zone: ZoneInfo,
    session_iso: str,
    close_ns: int,
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Validate one ``market.downloads`` job as a strict post-close completion receipt."""
    if not isinstance(job, dict):
        return None, ("download_receipt_invalid", "download record is not an object")

    job_id = job.get("jobId")
    if not isinstance(job_id, str) or not job_id.strip():
        return None, ("download_receipt_invalid", "download record lacks a valid jobId")

    created_ns = _parse_ns(job.get("createdAt"))
    if created_ns is None:
        return None, ("download_receipt_invalid", "download record lacks a valid nanosecond createdAt")
    try:
        created_local = _ns_to_local(created_ns, zone)
    except (ValueError, OverflowError, OSError):
        return None, ("download_receipt_invalid", "download createdAt is out of range")
    if created_local.date().isoformat() != session_iso or created_ns < close_ns:
        return None, ("no_post_close_download", "download was not created after today's market close")

    request = job.get("request")
    if not isinstance(request, dict):
        return None, ("download_receipt_invalid", "download record lacks request metadata")
    env = request.get("environment")
    if env is not None and env != "production":
        return None, ("download_non_production", "download did not target the production environment")

    targets = request.get("targets")
    target_count = request.get("targetCount")
    if (
        not isinstance(targets, (list, tuple))
        or len(targets) != 1
        or isinstance(target_count, bool)
        or not isinstance(target_count, int)
        or target_count != 1
    ):
        return None, ("download_target_mismatch", "download must target solely the recipe index")

    first_target = targets[0]
    index_symbol = _index_target_symbol(first_target, recipe.market)
    if not recipe.index_symbol or index_symbol != recipe.index_symbol:
        return None, ("download_target_mismatch", f"download target does not match index {recipe.index_symbol}")

    mem_from_day, _, mem_from_ok = _parse_bound_date_or_ns(first_target.get("membersFrom"), zone)
    mem_until_day, _, mem_until_ok = _parse_bound_date_or_ns(first_target.get("membersUntil"), zone)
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
        return None, ("download_range_incomplete", "download start is after today's session")
    if end_ns is not None and end_ns < close_ns:
        return None, ("download_range_incomplete", "download end is before today's close")
    if end_day is not None and end_day < session_iso:
        return None, ("download_range_incomplete", "download end is before today's session")

    state = str(job.get("state") or "")
    if state != "completed":
        return None, ("download_not_completed", f"download job state is '{state}', not 'completed'")
    if job.get("interruption") is not None or job.get("waitingFor") is not None:
        return None, ("download_not_completed", "download job carries an unresolved interruption or wait state")

    done, total, failed = job.get("done"), job.get("total"), job.get("failed")
    if (
        isinstance(done, bool) or not isinstance(done, int)
        or isinstance(total, bool) or not isinstance(total, int)
        or isinstance(failed, bool) or not isinstance(failed, int)
    ):
        return None, ("download_progress_unknown", "download progress counters are missing or invalid")
    if failed != 0:
        return None, ("download_has_failures", f"download job recorded {failed} failed item(s)")
    if total <= 0 or done != total:
        return None, ("download_incomplete", f"download job finished {done}/{total} items")

    expected = recipe.expected_constituent_count
    if expected is None or expected < 1:
        return None, ("download_universe_unknown", "recipe does not define expected_constituent_count")
    min_items = expected * _REQUIRED_KINDS_COUNT
    if total < min_items:
        return None, (
            "download_items_insufficient",
            f"download total {total} is below the required lower bound {min_items} for {recipe.index_symbol}",
        )

    rows = job.get("rows")
    bytes_count = job.get("bytes")
    receipt: dict[str, Any] = {
        "jobId": job_id,
        "state": state,
        "createdAt": created_local.isoformat(),
        "indexSymbol": index_symbol,
        "targetCount": target_count,
        "kinds": list(kinds),
        "start": start_day,
        "end": end_day,
        "done": done,
        "total": total,
        "failed": failed,
    }
    if isinstance(rows, int) and not isinstance(rows, bool):
        receipt["rows"] = rows
    if isinstance(bytes_count, int) and not isinstance(bytes_count, bool):
        receipt["bytes"] = bytes_count
    return receipt, None


async def forward_ready(source, recipe_id: str) -> dict:
    """Low-cost read-only check for today's completed post-close Market download receipt.

    Reads public ``market.downloads`` scoped to ``source.workspace`` (newest-first). Returns
    ``{status: 'ready', receipt: {...}}`` only when every strict criterion holds; otherwise returns
    ``{status: 'waiting_market', code, message}``. Never fabricates a ``completedAt`` timestamp.
    """
    recipe = get_recipe(recipe_id)
    session = await forward_session(source, recipe_id)
    if session["status"] != "ready":
        return {
            "status": "waiting_market",
            "code": f"session_{session['status']}",
            "message": t("Exchange session is not ready for a live run ({status}).", status=session["status"]),
        }

    zone = ZoneInfo(recipe.timezone)
    session_iso = str(session["sessionDate"])
    close_ns = _parse_iso_ns_strict(session["closeAt"], field_name="closeAt")

    try:
        jobs = await _read_download_jobs(source)
    except DomainError as exc:
        if exc.code == "market_incomplete":
            return {
                "status": "waiting_market",
                "code": "market_incomplete",
                "message": t("The market's download records could not be read completely."),
            }
        raise

    if not jobs:
        return {
            "status": "waiting_market",
            "code": "no_download_receipt",
            "message": t("This workspace has no market download records yet."),
        }

    # Block immediately if a matching or ambiguous download is actively writing.
    for job in jobs:
        if isinstance(job, dict) and _active_job_conflicts(job, recipe):
            return {
                "status": "waiting_market",
                "code": "download_in_progress",
                "message": t("A related market download is still in progress."),
            }

    # Evaluate newest-first by createdAt (stable tie-break by original list order).
    indexed = list(enumerate(jobs))
    indexed.sort(key=lambda pair: (_parse_ns(pair[1].get("createdAt")) if isinstance(pair[1], dict) else -1, -pair[0]),
                 reverse=True)

    matching_failure: tuple[str, str] | None = None
    post_close_failure: tuple[str, str] | None = None
    for _, job in indexed:
        receipt, failure = _evaluate_receipt(job, recipe, zone=zone, session_iso=session_iso, close_ns=close_ns)
        if receipt is not None:
            return {"status": "ready", "receipt": receipt}
        if failure is not None and isinstance(job, dict):
            created_ns = _parse_ns(job.get("createdAt"))
            if created_ns is not None and created_ns >= close_ns:
                if _is_index_job(job, recipe) and matching_failure is None:
                    matching_failure = failure
                if post_close_failure is None:
                    post_close_failure = failure

    code, message = matching_failure or post_close_failure or (
        "no_post_close_download",
        f"no completed post-close download receipt for {recipe.index_symbol} on {session_iso}",
    )
    return {"status": "waiting_market", "code": code, "message": message}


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
) -> dict:
    """Run today's real post-close daily watch under ``mode="forward"``.

    Returns the same structure as ``run_watch_day_async``:
    - published: ``status="published"``, ``published=True``, ``snapshotId``, ``reused``, ``payload``.
    - blocked: ``status="blocked"``, ``published=False``, ``blockingCodes``, ``snapshotId=None``,
      ``payload=None``.
    """
    if getattr(source, "workspace", None) != workspace_id:
        raise DomainError(
            code="workspace_context_mismatch",
            message="the Market source's trusted workspace does not match this watch run",
        )
    if session_date is not None and (isinstance(session_date, datetime) or not isinstance(session_date, date)):
        raise DomainError(code="invalid_input", message="session_date must be a date")

    recipe = get_recipe(recipe_id)
    zone = ZoneInfo(recipe.timezone)

    session = await forward_session(source, recipe_id)
    if session["status"] != "ready":
        return _blocked_result(
            code=f"session_{session['status']}",
            message=t("Today's exchange session is not ready ({status}).", status=session["status"]),
            workspace_id=workspace_id,
            binding_id=binding_id,
            revision=revision,
            recipe=recipe,
            session_date=session_date,
            session=session,
        )

    today = date.fromisoformat(str(session["sessionDate"]))
    if session_date is not None and session_date != today:
        raise DomainError(
            code="session_date_mismatch",
            message="forward watch only runs for today's closed session",
            details={"requested": session_date.isoformat(), "today": today.isoformat()},
        )

    ready = await forward_ready(source, recipe_id)
    if ready["status"] != "ready":
        return _blocked_result(
            code="waiting_market",
            message=str(ready.get("message") or ready.get("code") or "waiting for post-close market data"),
            workspace_id=workspace_id,
            binding_id=binding_id,
            revision=revision,
            recipe=recipe,
            session_date=today,
            session=session,
        )

    receipt = ready["receipt"]
    valid_until_ms = to_utc_ms(datetime.fromisoformat(str(session["validUntil"])))

    bundle: WatchInputBundle = await source.collect(recipe, today)
    if bundle.session_date != today:
        raise DomainError(
            code="session_date_mismatch",
            message="bundle sessionDate does not match today's closed session",
            details={"bundle": bundle.session_date.isoformat(), "today": today.isoformat()},
        )
    observed_at = _now_utc().astimezone(zone).isoformat(timespec="seconds")
    forward_evidence = {
        "session": {
            "sessionDate": session["sessionDate"],
            "closeAt": session["closeAt"],
            "validUntil": session["validUntil"],
        },
        "receipt": receipt,
        "observedAt": observed_at,
    }

    slot_id = await asyncio.to_thread(
        store.ensure_slot,
        workspace_id, binding_id, revision, recipe.market, today, Channel.WATCH, Mode.FORWARD,
    )
    lease: Lease = await asyncio.to_thread(
        store.acquire_lease,
        workspace_id, slot_id, actor, _LEASE_TTL_MS, explicit_validation=False,
    )

    try:
        verdict: ReadinessVerdict = evaluate_watch_readiness(bundle, recipe)
        if not verdict.ready:
            blocked = await asyncio.to_thread(
                _record_blocked_attempt,
                store,
                workspace_id=workspace_id,
                binding_id=binding_id,
                revision=revision,
                market=recipe.market,
                session_date=today,
                mode=Mode.FORWARD,
                recipe=recipe,
                verdict=verdict,
                actor=actor,
                lease_ttl_ms=_LEASE_TTL_MS,
                explicit_validation=False,
                members_revision=(bundle.members_meta or {}).get("revision"),
                held_lease=lease,
            )
            return {**blocked, "forwardEvidence": forward_evidence}

        computation: WatchComputation = compute_daily_watch(bundle, recipe, readiness=verdict)

        previous = await asyncio.to_thread(
            store.latest_watch_snapshot_before,
            workspace_id,
            binding_id=binding_id,
            revision=revision,
            market=recipe.market,
            channel=Channel.WATCH,
            mode=Mode.FORWARD,
            before_date=today,
            recipe_id=recipe.recipe_id,
            recipe_digest=recipe.digest(),
        )
        gap_days: list[str] | None = None
        if previous is not None:
            prev_day = date.fromisoformat(previous["sessionDate"])
            gap_days = await source.trading_days_between(recipe.calendar_id, prev_day, today)

        # Enforce publication deadline before persisting (defensive guard alongside store.publish_snapshot).
        if _store_now_ms(store) >= valid_until_ms:
            return _blocked_result(
                code="publication_expired",
                message="the publication window closed before the snapshot could be written",
                workspace_id=workspace_id,
                binding_id=binding_id,
                revision=revision,
                recipe=recipe,
                session_date=today,
                session=session,
                forward_evidence=forward_evidence,
            )

        try:
            persisted = await asyncio.to_thread(
                _persist_watch_bundle,
                store,
                workspace_id=workspace_id,
                binding_id=binding_id,
                revision=revision,
                session_date=today,
                recipe=recipe,
                bundle=bundle,
                mode=Mode.FORWARD,
                actor=actor,
                lease_ttl_ms=_LEASE_TTL_MS,
                explicit_validation=False,
                trusted_suspension_sources=SUSPENSION_EVIDENCE_SOURCES,
                strict_fact_coverage=True,
                gap_days_override=gap_days,
                observed_at=observed_at,
                held_lease=lease,
                prepared=computation,
                forward_evidence=forward_evidence,
                valid_until_ms=valid_until_ms,
            )
            return {**persisted, "forwardEvidence": forward_evidence}
        except DomainError as exc:
            if exc.code == "publication_expired":
                return _blocked_result(
                    code="publication_expired",
                    message="the publication window closed before the snapshot was committed",
                    workspace_id=workspace_id,
                    binding_id=binding_id,
                    revision=revision,
                    recipe=recipe,
                    session_date=today,
                    session=session,
                    forward_evidence=forward_evidence,
                )
            raise
    finally:
        await asyncio.to_thread(_release_quietly, store, workspace_id, slot_id, lease.token)
