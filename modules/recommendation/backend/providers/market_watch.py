"""Read-only Market provider for daily watch lists: strictly public ``MarketClient`` actions with ``fill="none"``.

Never triggers ``market.fetch``, never calls ``market.read_data`` (which implicitly fills), never touches Market's
private SQLite or files, and strictly bounds every query to ``<= session_date`` / ``asOf <= session_close(D)``.
"""
from __future__ import annotations

import asyncio
import copy
import os
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from modules.market.public.python.client import MarketClient
from vocabulary.instruments import MarketInstrument, ohlcv_series

from ..domain import DomainError, ReasonCode
from ..recipes import DailyWatchRecipe, pool_index_symbols
from ..watch_engine import WatchInputBundle

_WINDOW_BUFFER_TRADING_DAYS = 25
_CALENDAR_LOOKBACK_DAYS = 560
_CLS_LOOKBACK_DAYS = 540
_DEFAULT_CONCURRENCY = 8
_TERMINAL_TASK_STATES = frozenset({"completed", "failed", "cancelled", "interrupted"})


@runtime_checkable
class WatchMarketSource(Protocol):
    """Async read-only Market source for one workspace's daily watch evaluation."""

    workspace: str

    async def collect(self, recipe: DailyWatchRecipe, session_date: date) -> WatchInputBundle: ...

    async def trading_days_between(self, calendar_id: str, after_date: date, before_date: date) -> list[str]: ...


class ForwardMarketSource(WatchMarketSource, Protocol):
    """Additional workspace-scoped evidence required for a live, read-only observation."""

    async def calendar(self, calendar_id: str, start_date: date, end_date: date) -> dict[str, Any]: ...

    async def download_receipts(self) -> tuple[dict[str, Any], ...]: ...


def _table_rows(page: dict[str, Any]) -> list[dict[str, Any]]:
    names = [col["name"] for col in (page.get("columns") or [])]
    return [dict(zip(names, row, strict=True)) for row in (page.get("rows") or [])]


