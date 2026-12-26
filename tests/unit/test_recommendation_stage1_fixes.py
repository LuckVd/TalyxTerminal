"""Stage 1 fixes: async market.fetch polling, post-close fast path, orphan-day recovery, dedupe and script guard."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from modules.recommendation.backend import desk as desk_module
from modules.recommendation.backend import forward as forward_module
from modules.recommendation.backend.backfill import build_fetch_requests, fetch_missing
from modules.recommendation.backend.desk import Desk, ensure_watch_binding
from modules.recommendation.backend.desk_store import DeskStore, watch_config
from modules.recommendation.backend.domain import Activation, content_digest
from modules.recommendation.backend.providers.market_watch import MarketWatchSource
from modules.recommendation.backend.recipes import LOWVOL_DAILY_V1
from tests.unit.recommendation_fakes import WORKSPACE, FakeClock
from tests.unit.test_recommendation_forward import (
    _calendar_sessions_for,
    _make_download_job,
    _sh_dt,
    _sh_ns,
    _trading_days,
)

SH = ZoneInfo("Asia/Shanghai")


def _published(day_iso: str) -> dict:
    return {"status": "published", "published": True, "reused": False, "snapshotId": f"snap-{day_iso}",
            "tentative": False, "payload": {"outcome": "selected", "sessionDate": day_iso},
            "revisionNo": 1, "realtime": True, "missingStocks": [], "missingLimit": 5,
            "completeCount": 500, "nextBackfillAt": None, "revisionKind": None}


def _blocked(day_iso: str, codes: list[str], *, missing: list[dict] | None = None) -> dict:
    return {"status": "blocked", "published": False, "reused": False, "snapshotId": None,
            "blockingCodes": list(codes), "blockingReasons": [{"code": codes[0], "message": "blocked"}],
            "missingStocks": missing or [], "missingSymbols": [m.get("symbol") for m in (missing or [])],
            "sessionDate": day_iso, "payload": None, "realtime": True}


def _ms(moment: datetime) -> int:
    return int(moment.astimezone(UTC).timestamp() * 1000)


def _enabled_store(path, clock: FakeClock) -> tuple[DeskStore, str]:
    store = DeskStore(path, now=clock)
    store.open_desk()
    ensure_watch_binding(store, WORKSPACE, LOWVOL_DAILY_V1)
    binding = watch_config(WORKSPACE, LOWVOL_DAILY_V1).binding_id
    store.record_revision_validation(WORKSPACE, binding, 1, {"parity": "passed"})
    store.activate_revision(WORKSPACE, binding, 1, expected_active_revision=None)
    store.set_activation(WORKSPACE, binding, 1, Activation.ENABLED)
    return store, binding


def _pin_clock(monkeypatch, clock: FakeClock) -> None:
    def now():
        return datetime.fromtimestamp(clock.now_ms / 1000, tz=UTC)
    monkeypatch.setattr(desk_module, "_now_utc", now)
    monkeypatch.setattr(forward_module, "_now_utc", now)


class _TaskCtx:
    """Fake module ctx serving ``market.fetch`` task ids and scripted ``platform.tasks.get`` answers."""

    def __init__(self, responses: list[dict], *, fetch_result: dict | None = None):
        self.responses = list(responses)
        self.fetch_result = fetch_result or {"taskId": "t_async"}
        self.calls: list[tuple[str, dict, str | None]] = []
        self.cancelled: list[tuple[str, str | None]] = []
        self.first_poll = asyncio.Event()

    async def call(self, action: str, payload: dict, workspace: str | None = None):
        self.calls.append((action, payload, workspace))
        if action == "market.fetch":
            return dict(self.fetch_result)
        if action == "platform.tasks.get":
            self.first_poll.set()
            if self.responses:
                item = self.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
            return {"taskId": payload["taskId"], "state": "running"}
        if action == "platform.tasks.cancel":
            self.cancelled.append((payload["taskId"], workspace))
            return {"taskId": payload["taskId"], "state": "cancelled"}
        raise AssertionError(action)


class _ResultSource:
    workspace = WORKSPACE

    def __init__(self, result, *, fetch_gap=None):
        self.result = result
        self.fetch_gap_fn = fetch_gap
        self.requests: list[dict] = []

    async def fetch_gap(self, request):
        self.requests.append(request)
        if self.fetch_gap_fn is not None:
            return await self.fetch_gap_fn(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_market_watch_fetch_gap_polls_async_task_until_completed_and_unwraps_result():
    async def scenario():
        ctx = _TaskCtx([
            {"taskId": "t_async", "state": "running"},
            {"taskId": "t_async", "state": "running"},
            {"taskId": "t_async", "state": "completed",
             "result": {"jobId": "job-42", "state": "completed", "instruments": 1, "completed": 1,
                        "rows": 5, "failureCount": 0, "failures": []}},
        ])
        source = MarketWatchSource(ctx, workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=1.0)
        source._cache[("cached",)] = (float("inf"), "stale")
        result = await source.fetch_gap({"symbols": ["600000.SH"], "data": [{"kind": "bars", "timeframe": "1d"}],
                                         "start": "2026-12-15"})
        assert result["state"] == "completed" and result["taskId"] == "t_async"
        assert result["jobId"] == "job-42" and result["rows"] == 5
        polls = [call for call in ctx.calls if call[0] == "platform.tasks.get"]
        assert len(polls) == 3
        assert all(call[2] == WORKSPACE for call in ctx.calls)
        assert source._cache == {}

    asyncio.run(scenario())


def test_market_watch_fetch_gap_failed_cancelled_timeout_and_task_cancel():
    async def scenario_failed():
        failed_task = {"taskId": "t_async", "state": "failed",
                       "error": {"code": "forbidden", "message": "denied"}}
        ctx = _TaskCtx([failed_task])
        source = MarketWatchSource(ctx, workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=1.0)
        result = await source.fetch_gap({"symbols": ["600000.SH"]})
        assert result["state"] == "failed" and result["taskId"] == "t_async"
        assert result["error"]["code"] == "forbidden"
        check_source = MarketWatchSource(_TaskCtx([failed_task]), workspace=WORKSPACE,
                                         task_poll_interval=0.001, task_timeout=1.0)
        missing = await fetch_missing(_ResultSource(None, fetch_gap=check_source.fetch_gap), LOWVOL_DAILY_V1,
                                      date(2026, 12, 15), [{"symbol": "600000.SH", "fields": ["bars"]}])
        assert missing["ok"] is False and missing["code"] == "fetch_failed"
        assert missing["errorCode"] == "forbidden"

    async def scenario_cancelled():
        cancelled_task = {"taskId": "t_cancel", "state": "cancelled"}
        ctx = _TaskCtx([cancelled_task], fetch_result={"taskId": "t_cancel"})
        source = MarketWatchSource(ctx, workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=1.0)
        result = await source.fetch_gap({"symbols": ["600000.SH"]})
        assert result == {"state": "cancelled", "taskId": "t_cancel"}
        check_source = MarketWatchSource(_TaskCtx([cancelled_task], fetch_result={"taskId": "t_cancel"}),
                                         workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=1.0)
        missing = await fetch_missing(_ResultSource(None, fetch_gap=check_source.fetch_gap), LOWVOL_DAILY_V1,
                                      date(2026, 12, 15), [{"symbol": "600000.SH", "fields": ["bars"]}])
        assert missing["ok"] is False and missing["code"] == "fetch_cancelled"

    async def scenario_timeout():
        ctx = _TaskCtx([])
        source = MarketWatchSource(ctx, workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=0.01)
        with pytest.raises(TimeoutError):
            await source.fetch_gap({"symbols": ["600000.SH"]})
        assert ctx.cancelled == [("t_async", WORKSPACE)]
        check_source = MarketWatchSource(_TaskCtx([]), workspace=WORKSPACE,
                                         task_poll_interval=0.001, task_timeout=0.01)
        missing = await fetch_missing(_ResultSource(None, fetch_gap=check_source.fetch_gap), LOWVOL_DAILY_V1,
                                      date(2026, 12, 15), [{"symbol": "600000.SH", "fields": ["bars"]}])
        assert missing["ok"] is False and missing["code"] == "fetch_timeout"

    async def scenario_interrupted():
        interrupted_task = {"taskId": "t_int", "state": "completed",
                            "result": {"jobId": "job-int", "state": "interrupted",
                                       "failureCount": 0, "failures": []}}
        ctx = _TaskCtx([interrupted_task], fetch_result={"taskId": "t_int"})
        source = MarketWatchSource(ctx, workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=1.0)
        result = await source.fetch_gap({"symbols": ["600000.SH"]})
        assert result["state"] == "interrupted" and result["taskId"] == "t_int"
        assert result["jobId"] == "job-int"
        check_source = MarketWatchSource(_TaskCtx([interrupted_task], fetch_result={"taskId": "t_int"}),
                                         workspace=WORKSPACE, task_poll_interval=0.001, task_timeout=1.0)
        missing = await fetch_missing(_ResultSource(None, fetch_gap=check_source.fetch_gap), LOWVOL_DAILY_V1,
                                      date(2026, 12, 15), [{"symbol": "600000.SH", "fields": ["bars"]}])
        assert missing["ok"] is False and missing["code"] == "fetch_interrupted"

    async def scenario_outer_cancel():
        ctx = _TaskCtx([], fetch_result={"taskId": "t_outer"})
        source = MarketWatchSource(ctx, workspace=WORKSPACE, task_poll_interval=0.02, task_timeout=5.0)
        task = asyncio.create_task(source.fetch_gap({"symbols": ["600000.SH"]}))
        await asyncio.wait_for(ctx.first_poll.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ctx.cancelled == [("t_outer", WORKSPACE)]

    asyncio.run(scenario_failed())
    asyncio.run(scenario_cancelled())
    asyncio.run(scenario_timeout())
    asyncio.run(scenario_interrupted())
    asyncio.run(scenario_outer_cancel())


def test_fetch_missing_rejects_bare_task_id_unknown_state_and_failures():
    day = date(2026, 12, 15)
    missing = [{"symbol": "600000.SH", "fields": ["bars"]}]
    raw = asyncio.run(fetch_missing(_ResultSource({"taskId": "t_raw"}), LOWVOL_DAILY_V1, day, missing))
    assert raw["ok"] is False and raw["code"] == "fetch_not_completed"
    running = asyncio.run(fetch_missing(_ResultSource({"state": "running", "jobId": "j-1"}), LOWVOL_DAILY_V1,
                                        day, missing))
    assert running["ok"] is False and running["code"] == "fetch_not_completed"
    no_state = asyncio.run(fetch_missing(_ResultSource({"state": None, "jobId": "j-1"}), LOWVOL_DAILY_V1,
                                         day, missing))
    assert no_state["ok"] is False and no_state["code"] == "fetch_not_completed"
    legacy_completed = asyncio.run(fetch_missing(_ResultSource({"jobId": "j-1", "completed": True,
                                                                "failureCount": 0, "failures": []}),
                                                 LOWVOL_DAILY_V1, day, missing))
    assert legacy_completed["ok"] is True
    partial = asyncio.run(fetch_missing(_ResultSource({"jobId": "j-1", "state": "completed",
                                                       "completed": 1, "failureCount": 2,
                                                       "failures": [{"kind": "bars"}]}), LOWVOL_DAILY_V1,
                                        day, missing))
    assert partial["ok"] is False and partial["code"] == "fetch_partial_failure"
    complete = asyncio.run(fetch_missing(_ResultSource({"jobId": "j-1", "state": "completed", "completed": 1,
                                                        "failureCount": 0, "failures": [], "rows": 1}),
                                         LOWVOL_DAILY_V1, day, missing))
    assert complete["ok"] is True and complete["jobId"] == "j-1"


class _PostCloseSource:
    """Fake Market source with mutable download receipts and fetch results for schedule/backfill scenarios."""

    workspace = WORKSPACE

    def __init__(self, sessions: list[dict]):
        self._sessions = sessions
        self.downloads: tuple[dict, ...] = ()
        self.fetch_calls: list[dict] = []
        self.fetch_result: dict | Exception = {
            "jobId": "fetch-0200", "state": "completed", "failures": [], "failureCount": 0,
            "completed": 1, "rows": 1,
        }

    async def _calendar_sessions(self, calendar_id, start_date, end_date):
        return {"calendarId": calendar_id, "timezone": "Asia/Shanghai", "evidence": "verified",
                "coveredFrom": "2020-01-01", "coveredUntil": "2027-12-31",
                "sessions": [s for s in self._sessions
                             if start_date.isoformat() <= s["date"] <= end_date.isoformat()]}

    async def trading_days_between(self, calendar_id, after_date, before_date):
        return sorted(str(s["date"]) for s in self._sessions
                      if after_date.isoformat() < s["date"] < before_date.isoformat())

    async def _read_downloads(self, *, complete=False):
        return self.downloads

    async def fetch_gap(self, request):
        self.fetch_calls.append(request)
        if isinstance(self.fetch_result, Exception):
            raise self.fetch_result
        return self.fetch_result


def test_post_close_waits_normally_then_evening_receipt_publishes_next_tick(tmp_path, monkeypatch):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 15, 15, 5)))
    _pin_clock(monkeypatch, clock)
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    source = _PostCloseSource(sessions)
    source.downloads = (_make_download_job(
        job_id="job-active", state="running", created_at_ns=_sh_ns(2026, 12, 15, 18, 30),
        start=day_iso, end=day_iso, done=0, total=1000),)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]
    calls: list[tuple[date, str]] = []

    async def fake_forward(*_args, **kwargs):
        calls.append((kwargs["session_date"], kwargs["recipe_id"]))
        return _published(day_iso)

    monkeypatch.setattr(forward_module, "run_forward_watch", fake_forward)

    async def scenario():
        await desk.schedule()
        assert store.claim() is None
        state = desk.states[f"{WORKSPACE}:{binding}"]
        assert state["session"] == "waiting_market"
        assert state["forwardReady"] == "waiting_market" and state["forwardReadyCode"] == "download_in_progress"
        target = store.get_backfill(WORKSPACE, binding, 1, day_iso)
        assert target is not None and target["state"] == "pending"
        assert target["nextAtMs"] == _ms(_sh_dt(2026, 12, 16, 2, 0))

        clock.now_ms = _ms(_sh_dt(2026, 12, 15, 18, 40))
        source.downloads = (_make_download_job(
            job_id="job-evening", created_at_ns=_sh_ns(2026, 12, 15, 18, 35),
            start=day_iso, end=day_iso),)
        await desk.schedule()
        claimed = store.claim()
        assert claimed is not None and claimed[1]["sessionDate"] == day_iso
        await desk.execute(*claimed)
        assert store.job(WORKSPACE, claimed[1]["id"])["state"] == "succeeded"
        assert calls == [(day, "lowvol-daily-v1")]
        assert store.consumed_receipt(WORKSPACE, binding, 1, day_iso) == "job-evening"

        await desk.schedule()
        assert store.claim() is None and len(calls) == 1

    asyncio.run(scenario())
    store.close()


def test_evening_receipt_bypasses_pending_backfill_once_and_dedupes_same_job(tmp_path, monkeypatch):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 15, 15, 5)))
    _pin_clock(monkeypatch, clock)
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    store.upsert_backfill(WORKSPACE, binding, 1, "lowvol-daily-v1", day_iso,
                          missing_stocks=[{"symbol": "600000.SH", "fields": ["bars"]}],
                          fields={"bars": ["600000.SH"]},
                          next_at_ms=_ms(_sh_dt(2026, 12, 16, 2, 0)))
    source = _PostCloseSource(sessions)
    source.downloads = (_make_download_job(
        job_id="job-evening", created_at_ns=_sh_ns(2026, 12, 15, 18, 35),
        start=day_iso, end=day_iso),)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]
    calls: list[str] = []

    async def fake_forward(*_args, **kwargs):
        calls.append(str(kwargs["session_date"]))
        if len(calls) == 1:
            return _blocked(day_iso, ["market_incomplete"],
                            missing=[{"symbol": "600000.SH", "fields": ["bars"]}])
        return _published(day_iso)

    monkeypatch.setattr(forward_module, "run_forward_watch", fake_forward)

    async def scenario():
        clock.now_ms = _ms(_sh_dt(2026, 12, 15, 18, 40))
        await desk.schedule()
        first = store.claim()
        assert first is not None and first[1]["sessionDate"] == day_iso
        await desk.execute(*first)
        assert store.job(WORKSPACE, first[1]["id"])["state"] == "blocked"

        # The same receipt must not spin another forward run while the backfill target owns the gap.
        await desk.schedule()
        assert store.claim() is None
        assert len(calls) == 1

        # A newer covering receipt wakes one fresh verification attempt.
        source.downloads = (_make_download_job(
            job_id="job-evening-2", created_at_ns=_sh_ns(2026, 12, 15, 19, 5),
            start=day_iso, end=day_iso),)
        await desk.schedule()
        second = store.claim()
        assert second is not None and second[1]["sessionDate"] == day_iso
        await desk.execute(*second)
        assert store.job(WORKSPACE, second[1]["id"])["state"] == "succeeded"
        assert len(calls) == 2
        assert store.get_backfill(WORKSPACE, binding, 1, day_iso)["state"] == "done"

    asyncio.run(scenario())
    store.close()


def test_no_download_all_night_runs_fallback_backfill_at_0200(tmp_path, monkeypatch):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 15, 15, 5)))
    _pin_clock(monkeypatch, clock)
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    store.preferences(WORKSPACE, True)
    source = _PostCloseSource(sessions)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]
    calls: list[str] = []

    async def fake_forward(*_args, **kwargs):
        calls.append(str(kwargs["session_date"]))
        if len(calls) == 1:
            return _blocked(day_iso, ["market_incomplete"],
                            missing=[{"symbol": "301611.SZ", "fields": ["bars"]}])
        return _published(day_iso)

    monkeypatch.setattr(forward_module, "run_forward_watch", fake_forward)

    async def scenario():
        await desk.schedule()
        probe = store.claim()
        assert probe is not None and probe[1]["sessionDate"] == day_iso
        await desk.execute(*probe)
        assert store.job(WORKSPACE, probe[1]["id"])["state"] == "blocked"
        dashboard = store.dashboard(WORKSPACE)
        assert dashboard["notices"] == []
        assert dashboard["unresolvedCount"] == 0 and dashboard["unresolvedIssues"] == []
        target = store.get_backfill(WORKSPACE, binding, 1, day_iso)
        assert target is not None and target["state"] == "pending"
        assert target["nextAtMs"] == _ms(_sh_dt(2026, 12, 16, 2, 0))

        clock.now_ms = _ms(_sh_dt(2026, 12, 16, 2, 0, 5))
        await desk.schedule()
        await desk._process_backfills()
        assert source.fetch_calls, "fallback backfill did not fetch at 02:00"
        assert source.fetch_calls[0]["start"] == day_iso and source.fetch_calls[0]["end"] == day_iso
        claimed = store.claim()
        assert claimed is not None and claimed[1]["sessionDate"] == day_iso
        assert claimed[1]["mode"] == "forward" and claimed[2].get("backfill") is True

    asyncio.run(scenario())
    store.close()


def test_post_close_verify_without_receipt_still_publishes_when_data_complete(tmp_path, monkeypatch):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 15, 15, 5)))
    _pin_clock(monkeypatch, clock)
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    source = _PostCloseSource(sessions)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]

    async def fake_forward(*_args, **_kwargs):
        return _published(day_iso)

    monkeypatch.setattr(forward_module, "run_forward_watch", fake_forward)

    async def scenario():
        await desk.schedule()
        claimed = store.claim()
        assert claimed is not None and claimed[1]["sessionDate"] == day_iso
        assert claimed[2].get("postClose") is True
        await desk.execute(*claimed)
        assert store.job(WORKSPACE, claimed[1]["id"])["state"] == "succeeded"

    asyncio.run(scenario())
    store.close()


def test_orphan_blocked_forward_day_recovers_backfill_and_reruns_forward(tmp_path, monkeypatch):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 16)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 15, 15, 0)))
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)

    # Previous afternoon succeeded so discovery focuses on the orphaned 2026-12-16 blocked job.
    clock.now_ms = _ms(_sh_dt(2026, 12, 15, 16, 0))
    store.enqueue(WORKSPACE, "prev-ok", binding, 1, "forward", "2026-12-15",
                  {"recipeId": "lowvol-daily-v1"})
    store.claim()
    store.finish(WORKSPACE, "prev-ok", "succeeded", "published", {"snapshotId": "snap-15"})
    clock.now_ms = _ms(_sh_dt(2026, 12, 16, 21, 35))
    store.enqueue(WORKSPACE, "orphan-blocked", binding, 1, "forward", day_iso,
                  {"recipeId": "lowvol-daily-v1"})
    store.claim()
    store.finish(WORKSPACE, "orphan-blocked", "blocked", "readiness",
                 {"blockingCodes": ["market_incomplete"],
                  "missingStocks": [{"symbol": "301611.SZ", "fields": ["bars"]}],
                  "missingSymbols": ["301611.SZ"]})
    assert store.get_backfill(WORKSPACE, binding, 1, day_iso) is None

    clock.now_ms = _ms(_sh_dt(2026, 12, 17, 10, 0))
    _pin_clock(monkeypatch, clock)
    source = _PostCloseSource(sessions)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]

    async def fake_forward(*_args, **kwargs):
        return _published(day_iso)

    monkeypatch.setattr(forward_module, "run_forward_watch", fake_forward)

    async def scenario():
        await desk.schedule()
        await desk._process_backfills()
        target = store.get_backfill(WORKSPACE, binding, 1, day_iso)
        assert target is not None and target["state"] in {"pending", "done"}
        assert source.fetch_calls, "orphan day did not trigger a backfill fetch"
        claimed = store.claim()
        assert claimed is not None and claimed[1]["sessionDate"] == day_iso
        await desk.execute(*claimed)
        assert store.job(WORKSPACE, claimed[1]["id"])["state"] == "succeeded"
        assert store.get_backfill(WORKSPACE, binding, 1, day_iso)["state"] == "done"

        fetch_count = len(source.fetch_calls)
        await desk.schedule()
        await desk._process_backfills()
        assert len(source.fetch_calls) == fetch_count
        assert store.claim() is None

    asyncio.run(scenario())
    store.close()


def test_active_single_instrument_download_blocks_duplicate_backfill_fetch(tmp_path):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 16, 2, 0)))
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    store.upsert_backfill(WORKSPACE, binding, 1, "lowvol-daily-v1", day_iso,
                          missing_stocks=[{"symbol": "600000.SH", "fields": ["bars"]}],
                          fields={"bars": ["600000.SH"]}, next_at_ms=clock.now_ms - 1)
    source = _PostCloseSource(sessions)
    source.downloads = ({"jobId": "active-stock", "state": "running", "done": 0, "total": 1, "failed": 0,
                         "request": {"targets": [{"instrument": {"instrumentId": "vi2_x", "symbol": "600000.SH",
                                                                 "venueId": "CN"}}],
                                     "targetCount": 1,
                                     "kinds": [{"kind": "bars", "timeframe": "1d"}]}},)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]

    async def scenario():
        recipe = desk.recipe(WORKSPACE, "lowvol-daily-v1")
        assert await desk._has_related_active_download(
            source, recipe, day, missing_stocks=[{"symbol": "600000.SH", "fields": ["bars"]}]) is True
        await desk._process_backfills()
        assert source.fetch_calls == []
        target = store.get_backfill(WORKSPACE, binding, 1, day_iso)
        assert target["lastErrorCode"] == "download_in_progress"
        assert target["nextAtMs"] > clock.now_ms

    asyncio.run(scenario())
    store.close()


def test_backfill_reuses_recorded_download_key_when_forward_was_never_enqueued(tmp_path):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    day_iso = day.isoformat()
    clock = FakeClock(_ms(_sh_dt(2026, 12, 16, 2, 0)))
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    missing = [{"symbol": "600000.SH", "fields": ["bars"]}]
    preview = build_fetch_requests(LOWVOL_DAILY_V1, day, missing)
    store.upsert_backfill(WORKSPACE, binding, 1, "lowvol-daily-v1", day_iso,
                          missing_stocks=missing, fields={"bars": ["600000.SH"]},
                          next_at_ms=clock.now_ms - 1, download_key=content_digest(preview))
    source = _PostCloseSource(sessions)
    desk = Desk(None, store)
    desk.source = lambda _ws: source  # type: ignore[assignment]

    async def scenario():
        await desk._process_backfills()
        assert source.fetch_calls == [], "recorded successful download key must be reused instead of fetched again"
        claimed = store.claim()
        assert claimed is not None and claimed[1]["sessionDate"] == day_iso
        assert claimed[2].get("backfill") is True

    asyncio.run(scenario())
    store.close()


def test_dashboard_keeps_real_blocked_job_unresolved_but_hides_waiting_market(tmp_path):
    clock = FakeClock(_ms(_sh_dt(2026, 12, 15, 18, 0)))
    store, binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    store.enqueue(WORKSPACE, "real-blocked", binding, 1, "forward", "2026-12-15",
                  {"recipeId": "lowvol-daily-v1", "manual": True})
    store.claim()
    store.finish(WORKSPACE, "real-blocked", "blocked", "readiness",
                 {"blockingCodes": ["coverage_unexplained"]})
    dashboard = store.dashboard(WORKSPACE)
    assert dashboard["unresolvedCount"] == 1 and len(dashboard["unresolvedIssues"]) == 1
    store.enqueue(WORKSPACE, "waiting-blocked", binding, 1, "forward", "2026-12-16",
                  {"recipeId": "lowvol-daily-v1", "postClose": True})
    store.claim()
    store.finish(WORKSPACE, "waiting-blocked", "blocked", "readiness",
                 {"blockingCodes": ["signal_stale"], "waitingMarket": True})
    dashboard = store.dashboard(WORKSPACE)
    assert dashboard["unresolvedCount"] == 1 and len(dashboard["unresolvedIssues"]) == 1
    assert dashboard["unresolvedIssues"][0]["id"] == "real-blocked"
    store.close()


def test_active_other_cn_index_or_market_download_blocks_but_other_market_does_not(tmp_path):
    sessions = _calendar_sessions_for(_trading_days(date(2026, 11, 1), 80))
    day = date(2026, 12, 15)
    clock = FakeClock(_ms(_sh_dt(2026, 12, 16, 2, 0)))
    store, _binding = _enabled_store(tmp_path / "desk.sqlite3", clock)
    desk = Desk(None, store)
    recipe = LOWVOL_DAILY_V1
    source = _PostCloseSource(sessions)

    def active_job(targets):
        return {"jobId": "active-other", "state": "running", "done": 0, "total": 1, "failed": 0,
                "request": {"targets": targets, "targetCount": len(targets),
                            "kinds": [{"kind": "bars", "timeframe": "1d"}]}}

    source.downloads = (active_job([{"index": {"symbol": "000300.SH", "venueId": "CN"}}]),)
    assert asyncio.run(desk._has_related_active_download(source, recipe, day)) is True

    source.downloads = (active_job([{"market": "CN"}]),)
    assert asyncio.run(desk._has_related_active_download(source, recipe, day)) is True

    source.downloads = (active_job([{"index": {"symbol": "^GSPC", "venueId": "US"}}]),)
    assert asyncio.run(desk._has_related_active_download(source, recipe, day)) is False

    source.downloads = (active_job([{"market": "US"}]),)
    assert asyncio.run(desk._has_related_active_download(source, recipe, day)) is False
    store.close()


def test_research_fetch_requests_use_stable_quarter_window_for_adjacent_days():
    d1, d2 = date(2026, 12, 14), date(2026, 12, 15)
    missing = [{"symbol": "600000.SH", "fields": ["shares"]}]
    r1 = build_fetch_requests(LOWVOL_DAILY_V1, d1, missing)
    r2 = build_fetch_requests(LOWVOL_DAILY_V1, d2, missing)
    assert len(r1) == len(r2) == 1
    assert r1[0]["start"] == r2[0]["start"] == "2024-01-01"
    assert r1[0]["end"] == r2[0]["end"] == "2026-12-31"
    bars1 = build_fetch_requests(LOWVOL_DAILY_V1, d1, [{"symbol": "600000.SH", "fields": ["bars"]}])
    bars2 = build_fetch_requests(LOWVOL_DAILY_V1, d2, [{"symbol": "600000.SH", "fields": ["bars"]}])
    assert bars1[0]["start"] == bars1[0]["end"] == d1.isoformat()
    assert bars2[0]["start"] == bars2[0]["end"] == d2.isoformat()


def _load_daily_update_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "market_daily_update.py"
    spec = importlib.util.spec_from_file_location("market_daily_update_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_market_daily_update_timeout_stops_followup_requests_and_supports_shares(monkeypatch):
    script = _load_daily_update_script()
    real_fetch_and_wait = script.fetch_and_wait
    monkeypatch.setattr(script, "log", lambda _message: None)

    calls: list[str] = []

    async def fake_fetch(_session, name, _request, _deadline, state=None):
        calls.append(name)
        if name == "first":
            if state is not None:
                state["timed_out"] = True
            return False
        return True

    monkeypatch.setattr(script, "fetch_and_wait", fake_fetch)
    ok = asyncio.run(script.run_batch(None, [("first", {}), ("second", {})], 10))
    assert ok is False and calls == ["first"]

    class _Session:
        async def call_tool(self, tool, args):
            if tool == "market_fetch":
                return SimpleNamespace(content=[SimpleNamespace(text=json.dumps({"taskId": "t-1"}))])
            return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(
                {"taskId": args["taskId"], "state": "running"}))])

    monkeypatch.setattr(script, "POLL_SECONDS", 0)
    state: dict = {}
    done = asyncio.run(real_fetch_and_wait(_Session(), "slow", {}, deadline_seconds=0, state=state))
    assert done is False and state.get("timed_out") is True

    today = datetime(2026, 12, 17, 18, 30, tzinfo=script.TZ)
    requests = script.build_requests("shares", today)
    assert [name for name, _ in requests] == ["shares[000905.SH] members", "shares[000300.SH] members"]
    assert all(request["data"] == [{"kind": "shares"}] for _, request in requests)
    assert all(request["start"] == "2024-01-01" for _, request in requests)