def _merge_composite_members(
    member_responses: list[tuple[str, dict[str, Any]]],
    *,
    day_iso: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Merge component member documents by ``instrumentId`` into a complete composite pool metadata block."""
    member_rows: list[dict[str, Any]] = []
    seen_instrument_ids: set[str] = set()
    components_meta: list[dict[str, Any]] = []
    component_revisions: dict[str, Any] = {}
    total_unmapped = 0
    truncated_any = False
    pagination_errors: list[str] = []
    notes: list[str] = []
    problems: list[dict[str, Any]] = []
    meta_present_all = True
    total_pages = 0
    for symbol, res in member_responses:
        meta = dict(res["meta"][0]) if res["meta"] else {}
        revision = meta.get("revision")
        component_revisions[symbol] = revision
        component_problem = meta.get("problem")
        component = {
            "indexSymbol": symbol,
            "revision": revision,
            "source": meta.get("source"),
            "total": res["total"],
            "received": res["received"],
            "pages": res["pages"],
            "truncated": bool(res["truncated"]),
            "paginationError": res["paginationError"],
            "metaPresent": bool(res["metaPresent"]),
            "unmapped": res["unmapped"],
            "problem": component_problem,
        }
        components_meta.append(component)
        if component_problem:
            problems.append({"component": symbol, "problem": component_problem})
        if not res["rows"]:
            problems.append({
                "component": symbol,
                "problem": {"code": "missing_component_members",
                            "message": f"成分指数 {symbol} 在 {day_iso} 未返回任何成分股"},  # i18n: ignore
            })
        if not res["metaPresent"] or not res["meta"]:
            meta_present_all = False
        if res["truncated"]:
            truncated_any = True
        if res["paginationError"]:
            pagination_errors.append(f"{symbol}: {res['paginationError']}")
        if res["note"]:
            notes.append(str(res["note"]))
        total_unmapped += int(res["unmapped"] or 0)
        total_pages += int(res["pages"] or 0)
        for row in res["rows"]:
            iid = row.get("instrumentId")
            if iid:
                if str(iid) in seen_instrument_ids:
                    continue
                seen_instrument_ids.add(str(iid))
            member_rows.append(row)
    revisions_valid = all(
        isinstance(rev, int) and not isinstance(rev, bool) and rev > 0
        for rev in component_revisions.values()
    )
    members_meta: dict[str, Any] = {
        "revision": sum(int(rev) for rev in component_revisions.values()) if revisions_valid else 0,
        "componentRevisions": component_revisions,
        "components": components_meta,
        "total": len(member_rows),
        "componentTotalSum": sum(int(c["total"] or 0) for c in components_meta),
        "received": len(member_rows),
        "pages": total_pages,
        "truncated": truncated_any,
        "paginationError": "; ".join(pagination_errors) or None,
        "metaPresent": meta_present_all,
        "unmapped": total_unmapped,
        "note": " · ".join(notes) if notes else None,
        "composite": True,
    }
    if problems:
        members_meta["problem"] = problems[0] if len(problems) == 1 else problems
    return member_rows, members_meta, component_revisions


def _local_midnight_ns(day: date, timezone: str) -> int:
    moment = datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(timezone))
    return int(moment.astimezone(UTC).timestamp()) * 1_000_000_000


def _iso_to_ns(text: str) -> int:
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    delta = moment.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _format_local_iso(text: str, timezone: str) -> str:
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(ZoneInfo(timezone)).isoformat()


def _ns_to_local_date(ns_text: str, timezone: str) -> str:
    return datetime.fromtimestamp(int(ns_text) / 1_000_000_000, tz=ZoneInfo(timezone)).date().isoformat()


class MarketWatchSource:
    """Formal read-only Market provider over the generated ``MarketClient`` (``fill="none"`` everywhere)."""

    def __init__(self, ctx, *, workspace: str, concurrency: int = _DEFAULT_CONCURRENCY,
                 suspension_evidence: dict[str, dict[str, Any]] | None = None,
                 instrument_timeout: float | None = None, cache_ttl: float = 120.0,
                 task_poll_interval: float | None = None, task_timeout: float | None = None):
        self.ctx = ctx
        self.workspace = workspace
        self.client = MarketClient(ctx)
        self._concurrency = max(1, int(concurrency))
        self._suspension_evidence = dict(suspension_evidence or {})
        self._instrument_timeout = float(
            instrument_timeout if instrument_timeout is not None
            else os.environ.get("TALYX_RECOMMENDATION_INSTRUMENT_TIMEOUT", "45")
        )
        self._task_poll_interval = max(0.0, float(
            task_poll_interval if task_poll_interval is not None
            else os.environ.get("TALYX_RECOMMENDATION_TASK_POLL_INTERVAL", "2")
        ))
        self._task_timeout = max(0.0, float(
            task_timeout if task_timeout is not None
            else os.environ.get("TALYX_RECOMMENDATION_TASK_TIMEOUT", "1800")
        ))
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._inflight: dict[tuple, asyncio.Task] = {}
        self.last_errors: dict[str, str] = {}

    def invalidate_cache(self) -> None:
        self._cache.clear()
        self.last_errors.clear()

    async def _cancel_server_task(self, task_id: str) -> None:
        try:
            await asyncio.wait_for(
                asyncio.shield(self.ctx.call("platform.tasks.cancel", {"taskId": task_id},
                                             workspace=self.workspace)),
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001 - best effort cleanup of the server-side task
            pass

    async def _wait_fetch_task(self, task_id: str) -> dict[str, Any]:
        """Poll ``platform.tasks.get`` until the ``market.fetch`` long task reaches a terminal state."""
        deadline = time.monotonic() + self._task_timeout if self._task_timeout > 0 else None
        try:
            while True:
                task = await self.ctx.call("platform.tasks.get", {"taskId": task_id},
                                           workspace=self.workspace)
                if not isinstance(task, dict):
                    raise DomainError(code="fetch_invalid_response",
                                      message="Market task status could not be read")
                state = str(task.get("state") or "")
                if state == "completed":
                    body = task.get("result")
                    if isinstance(body, dict):
                        result = dict(body)
                        # Only a result that omits its inner state defaults to completed; explicit interrupted /
                        # failed / cancelled / running states from market.fetch must pass through untouched.
                        if not result.get("state"):
                            result["state"] = "completed"
                        result["taskId"] = task_id
                        return result
                    return {"state": "completed", "taskId": task_id, "result": body}
                if state == "failed":
                    error = task.get("error")
                    result: dict[str, Any] = {"state": "failed", "taskId": task_id, "error": error}
                    if isinstance(error, dict):
                        if error.get("code"):
                            result["errorCode"] = error["code"]
                        if error.get("message"):
                            result["message"] = error["message"]
                    return result
                if state == "cancelled":
                    return {"state": "cancelled", "taskId": task_id}
                if deadline is not None and time.monotonic() >= deadline:
                    await self._cancel_server_task(task_id)
                    raise TimeoutError(f"market.fetch task {task_id} did not finish within {self._task_timeout}s")
                await asyncio.sleep(self._task_poll_interval)
        except asyncio.CancelledError:
            await self._cancel_server_task(task_id)
            raise

    async def fetch_gap(self, request: dict[str, Any]) -> Any:
        """Public ``market.fetch`` entry for the overnight gap backfill scheduler (writes only via public action)."""
        try:
            result = await self.client.fetch(request, workspace=self.workspace)
            if (isinstance(result, dict) and result.get("taskId")
                    and result.get("state") not in _TERMINAL_TASK_STATES | {"interrupted"}):
                return await self._wait_fetch_task(str(result["taskId"]))
            return result
        finally:
            self.invalidate_cache()

    async def _cached(self, key: tuple, loader):
        now = time.monotonic()
        found = self._cache.get(key)
        if found is not None and found[0] > now:
            return copy.deepcopy(found[1])
        inflight = self._inflight.get(key)
        if inflight is None:
            async def run():
                try:
                    value = await loader()
                    if self._cache_ttl > 0:
                        self._cache[key] = (time.monotonic() + self._cache_ttl, copy.deepcopy(value))
                    return value
                finally:
                    self._inflight.pop(key, None)
            inflight = asyncio.create_task(run())
            self._inflight[key] = inflight
        value = await asyncio.shield(inflight)
        return copy.deepcopy(value)

    async def _calendar_sessions(self, calendar_id: str, start_date: date, end_date: date) -> dict[str, Any]:
        sessions: list[dict[str, Any]] = []
        cursor: str | None = None
        metadata = None
        cursors: set[str] = set()
        while True:
            req: dict[str, Any] = {
                "calendarId": calendar_id,
                "startDate": start_date.isoformat(),
                "endDate": end_date.isoformat(),
                "limit": 500,
            }
            if cursor is not None:
                req["cursor"] = cursor
            page = await self.client.calendar_sessions(req, workspace=self.workspace)
            current = {k: page.get(k) for k in ("calendarId", "timezone", "evidence", "coveredFrom", "coveredUntil")}
            if metadata is not None and metadata != current:
                raise DomainError(code="calendar_unknown", message="calendar changed across pages")
            metadata = current
            sessions.extend(page.get("sessions") or [])
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if not cursor or cursor in cursors:
                raise DomainError(code="calendar_unknown", message="incomplete trading calendar")
            cursors.add(cursor)
        return {**metadata, "sessions": sessions}

    async def calendar(self, calendar_id: str, start_date: date, end_date: date) -> dict[str, Any]:
        return await self._calendar_sessions(calendar_id, start_date, end_date)

    async def trading_days_between(self, calendar_id: str, after_date: date, before_date: date) -> list[str]:
        """Exchange trading days strictly between ``after_date`` and ``before_date``."""
        if before_date <= after_date + timedelta(days=1):
            return []
        cal = await self._calendar_sessions(
            calendar_id, after_date + timedelta(days=1), before_date - timedelta(days=1),
        )
        return sorted(str(s["date"]) for s in cal["sessions"]
                      if after_date.isoformat() < str(s["date"]) < before_date.isoformat())

    async def _read_research_all(self, request: dict[str, Any]) -> dict[str, Any]:
        """Read all pages of one ``market.read_research`` query with ``fill="none"`` strictly forced (cached)."""
        key = ("research", repr(sorted((k, repr(v)) for k, v in request.items())))
        return await self._cached(key, lambda: self._read_research_all_uncached(request))

    async def _read_research_all_uncached(self, request: dict[str, Any]) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        meta: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        unmapped = 0
        note = None
        total: int | None = None
        pages = 0
        truncated = False
        pagination_error: str | None = None
        while True:
            req = {**request, "fill": "none", "limit": request.get("limit", 1000)}
            if cursor is not None:
                req["cursor"] = cursor
            page = await self.client.read_research(req, workspace=self.workspace)
            pages += 1
            rows.extend(_table_rows(page))
            for item in (page.get("meta") or []):
                if item not in meta:
                    meta.append(item)
            page_total = page.get("total")
            if page_total is not None:
                if isinstance(page_total, bool) or not isinstance(page_total, int) or page_total < 0:
                    pagination_error = "invalid_total"
                elif total is None:
                    total = page_total
                elif total != page_total:
                    pagination_error = "total_changed_across_pages"
            unmapped = max(unmapped, int(page.get("unmapped") or 0))
            if page.get("note") is not None:
                note = page.get("note")
            next_cursor = page.get("nextCursor")
            if next_cursor is None:
                break
            next_cursor_str = str(next_cursor)
            if next_cursor_str in seen_cursors:
                truncated = True
                pagination_error = "repeated_cursor"
                break
            seen_cursors.add(next_cursor_str)
            cursor = next_cursor_str
        return {
            "rows": rows,
            "meta": meta,
            "total": total,
            "received": len(rows),
            "pages": pages,
            "truncated": truncated,
            "paginationError": pagination_error,
            "unmapped": unmapped,
            "note": note,
            "metaPresent": bool(meta),
        }

    async def _instruments_get_all(self, symbols: list[str], *, at: str) -> dict[str, dict[str, Any]]:
        key = ("instruments", at, tuple(symbols))
        return await self._cached(key, lambda: self._instruments_get_all_uncached(symbols, at=at))

    async def _instruments_get_all_uncached(self, symbols: list[str], *, at: str) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        unique = list(dict.fromkeys(symbols))
        for first in range(0, len(unique), 200):
            batch = unique[first : first + 200]
            cursor: str | None = None
            while True:
                req: dict[str, Any] = {"symbols": batch, "at": at, "limit": 200}
                if cursor is not None:
                    req["cursor"] = cursor
                page = await self.client.instruments_get(req, workspace=self.workspace)
                for item in (page.get("items") or []):
                    if item.get("status") in {"found", "redirect"} and item.get("instrument"):
                        inst = item["instrument"]
                        found[inst["instrumentId"]] = inst
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
        return found

    async def download_receipts(self) -> tuple[dict[str, Any], ...]:
        # Old queued/interrupted work can be resumed; the replay sample of 120 jobs is insufficient here.
        return await self._read_downloads(complete=True)

    async def collect_suspensions(self, instrument_ids: list[str], day_iso: str,
                                  cutoff_iso: str) -> dict[str, dict[str, Any]]:
        """Read trusted suspension evidence for the given instruments on one session (strictly ``fill="none"``)."""
        suspect = [str(iid) for iid in dict.fromkeys(instrument_ids) if iid]
        if not suspect:
            return {}
        result = await self._read_research_all({
            "data": "suspensions",
            "symbols": suspect,
            "start": day_iso,
            "end": day_iso,
            "asOf": cutoff_iso,
            "limit": 1000,
        })
        meta_by_id: dict[str, dict[str, Any]] = {}
        for meta in result.get("meta") or []:
            if isinstance(meta, dict) and meta.get("instrumentId"):
                meta_by_id[str(meta["instrumentId"])] = meta
        evidence: dict[str, dict[str, Any]] = {}
        for row in result.get("rows") or []:
            if not isinstance(row, dict):
                continue
            iid = str(row.get("instrumentId") or "")
            start_day = row.get("start")
            end_day = row.get("end")
            if not iid or not start_day or not end_day:
                continue
            meta = meta_by_id.get(iid) or {}
            source = str(row.get("sourceId") or ((meta.get("source") or {}).get("sourceId") or ""))
            if not source:
                continue
            receipt = {
                "sourceId": source,
                "revision": meta.get("revision"),
                "fetchedAt": row.get("fetchedAt"),
                "identityRevision": meta.get("identityRevision"),
                "documentId": iid,
            }
            if not receipt["fetchedAt"]:
                receipt["fetchedAt"] = meta.get("fetchedAt")
            evidence[iid] = {
                "suspended": True,
                "evidence": {
                    "source": source,
                    "from": str(start_day),
                    "to": str(end_day),
                    "receipt": receipt,
                },
            }
        return evidence

    async def _collect_suspensions(self, mapped_ids: list[str], instruments: dict[str, dict[str, Any]],
                                   bars_map: dict[str, dict[str, Any]], day_iso: str,
                                   cutoff_iso: str) -> dict[str, dict[str, Any]]:
        """Read trusted suspension evidence for instruments missing a bar (or showing zero volume) on the session."""
        suspect: list[str] = []
        for iid in mapped_ids:
            if iid not in instruments:
                continue
            bars = bars_map.get(iid) or {}
            dates = bars.get("dates") or []
            if day_iso not in dates:
                suspect.append(iid)
                continue
            try:
                index = dates.index(day_iso)
                volume = (bars.get("volume") or [])[index]
            except (ValueError, IndexError):
                suspect.append(iid)
                continue
            if not isinstance(volume, (int, float)) or isinstance(volume, bool) or volume != volume or volume <= 0:
                suspect.append(iid)
        if not suspect:
            return {}
        return await self.collect_suspensions(suspect, day_iso, cutoff_iso)

    async def _read_downloads(self, *, complete: bool = False) -> tuple[dict[str, Any], ...]:
        jobs: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(100 if complete else 5):
            op: dict[str, Any] = {"op": "list", "limit": 200 if complete else 24}
            if cursor is not None:
                op["cursor"] = cursor
            page = await self.client.downloads({"operation": op}, workspace=self.workspace)
            jobs.extend(page.get("jobs") or [])
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if not cursor or cursor in seen:
                raise DomainError(code="market_incomplete", message="incomplete downloads pagination")
            seen.add(cursor)
        if complete and cursor is not None:
            raise DomainError(code="market_incomplete", message="downloads pagination limit reached")
        return tuple(jobs)

    async def _read_raw_bars(self, instrument: dict[str, Any], *, start_ns: int, end_ns: int,
                             timezone: str) -> dict[str, Any]:
        key = ("bars", instrument["instrumentId"], start_ns, end_ns, timezone)
        return await self._cached(key, lambda: self._read_raw_bars_uncached(
            instrument, start_ns=start_ns, end_ns=end_ns, timezone=timezone))

    async def _read_raw_bars_uncached(self, instrument: dict[str, Any], *, start_ns: int, end_ns: int,
                                      timezone: str) -> dict[str, Any]:
        series = ohlcv_series(MarketInstrument.from_wire(instrument), "1d", adjustment="raw").to_dict()
        times: list[str] = []
        closes: list[Any] = []
        volumes: list[Any] = []
        gaps: list[dict[str, Any]] = []
        revision = 0
        source = None
        before = str(end_ns + 1)
        while True:
            page = await self.client.read_series({
                "instrumentId": instrument["instrumentId"],
                "series": series,
                "start": str(start_ns),
                "before": before,
                "limit": 10000,
                "fill": "none",
            }, workspace=self.workspace)
            revision = int(page.get("revision") or 0)
            source = page.get("source")
            for gap in (page.get("gaps") or []):
                if gap not in gaps:
                    gaps.append(gap)
            cols = page.get("columns") or {}
            page_times = cols.get("time") or []
            page_closes = cols.get("close") or []
            page_vols = cols.get("volume") or []
            if not page_times:
                break
            times = list(page_times) + times
            closes = list(page_closes) + closes
            volumes = list(page_vols) + volumes
            if not page.get("hasMoreBefore") or int(page_times[0]) <= start_ns:
                break
            before = str(page["nextBefore"])
        # Filter strictly to <= end_ns BEFORE converting values, preserving invalid values for readiness gating.
        out_dates: list[str] = []
        out_closes: list[Any] = []
        out_volumes: list[Any] = []
        for t, c, v in zip(times, closes, volumes, strict=True):
            if int(t) <= end_ns:
                out_dates.append(_ns_to_local_date(str(t), timezone))
                out_closes.append(float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) else c)
                out_volumes.append(float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
        return {
            "dates": out_dates,
            "close": out_closes,
            "volume": out_volumes,
            "gaps": gaps,
            "revision": revision,
            "source": source,
            "lastBarDate": out_dates[-1] if out_dates else None,
        }

    async def collect(self, recipe: DailyWatchRecipe, session_date: date, *, progress=None,
                      should_cancel=None) -> WatchInputBundle:
        """Collect all read-only Market inputs up to ``session_date``'s close (``fill="none"`` everywhere)."""
        async def emit(done: int, total: int | None, message: str) -> None:
            if progress is None:
                return
            try:
                outcome = progress({"phase": "reading", "done": done, "total": total, "message": message})
                if asyncio.iscoroutine(outcome):
                    await outcome
            except Exception:  # noqa: BLE001
                pass

        async def check_cancel() -> None:
            if should_cancel is None:
                return
            try:
                outcome = should_cancel()
                cancelled = bool(await outcome) if asyncio.iscoroutine(outcome) else bool(outcome)
            except Exception:  # noqa: BLE001
                cancelled = False
            if cancelled:
                raise DomainError(code="attempt_cancelled", message="the job was cancelled by the user")

        day_iso = session_date.isoformat()
        await check_cancel()
        cal_start = session_date - timedelta(days=_CALENDAR_LOOKBACK_DAYS)
        cal = await self._calendar_sessions(recipe.calendar_id, cal_start, session_date)
        sessions = sorted(cal["sessions"], key=lambda s: str(s["date"]))
        target_session = next((s for s in sessions if str(s["date"]) == day_iso), None)
        if target_session is not None and target_session.get("close"):
            cutoff_iso = _format_local_iso(str(target_session["close"]), recipe.timezone)
        else:
            # Non-trading day or unknown calendar: default to 15:00 local so readiness reports calendar_unknown cleanly.
            cutoff_iso = datetime(session_date.year, session_date.month, session_date.day, 15, 0, 0,
                                  tzinfo=ZoneInfo(recipe.timezone)).isoformat()
        cutoff_ns = _iso_to_ns(cutoff_iso)

        # Keep enough trading days for lookback, warmup, new-listing filter (60d), and buffer.
        min_required = max(
            recipe.lookback_window + 1,
            recipe.warmup_bars + 1,
            recipe.new_listing_days if recipe.leave_out_new_listings else 0,
        )
        needed_sessions = min_required + _WINDOW_BUFFER_TRADING_DAYS
        window_sessions = sessions[-needed_sessions:] if len(sessions) > needed_sessions else sessions
        window_start_day = date.fromisoformat(str(window_sessions[0]["date"])) if window_sessions else cal_start
        window_start_iso = window_start_day.isoformat()
        window_start_ns = _local_midnight_ns(window_start_day, recipe.timezone)
        factors_start_iso = (
            min(window_start_iso, (session_date - timedelta(days=365)).isoformat())
            if recipe.split_adjust_shares else window_start_iso
        )
        needs_shares = (
            recipe.neutralize == "industry+size"
            or recipe.factor_kind in {"mean_turnover", "lowvol_lowturn_composite"}
        )

        if not recipe.index_symbol:
            raise DomainError(code="invalid_recipe", message="index universe recipe requires indexSymbol")

        # Pre-read members snapshot & revision. Composite pools (e.g. CSI 800 = CSI 300 ∪ CSI 500) read each
        # component member document point-in-time and merge rows by instrumentId; any missing/truncated/
        # pagination-abnormal component keeps the G08 completeness gate blocked.
        index_symbols = pool_index_symbols(recipe.index_symbol)
        member_requests = [
            (
                symbol,
                {"data": "members", "index": {"symbol": symbol, "at": day_iso}, "asOf": cutoff_iso},
            )
            for symbol in index_symbols
        ]
        member_responses: list[tuple[str, dict[str, Any]]] = []
        for symbol, member_req in member_requests:
            member_responses.append((symbol, await self._read_research_all(member_req)))
        if len(member_responses) == 1:
            members_res = member_responses[0][1]
            members_meta = dict(members_res["meta"][0]) if members_res["meta"] else {}
            members_meta["total"] = members_res["total"]
            members_meta["received"] = members_res["received"]
            members_meta["pages"] = members_res["pages"]
            members_meta["truncated"] = members_res["truncated"]
            members_meta["paginationError"] = members_res["paginationError"]
            members_meta["metaPresent"] = members_res["metaPresent"]
            members_meta["unmapped"] = members_res["unmapped"]
            members_meta["note"] = members_res["note"]
            member_rows = list(members_res["rows"])
            pre_members_rev = members_meta.get("revision")
        else:
            member_rows, members_meta, component_revisions = _merge_composite_members(
                member_responses, day_iso=day_iso,
            )
            pre_members_rev = members_meta.get("revision")
        members_res = {"rows": member_rows}

        mapped_ids = sorted({str(r["instrumentId"]) for r in members_res["rows"] if r.get("instrumentId")})
        instruments = await self._instruments_get_all(mapped_ids, at=day_iso) if mapped_ids else {}
        downloads = await self._read_downloads()

        cls_start_iso = (session_date - timedelta(days=_CLS_LOOKBACK_DAYS)).isoformat()
        bars_map: dict[str, dict[str, Any]] = {}
        factors_map: dict[str, dict[str, Any]] = {}
        cls_map: dict[str, dict[str, Any]] = {}
        shares_map: dict[str, dict[str, Any]] = {}

        gate = asyncio.Semaphore(self._concurrency)
        self.last_errors = {}
        progress_lock = asyncio.Lock()
        completed = 0
        total = len(mapped_ids)
        await emit(0, total, f"读取行情 0/{total}")

        async def bump() -> None:
            nonlocal completed
            async with progress_lock:
                completed += 1
                await emit(completed, total, f"读取行情 {completed}/{total}")

        async def load_one(iid: str) -> None:
            nonlocal completed
            await check_cancel()
            inst = instruments.get(iid)
            if inst is None:
                return
            try:
                await _load_one_inner(iid, inst)
            except DomainError as exc:
                if exc.code == "attempt_cancelled":
                    raise
                self.last_errors[iid] = exc.code
                bars_map[iid] = {"dates": [], "close": [], "volume": [],
                                 "gaps": [{"reason": "unavailable"}], "revision": 0, "timeout": True}
            except TimeoutError:
                self.last_errors[iid] = "timeout"
                bars_map[iid] = {"dates": [], "close": [], "volume": [],
                                 "gaps": [{"reason": "timeout"}], "revision": 0, "timeout": True}
            finally:
                await bump()

        async def _load_one_inner(iid: str, inst: dict[str, Any]) -> None:
            async with gate:
                await check_cancel()
                bars_map[iid] = await asyncio.wait_for(self._read_raw_bars(
                    inst, start_ns=window_start_ns, end_ns=cutoff_ns, timezone=recipe.timezone,
                ), timeout=self._instrument_timeout)
                if (recipe.adjustment != "raw" or recipe.split_adjust_shares) and inst.get("adjustmentEligible", True):
                    fac = await asyncio.wait_for(self._read_research_all({
                        "data": "factors", "symbols": [iid],
                        "start": factors_start_iso, "end": day_iso, "asOf": cutoff_iso, "limit": 500,
                    }), timeout=self._instrument_timeout)
                    fmeta = fac["meta"][0] if fac["meta"] else {}
                    factors_map[iid] = {
                        "rows": fac["rows"],
                        "revision": int(fmeta.get("revision") or 0),
                        "source": fmeta.get("source"),
                        "problem": fmeta.get("problem"),
                        "start": fmeta.get("start"),
                        "end": fmeta.get("end"),
                        "total": fac["total"],
                        "truncated": fac["truncated"],
                        "paginationError": fac["paginationError"],
                        "note": fac["note"],
                        "metaPresent": fac["metaPresent"],
                    }
                else:
                    factors_map[iid] = {
                        "rows": [], "revision": 0, "source": None, "problem": None,
                        "start": None, "end": None, "notRequired": True,
                    }

                if recipe.neutralize in {"industry", "industry+size"}:
                    cls = await asyncio.wait_for(self._read_research_all({
                        "data": "classification", "symbols": [iid],
                        "start": cls_start_iso, "end": day_iso, "asOf": cutoff_iso, "limit": 100,
                    }), timeout=self._instrument_timeout)
                    cmeta = cls["meta"][0] if cls["meta"] else {}
                    cls_map[iid] = {
                        "rows": cls["rows"],
                        "revision": int(cmeta.get("revision") or 0),
                        "source": cmeta.get("source"),
                        "problem": cmeta.get("problem"),
                        "start": cmeta.get("start"),
                        "end": cmeta.get("end"),
                        "total": cls["total"],
                        "truncated": cls["truncated"],
                        "paginationError": cls["paginationError"],
                        "metaPresent": cls["metaPresent"],
                    }
                if needs_shares:
                    sh = await asyncio.wait_for(self._read_research_all({
                        "data": "shares", "symbols": [iid],
                        "end": day_iso, "asOf": cutoff_iso, "limit": 500,
                    }), timeout=self._instrument_timeout)
                    smeta = sh["meta"][0] if sh["meta"] else {}
                    shares_map[iid] = {
                        "rows": sh["rows"],
                        "revision": int(smeta.get("revision") or 0),
                        "source": smeta.get("source"),
                        "problem": smeta.get("problem"),
                        "start": smeta.get("start"),
                        "end": smeta.get("end"),
                        "total": sh["total"],
                        "truncated": sh["truncated"],
                        "paginationError": sh["paginationError"],
                        "metaPresent": sh["metaPresent"],
                    }

        tasks = [asyncio.create_task(load_one(iid)) for iid in mapped_ids]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        await check_cancel()

        # Concurrency guard (v1 §5.2-6): verify members revision did not move mid-collection (every component).
        post_revisions: dict[str, Any] = {}
        for symbol, member_req in member_requests:
            post_members = await self.client.read_research(
                {**member_req, "fill": "none", "limit": 1}, workspace=self.workspace)
            post_meta = (post_members.get("meta") or [{}])[0] if post_members.get("meta") else {}
            post_revisions[symbol] = post_meta.get("revision")
        if len(member_requests) == 1:
            symbol = member_requests[0][0]
            post_rev = post_revisions.get(symbol)
            if pre_members_rev is not None and post_rev != pre_members_rev:
                raise DomainError(
                    code=ReasonCode.INPUT_REVISION_CHANGED.value,
                    message="index members revision changed while collecting daily watch inputs",
                    details={"before": pre_members_rev, "after": post_rev},
                )
        else:
            changed = {
                symbol: {"before": (component_revisions or {}).get(symbol), "after": post_rev}
                for symbol, post_rev in post_revisions.items()
                if (component_revisions or {}).get(symbol) is not None
                and post_rev != (component_revisions or {}).get(symbol)
            }
            if changed:
                raise DomainError(
                    code=ReasonCode.INPUT_REVISION_CHANGED.value,
                    message="index members revision changed while collecting daily watch inputs",
                    details={"components": changed},
                )

        suspension_evidence: dict[str, dict[str, Any]] = {}
        try:
            suspension_evidence = await self._collect_suspensions(
                mapped_ids, instruments, bars_map, day_iso, cutoff_iso,
            )
        except DomainError as exc:
            if exc.code == "attempt_cancelled":
                raise
            self.last_errors["suspensions"] = exc.code
        except Exception:  # noqa: BLE001 - absence of evidence must block as unknown_missing, never guess
            self.last_errors["suspensions"] = "unavailable"
        if self._suspension_evidence:
            suspension_evidence = {**suspension_evidence, **self._suspension_evidence}

        st_map: dict[str, dict[str, Any]] = {}
        if recipe.factor_kind == "min_variance_weights":
            st_map = await self._read_st_session_docs(mapped_ids, day_iso=day_iso, cutoff_iso=cutoff_iso)

        last_dates = [b["lastBarDate"] for b in bars_map.values() if b.get("lastBarDate")]
        data_through = max(last_dates) if last_dates else None
        return WatchInputBundle(
            session_date=session_date,
            data_cutoff_at=cutoff_iso,
            calendar_id=recipe.calendar_id,
            calendar_evidence=cal["evidence"],
            calendar_covered_until=cal["coveredUntil"],
            calendar_sessions=tuple(window_sessions),
            members_meta=members_meta,
            members=tuple(member_rows),
            instruments=instruments,
            bars=bars_map,
            factors=factors_map,
            classifications=cls_map,
            shares=shares_map,
            market_downloads=downloads,
            suspension_evidence=dict(suspension_evidence),
            st=st_map,
            data_through=data_through,
            input_revisions={
                "members": pre_members_rev,
                "componentMemberRevisions": component_revisions if len(member_requests) > 1 else None,
                "barsCount": len(bars_map),
                "factorsCount": len(factors_map),
                "classificationsCount": len(cls_map),
                "sharesCount": len(shares_map),
                "stCount": len(st_map),
            },
        )

    async def _read_st_session_docs(
        self,
        mapped_ids: list[str],
        *,
        day_iso: str,
        cutoff_iso: str,
    ) -> dict[str, dict[str, Any]]:
        """Read point-in-time ST membership for the universe with ``fill="none"`` and keep only session rows.

        ``market.read_research(data="st", ...)`` returns whole stored ST histories; only rows for ``day_iso``
        (with ``knownAt <= cutoff`` enforced again by readiness) matter for the session, so pages are filtered
        while streaming instead of retaining every historical row.
        """
        docs: dict[str, dict[str, Any]] = {}
        batch_size = 40
        for start in range(0, len(mapped_ids), batch_size):
            batch = mapped_ids[start : start + batch_size]
            batch_rows: dict[str, list[dict[str, Any]]] = {iid: [] for iid in batch}
            meta_seen: set[str] = set()
            revisions: dict[str, Any] = {}
            problems: dict[str, Any] = {}
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                req: dict[str, Any] = {
                    "data": "st",
                    "symbols": batch,
                    "start": day_iso,
                    "end": day_iso,
                    "asOf": cutoff_iso,
                    "fill": "none",
                    "limit": 10000,
                }
                if cursor is not None:
                    req["cursor"] = cursor
                page = await self.client.read_research(req, workspace=self.workspace)
                for meta in page.get("meta") or []:
                    if not isinstance(meta, dict):
                        continue
                    iid = str(meta.get("instrumentId") or "")
                    if not iid:
                        continue
                    meta_seen.add(iid)
                    if meta.get("revision") is not None:
                        revisions[iid] = meta.get("revision")
                    if meta.get("problem"):
                        problems[iid] = meta.get("problem")
                names = [col["name"] for col in (page.get("columns") or [])]
                for values in page.get("rows") or []:
                    row = dict(zip(names, values, strict=True))
                    iid = str(row.get("instrumentId") or "")
                    if not iid or str(row.get("date") or "") != day_iso:
                        continue
                    batch_rows.setdefault(iid, []).append({
                        "date": day_iso,
                        "isST": bool(row.get("isST")),
                        "knownAt": row.get("knownAt"),
                    })
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                cursor_text = str(cursor)
                if not cursor_text or cursor_text in seen_cursors:
                    raise DomainError(code="market_incomplete", message="incomplete ST research pagination")
                seen_cursors.add(cursor_text)
                cursor = cursor_text
            for iid in batch:
                if iid in meta_seen or batch_rows.get(iid):
                    docs[iid] = {
                        "rows": batch_rows.get(iid, []),
                        "revision": revisions.get(iid),
                        "metaPresent": iid in meta_seen,
                        "problem": problems.get(iid),
                    }
        return docs
