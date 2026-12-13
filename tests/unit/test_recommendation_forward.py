"""Unit tests for modules.recommendation.backend.forward (real post-close forward daily watch).

Pure synthetic fixtures and lightweight fakes — zero network, zero production data, zero fetches.
"""
from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from modules.recommendation.backend import forward
from modules.recommendation.backend.desk_store import DeskStore, watch_config
from modules.recommendation.backend.domain import (
    Activation,
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    JobState,
    Mode,
    ReasonCode,
    SignalPin,
    Validity,
    to_utc_ms,
)
from modules.recommendation.backend.forward import (
    forward_evidence_summary,
    forward_ready,
    forward_session,
    run_forward_watch,
)
from modules.recommendation.backend.recipes import LOWVOL_DAILY_V1, DailyWatchRecipe
from modules.recommendation.backend.store import Store
from modules.recommendation.backend.watch_engine import WatchInputBundle
from tests.unit.recommendation_fakes import WORKSPACE, FakeClock, activating_a_binding

_SH = ZoneInfo("Asia/Shanghai")


# ── Time & synthetic market helpers ────────────────────────────────────────────────────────────────────────────────

def _sh_dt(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=_SH)


def _sh_ns(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> int:
    moment = _sh_dt(y, m, d, hh, mm, ss).astimezone(UTC)
    delta = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000


def _trading_days(start: date, count: int) -> list[str]:
    days: list[str] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def _calendar_sessions_for(days: list[str]) -> list[dict[str, Any]]:
    return [
        {"date": d, "open": f"{d}T01:30:00Z", "close": f"{d}T07:00:00Z", "breaks": []}
        for d in days
    ]


def _make_download_job(
    *,
    job_id: str = "job_csi500_post_close",
    state: str = "completed",
    created_at_ns: int | str,
    target: dict[str, Any] | None = None,
    target_count: int = 1,
    kinds: list[dict[str, Any]] | None = None,
    start: str | None = "2020-01-01",
    end: str | None = None,
    done: int = 1000,
    total: int = 1000,
    failed: int = 0,
    rows: int = 125_000,
    bytes_count: int = 6_000_000,
    interruption: str | None = None,
    waiting_for: str | None = None,
    environment: str = "production",
) -> dict[str, Any]:
    first_target = target if target is not None else {
        "index": {"instrumentId": "vi2_idx_000905", "symbol": "000905.SH", "displaySymbol": "000905.SH", "venueId": "CN"},
    }
    req: dict[str, Any] = {
        "targets": [first_target],
        "targetCount": target_count,
        "kinds": kinds if kinds is not None else [{"kind": "bars", "timeframe": "1d"}, {"kind": "actions"}],
        "environment": environment,
    }
    if start is not None:
        req["start"] = start
    if end is not None:
        req["end"] = end
    return {
        "jobId": job_id,
        "state": state,
        "createdAt": str(created_at_ns),
        "request": req,
        "done": done,
        "total": total,
        "rows": rows,
        "bytes": bytes_count,
        "failed": failed,
        "waitingFor": waiting_for,
        "waitingUntil": None,
        "interruption": interruption,
    }


def _build_500_bundle(days: list[str], session_index: int, *, seed: int = 11) -> WatchInputBundle:
    """Build a valid deterministic 500-stock WatchInputBundle for ``LOWVOL_DAILY_V1``."""
    session_iso = days[session_index]
    session_day = date.fromisoformat(session_iso)
    cutoff_iso = f"{session_iso}T15:00:00+08:00"
    used_days = days[: session_index + 1]
    n_days = len(used_days)
    industries_pool = ["电子", "医药", "机械", "化工", "金融"]

    rng = np.random.default_rng(seed)
    members: list[dict[str, Any]] = []
    instruments: dict[str, dict[str, Any]] = {}
    bars: dict[str, dict[str, Any]] = {}
    factors: dict[str, dict[str, Any]] = {}
    classifications: dict[str, dict[str, Any]] = {}
    shares: dict[str, dict[str, Any]] = {}

    for idx in range(500):
        iid = f"vi2_fwd_{idx:04d}"
        symbol = f"{600000 + idx:06d}.SH"
        name = f"前向股{idx:03d}"
        members.append({
            "indexId": "vi2_idx_000905",
            "instrumentId": iid,
            "code": symbol,
            "symbol": symbol,
            "name": name,
            "start": "2020-01-01",
            "end": None,
            "knownAt": "2020-01-01T00:00:00Z",
        })
        instruments[iid] = {
            "instrumentId": iid,
            "symbol": symbol,
            "displaySymbol": symbol,
            "name": name,
            "venueId": "CN",
            "calendarId": "XSHG",
            "assetClass": "equity",
            "adjustmentEligible": True,
            "listedFrom": "2015-01-05",
            "active": True,
        }
        sigma = 0.008 + (idx % 25) * 0.0012
        rets = rng.normal(0.0002, sigma, size=n_days)
        prices = np.round(10.0 * np.exp(np.cumsum(rets)), 4).tolist()
        vols = [float(200_000 + (idx % 10) * 50_000)] * n_days
        bars[iid] = {
            "dates": used_days,
            "close": prices,
            "volume": vols,
            "gaps": [],
            "revision": 1,
            "source": {"sourceId": "synthetic", "name": "Synthetic"},
            "lastBarDate": session_iso,
        }
        factors[iid] = {"rows": [], "revision": 1, "source": "synthetic", "start": used_days[0], "end": session_iso,
                        "metaPresent": True}
        classifications[iid] = {
            "rows": [{"level": "industry", "name": industries_pool[idx % len(industries_pool)],
                      "code": f"C{idx % 5}", "start": "2020-01-01", "end": None, "knownAt": "2020-01-01T00:00:00Z"}],
            "revision": 1, "source": "synthetic", "problem": None,
        }
        shares[iid] = {
            "rows": [{"date": "2024-09-30", "shares": float((1 + (idx % 10)) * 1e8),
                      "kind": "outstanding", "knownAt": "2024-10-30T16:00:00Z"}],
            "revision": 1, "source": "synthetic", "problem": None,
        }

    return WatchInputBundle(
        session_date=session_day,
        data_cutoff_at=cutoff_iso,
        calendar_id="XSHG",
        calendar_evidence="verified",
        calendar_covered_until="2027-12-31",
        calendar_sessions=tuple(_calendar_sessions_for(used_days)),
        members_meta={"revision": 10, "unmapped": 0, "problem": None, "total": 500, "metaPresent": True},
        members=tuple(members),
        instruments=instruments,
        bars=bars,
        factors=factors,
        classifications=classifications,
        shares=shares,
        market_downloads=(),
        suspension_evidence={},
        data_through=session_iso,
    )


class _FakeMarketClient:
    """Minimal public MarketClient fake supporting ``downloads(op='list')`` pagination only (zero fetches)."""

    def __init__(self, jobs: list[dict[str, Any]], *, page_size: int = 50, error: Exception | None = None):
        self._jobs = list(jobs)
        self._page_size = page_size
        self._error = error
        self.calls: list[tuple[dict[str, Any], str | None]] = []

    async def downloads(self, req: dict[str, Any], *, workspace: str | None = None) -> dict[str, Any]:
        self.calls.append((req, workspace))
        if self._error is not None:
            raise self._error
        op = req["operation"]
        assert op["op"] == "list", "forward_ready must only call market.downloads op='list'"
        start = int(op.get("cursor") or 0)
        limit = min(int(op.get("limit") or self._page_size), self._page_size)
        chunk = self._jobs[start : start + limit]
        end = start + len(chunk)
        return {"jobs": chunk, "nextCursor": str(end) if end < len(self._jobs) else None}


class _FakeForwardSource:
    """Lightweight read-only MarketWatchSource fake supporting calendar, downloads, collect, and gaps."""

    def __init__(
        self,
        *,
        workspace: str = WORKSPACE,
        sessions: list[dict[str, Any]] | None = None,
        calendar_evidence: str = "verified",
        covered_from: str = "2020-01-01",
        covered_until: str = "2027-12-31",
        calendar_error: Exception | None = None,
        downloads: list[dict[str, Any]] | None = None,
        downloads_error: Exception | None = None,
        use_client_downloads_only: bool = False,
        bundle: WatchInputBundle | None = None,
        on_collect=None,
    ):
        self.workspace = workspace
        self._sessions = list(sessions or [])
        self._calendar_evidence = calendar_evidence
        self._covered_from = covered_from
        self._covered_until = covered_until
        self._calendar_error = calendar_error
        self.client = _FakeMarketClient(downloads or [], error=downloads_error)
        self._use_client_downloads_only = use_client_downloads_only
        self._bundle = bundle
        self._on_collect = on_collect
        self.calendar_calls: list[tuple[str, date, date]] = []
        self.collect_calls: list[tuple[str, date]] = []
        self.gap_calls: list[tuple[str, date, date]] = []

    async def _calendar_sessions(self, calendar_id: str, start_date: date, end_date: date) -> dict[str, Any]:
        self.calendar_calls.append((calendar_id, start_date, end_date))
        if self._calendar_error is not None:
            raise self._calendar_error
        s_iso, e_iso = start_date.isoformat(), end_date.isoformat()
        matched = [s for s in self._sessions if s_iso <= str(s.get("date") or "") <= e_iso]
        evidence = self._calendar_evidence
        if evidence == "verified" and (s_iso < self._covered_from or e_iso > self._covered_until):
            evidence = "unknown"
        return {
            "calendarId": calendar_id,
            "timezone": "Asia/Shanghai",
            "evidence": evidence,
            "coveredFrom": self._covered_from,
            "coveredUntil": self._covered_until,
            "sessions": matched,
        }

    async def _read_downloads(self, *, complete: bool = False) -> tuple[dict[str, Any], ...]:
        if self._use_client_downloads_only:
            raise AssertionError("should have used client.downloads when _read_downloads is absent")
        jobs: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            op: dict[str, Any] = {"op": "list", "limit": 200 if complete else 24}
            if cursor is not None:
                op["cursor"] = cursor
            page = await self.client.downloads({"operation": op}, workspace=self.workspace)
            jobs.extend(page["jobs"])
            cursor = page["nextCursor"]
            if cursor is None:
                break
        return tuple(jobs)

    async def trading_days_between(self, calendar_id: str, after_date: date, before_date: date) -> list[str]:
        self.gap_calls.append((calendar_id, after_date, before_date))
        a_iso, b_iso = after_date.isoformat(), before_date.isoformat()
        return sorted(str(s["date"]) for s in self._sessions if a_iso < str(s["date"]) < b_iso)

    async def collect(self, recipe: DailyWatchRecipe, session_date: date) -> WatchInputBundle:
        self.collect_calls.append((recipe.recipe_id, session_date))
        if self._on_collect is not None:
            self._on_collect(recipe, session_date)
        assert self._bundle is not None, "test must provide bundle when collect is expected"
        return self._bundle


class _ClientOnlyForwardSource(_FakeForwardSource):
    """Source without ``_read_downloads`` / ``download_receipts`` to verify ``source.client.downloads`` fallback."""

    _read_downloads = None  # type: ignore[assignment]


@pytest.fixture(scope="module")
def csi500_fixture():
    # Trading days ending around 2026-06-15 (Mon) and 2026-06-16 (Tue)
    days = _trading_days(date(2025, 5, 1), 295)
    day1_idx = 265
    day2_idx = 266
    bundle_day1 = _build_500_bundle(days, day1_idx, seed=17)
    bundle_day2 = _build_500_bundle(days, day2_idx, seed=17)
    return {
        "days": days,
        "sessions": _calendar_sessions_for(days),
        "day1_iso": days[day1_idx],
        "day2_iso": days[day2_idx],
        "bundle_day1": bundle_day1,
        "bundle_day2": bundle_day2,
    }


def _live_store(tmp_path, clock: FakeClock, *, use_desk: bool = False) -> tuple[Store, str]:
    db_path = tmp_path / "recommendation.sqlite3"
    store: Store = DeskStore(db_path, now=clock) if use_desk else Store(db_path, now=clock)
    if isinstance(store, DeskStore):
        store.open_desk()
        cfg = watch_config(WORKSPACE, LOWVOL_DAILY_V1)
    else:
        store.migrate()
        cfg = BindingConfig(
            binding_id=str(uuid.uuid4()),
            object_id=LOWVOL_DAILY_V1.derived_from["strategyObjectId"],
            baseline_run_id=LOWVOL_DAILY_V1.derived_from["baselineRunId"],
            source_digest="src-fwd-1",
            params_digest=LOWVOL_DAILY_V1.digest(),
            settings_digest="settings-fwd-1",
            engine_identity="daily-watch/1.1.0",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin(parameter="signal", version_id="ver-5165bcf4042e"),),
            market="CN",
            timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
            rolling_policy=LOWVOL_DAILY_V1.recipe_id,
        )
    store.create_binding(WORKSPACE, cfg)
    activating_a_binding(store, WORKSPACE, cfg.binding_id, revision=1, activation=Activation.ENABLED.value)
    return store, cfg.binding_id


def _pin_now(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(forward, "_now_utc", lambda: moment.astimezone(UTC))


# ── 1. forward_session tests ───────────────────────────────────────────────────────────────────────────────────────

def test_forward_session_closed_non_trading_day(monkeypatch):
    # 2026-06-13 is Saturday (not in weekday trading sessions)
    sessions = _calendar_sessions_for(["2026-06-12", "2026-06-15"])
    src = _FakeForwardSource(sessions=sessions)
    _pin_now(monkeypatch, _sh_dt(2026, 6, 13, 16, 0, 0))

    res = asyncio.run(forward_session(src, "lowvol-daily-v1"))
    assert res == {"sessionDate": None, "status": "closed", "closeAt": None, "validUntil": None}


def test_forward_session_waiting_market_before_close(monkeypatch):
    sessions = _calendar_sessions_for(["2026-06-15", "2026-06-16"])
    src = _FakeForwardSource(sessions=sessions)
    _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 14, 59, 59))

    res = asyncio.run(forward_session(src, "lowvol-daily-v1"))
    assert res == {
        "sessionDate": "2026-06-15",
        "status": "waiting_market",
        "closeAt": "2026-06-15T15:00:00+08:00",
        "validUntil": None,
    }


def test_forward_session_calendar_unknown_variants(monkeypatch):
    _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 15, 30, 0))
    sessions = _calendar_sessions_for(["2026-06-15", "2026-06-16"])

    # a) unverified evidence
    src_unverified = _FakeForwardSource(sessions=sessions, calendar_evidence="unknown")
    assert asyncio.run(forward_session(src_unverified, "lowvol-daily-v1")) == {
        "sessionDate": None, "status": "calendar_unknown", "closeAt": None, "validUntil": None,
    }

    # b) coveredUntil earlier than today
    src_stale_cal = _FakeForwardSource(sessions=sessions, covered_until="2026-06-14")
    assert asyncio.run(forward_session(src_stale_cal, "lowvol-daily-v1")) == {
        "sessionDate": None, "status": "calendar_unknown", "closeAt": None, "validUntil": None,
    }

    # c) DomainError(code="calendar_unknown") from calendar provider
    src_err = _FakeForwardSource(calendar_error=DomainError(code="calendar_unknown", message="broken pages"))
    assert asyncio.run(forward_session(src_err, "lowvol-daily-v1")) == {
        "sessionDate": None, "status": "calendar_unknown", "closeAt": None, "validUntil": None,
    }

    # d) missing close timestamp in today's session
    src_bad_close = _FakeForwardSource(sessions=[{"date": "2026-06-15", "open": "2026-06-15T01:30:00Z", "close": None}])
    assert asyncio.run(forward_session(src_bad_close, "lowvol-daily-v1")) == {
        "sessionDate": None, "status": "calendar_unknown", "closeAt": None, "validUntil": None,
    }


def test_forward_session_ready_after_close_next_open_and_fallback(monkeypatch):
    # Friday 2026-06-12 -> next trading day is Monday 2026-06-15 09:30+08:00
    sessions = _calendar_sessions_for(["2026-06-12", "2026-06-15"])
    src = _FakeForwardSource(sessions=sessions)
    _pin_now(monkeypatch, _sh_dt(2026, 6, 12, 15, 0, 0))

    res = asyncio.run(forward_session(src, "lowvol-daily-v1"))
    assert res == {
        "sessionDate": "2026-06-12",
        "status": "ready",
        "closeAt": "2026-06-12T15:00:00+08:00",
        "validUntil": "2026-06-15T09:30:00+08:00",
    }
    assert res["closeAt"].endswith("+08:00")
    assert res["validUntil"].endswith("+08:00")

    # Calendar coverage ends exactly at today -> still verified for today, validUntil falls back to tomorrow 09:00+08:00
    src_edge = _FakeForwardSource(sessions=sessions, covered_until="2026-06-12")
    res_edge = asyncio.run(forward_session(src_edge, "lowvol-daily-v1"))
    assert res_edge == {
        "sessionDate": "2026-06-12",
        "status": "ready",
        "closeAt": "2026-06-12T15:00:00+08:00",
        "validUntil": "2026-06-13T09:00:00+08:00",
    }


# ── 2. forward_ready tests ─────────────────────────────────────────────────────────────────────────────────────────

def test_forward_ready_no_receipt_and_session_not_ready(monkeypatch):
    sessions = _calendar_sessions_for(["2026-06-15", "2026-06-16"])

    # Before close
    _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 14, 0, 0))
    src_early = _FakeForwardSource(sessions=sessions, downloads=[])
    r_early = asyncio.run(forward_ready(src_early, "lowvol-daily-v1"))
    assert r_early["status"] == "waiting_market"
    assert r_early["code"] == "session_waiting_market"

    # After close, no downloads at all
    _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 15, 15, 0))
    src_empty = _FakeForwardSource(sessions=sessions, downloads=[])
    r_empty = asyncio.run(forward_ready(src_empty, "lowvol-daily-v1"))
    assert r_empty["status"] == "waiting_market"
    assert r_empty["code"] == "no_download_receipt"
    assert r_empty["message"]


def test_forward_ready_unqualified_receipt_matrix(monkeypatch):
    sessions = _calendar_sessions_for(["2026-06-15", "2026-06-16"])
    _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 15, 30, 0))
    after_close_ns = _sh_ns(2026, 6, 15, 15, 5, 0)
    before_close_ns = _sh_ns(2026, 6, 15, 14, 59, 59)
    yesterday_ns = _sh_ns(2026, 6, 14, 16, 0, 0)

    cases: list[tuple[str, dict[str, Any], str]] = [
        ("created_before_close", _make_download_job(created_at_ns=before_close_ns), "no_post_close_download"),
        ("created_yesterday", _make_download_job(created_at_ns=yesterday_ns), "no_post_close_download"),
        ("wrong_index", _make_download_job(created_at_ns=after_close_ns, target={"index": "000300.SH"}),
         "download_target_mismatch"),
        ("bare_symbol_not_index", _make_download_job(created_at_ns=after_close_ns, target={"symbol": "000905.SH"}),
         "download_target_mismatch"),
        ("multiple_targets_ambiguous", _make_download_job(created_at_ns=after_close_ns, target_count=2),
         "download_target_mismatch"),
        ("missing_actions_kind", _make_download_job(created_at_ns=after_close_ns,
                                                    kinds=[{"kind": "bars", "timeframe": "1d"}]),
         "download_kinds_incomplete"),
        ("wrong_bars_timeframe", _make_download_job(created_at_ns=after_close_ns,
                                                    kinds=[{"kind": "bars", "timeframe": "1h"}, {"kind": "actions"}]),
         "download_kinds_incomplete"),
        ("interrupted_state", _make_download_job(created_at_ns=after_close_ns, state="interrupted",
                                                 interruption="workspace_closed"),
         "download_not_completed"),
        ("has_failures", _make_download_job(created_at_ns=after_close_ns, done=999, total=1000, failed=1),
         "download_has_failures"),
        ("incomplete_items", _make_download_job(created_at_ns=after_close_ns, done=999, total=1000, failed=0),
         "download_incomplete"),
        ("below_lower_bound", _make_download_job(created_at_ns=after_close_ns, done=999, total=999, failed=0),
         "download_items_insufficient"),
        ("stale_end_date", _make_download_job(created_at_ns=after_close_ns, end="2026-06-14"),
         "download_range_incomplete"),
        ("stale_members_until", _make_download_job(
            created_at_ns=after_close_ns,
            target={"index": "000905.SH", "membersUntil": str(_sh_ns(2026, 6, 14, 15, 0, 0))},
        ), "download_range_incomplete"),
    ]

    for label, job, expected_code in cases:
        src = _FakeForwardSource(sessions=sessions, downloads=[job])
        res = asyncio.run(forward_ready(src, "lowvol-daily-v1"))
        assert res["status"] == "waiting_market", label
        assert res["code"] == expected_code, (label, res)
        assert "receipt" not in res, label

    # Active in-progress download for same index must block even if an older completed post-close job exists
    valid_old = _make_download_job(job_id="job_old_ok", created_at_ns=_sh_ns(2026, 6, 15, 15, 2, 0))
    running_new = _make_download_job(job_id="job_running", state="running", done=200, total=1000,
                                     created_at_ns=_sh_ns(2026, 6, 15, 15, 10, 0))
    src_active = _FakeForwardSource(sessions=sessions, downloads=[running_new, valid_old])
    res_active = asyncio.run(forward_ready(src_active, "lowvol-daily-v1"))
    assert res_active["status"] == "waiting_market"
    assert res_active["code"] == "download_in_progress"

    # Incomplete pagination raises market_incomplete -> waiting_market
    src_err = _FakeForwardSource(sessions=sessions, downloads_error=DomainError(code="market_incomplete", message="loop"))
    res_err = asyncio.run(forward_ready(src_err, "lowvol-daily-v1"))
    assert res_err["status"] == "waiting_market"
    assert res_err["code"] == "market_incomplete"


def test_forward_ready_valid_receipt_via_client_and_no_fabricated_completed_at(monkeypatch):
    sessions = _calendar_sessions_for(["2026-06-15", "2026-06-16"])
    _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 15, 20, 0))
    created_ns = _sh_ns(2026, 6, 15, 15, 5, 30)
    unrelated_job = _make_download_job(
        job_id="job_us", created_at_ns=_sh_ns(2026, 6, 15, 15, 12, 0),
        target={"symbol": "AAPL"}, done=1, total=1,
    )
    good_job = _make_download_job(job_id="job_csi500_ok", created_at_ns=created_ns, done=1000, total=1000, failed=0)

    src = _ClientOnlyForwardSource(sessions=sessions, downloads=[unrelated_job, good_job], use_client_downloads_only=True)
    res = asyncio.run(forward_ready(src, "lowvol-daily-v1"))
    assert res["status"] == "ready"
    receipt = res["receipt"]
    assert receipt["jobId"] == "job_csi500_ok"
    assert receipt["state"] == "completed"
    assert receipt["createdAt"] == "2026-06-15T15:05:30+08:00"
    assert "completedAt" not in receipt  # never fabricate completedAt
    assert receipt["indexSymbol"] == "000905.SH"
    assert receipt["targetCount"] == 1
    assert receipt["kinds"] == ["actions", "bars:1d"]
    assert receipt["done"] == 1000
    assert receipt["total"] == 1000
    assert receipt["failed"] == 0
    assert src.client.calls and src.client.calls[0][1] == WORKSPACE


# ── 3. run_forward_watch tests ─────────────────────────────────────────────────────────────────────────────────────

def test_run_forward_watch_pre_gate_blocks_without_collect_or_snapshots(tmp_path, monkeypatch):
    clock = FakeClock(to_utc_ms(_sh_dt(2026, 6, 13, 15, 30, 0)))
    store, binding_id = _live_store(tmp_path, clock)
    try:
        sessions = _calendar_sessions_for(["2026-06-12", "2026-06-15", "2026-06-16"])

        # a) Non-trading day -> session_closed
        _pin_now(monkeypatch, _sh_dt(2026, 6, 13, 15, 30, 0))
        src_closed = _FakeForwardSource(sessions=sessions)
        r_closed = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src_closed,
        ))
        assert r_closed["status"] == "blocked"
        assert r_closed["published"] is False
        assert r_closed["snapshotId"] is None
        assert r_closed["blockingCodes"] == ["session_closed"]
        assert src_closed.collect_calls == []

        # b) Before close -> session_waiting_market
        _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 14, 30, 0))
        src_open = _FakeForwardSource(sessions=sessions)
        r_open = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src_open,
        ))
        assert r_open["status"] == "blocked"
        assert r_open["blockingCodes"] == ["session_waiting_market"]
        assert src_open.collect_calls == []

        # c) Calendar unknown -> session_calendar_unknown
        _pin_now(monkeypatch, _sh_dt(2026, 6, 15, 15, 30, 0))
        src_unk = _FakeForwardSource(sessions=sessions, calendar_evidence="unknown")
        r_unk = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src_unk,
        ))
        assert r_unk["status"] == "blocked"
        assert r_unk["blockingCodes"] == ["session_calendar_unknown"]
        assert src_unk.collect_calls == []

        # d) Session ready, but no receipt -> waiting_market
        src_no_rec = _FakeForwardSource(sessions=sessions, downloads=[])
        r_wait = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src_no_rec,
        ))
        assert r_wait["status"] == "blocked"
        assert r_wait["published"] is False
        assert r_wait["blockingCodes"] == ["waiting_market"]
        assert src_no_rec.collect_calls == []

        # e) Workspace mismatch raises DomainError
        src_other_ws = _FakeForwardSource(workspace="other-ws", sessions=sessions)
        with pytest.raises(DomainError) as exc_ws:
            asyncio.run(run_forward_watch(
                store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                recipe_id="lowvol-daily-v1", source=src_other_ws,
            ))
        assert exc_ws.value.code == "workspace_context_mismatch"

        # f) Requested session_date != today raises DomainError
        with pytest.raises(DomainError) as exc_day:
            asyncio.run(run_forward_watch(
                store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                recipe_id="lowvol-daily-v1", source=src_no_rec, session_date=date(2026, 6, 12),
            ))
        assert exc_day.value.code == "session_date_mismatch"

        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []
    finally:
        store.close()


def test_run_forward_watch_publishes_reuses_and_compares_next_day(tmp_path, monkeypatch, csi500_fixture):
    day1_iso = csi500_fixture["day1_iso"]
    day2_iso = csi500_fixture["day2_iso"]
    d1 = date.fromisoformat(day1_iso)
    d2 = date.fromisoformat(day2_iso)

    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15, 0)
    clock = FakeClock(to_utc_ms(t1))
    store, binding_id = _live_store(tmp_path, clock)
    try:
        _pin_now(monkeypatch, t1)
        receipt1 = _make_download_job(
            job_id="job_day1", created_at_ns=_sh_ns(d1.year, d1.month, d1.day, 15, 5, 0),
            done=1000, total=1000, failed=0,
        )
        src1 = _FakeForwardSource(
            sessions=csi500_fixture["sessions"],
            downloads=[receipt1],
            bundle=csi500_fixture["bundle_day1"],
        )

        res1 = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src1,
        ))
        assert res1["status"] == "published"
        assert res1["published"] is True
        assert res1["reused"] is False
        assert res1["snapshotId"]
        assert res1["revisionNo"] == 1
        assert res1["payload"]["mode"] == Mode.FORWARD.value
        assert res1["payload"]["validity"] == Validity.CURRENT.value
        assert res1["payload"]["sessionDate"] == day1_iso
        assert res1["payload"]["selectedCount"] == 20
        assert res1["payload"]["universeCount"] == 500
        assert res1["payload"]["diff"]["first"] is True

        # Verify sealed manifest stores forwardEvidence (without fabricated completedAt)
        manifest = store.get_manifest(WORKSPACE, res1["manifestId"])
        fe = manifest["content"]["forwardEvidence"]
        assert fe["session"]["sessionDate"] == day1_iso
        assert fe["session"]["closeAt"].endswith("+08:00")
        assert fe["session"]["validUntil"].endswith("+08:00")
        assert fe["receipt"]["jobId"] == "job_day1"
        assert "completedAt" not in fe["receipt"]
        assert fe["observedAt"].endswith("+08:00")

        # Verify helper summary
        ev_sum = forward_evidence_summary(res1)
        assert ev_sum["status"] == "published"
        assert ev_sum["snapshotId"] == res1["snapshotId"]
        assert ev_sum["receiptJobId"] == "job_day1"
        assert ev_sum["selectedCount"] == 20

        # Verify lease was released cleanly (a fresh lease can be acquired immediately)
        lease_check = store.acquire_lease(WORKSPACE, res1["slotId"], "probe-owner", 10_000, explicit_validation=False)
        store.release_lease(WORKSPACE, res1["slotId"], lease_check.token)

        # Idempotent retry 5 minutes later with the same download receipt reuses snapshot
        t1_retry = _sh_dt(d1.year, d1.month, d1.day, 15, 20, 0)
        clock.now_ms = to_utc_ms(t1_retry)
        _pin_now(monkeypatch, t1_retry)
        res1_retry = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src1,
        ))
        assert res1_retry["status"] == "published"
        assert res1_retry["reused"] is True
        assert res1_retry["snapshotId"] == res1["snapshotId"]

        # Next trading day publishes and compares against Day 1
        t2 = _sh_dt(d2.year, d2.month, d2.day, 15, 15, 0)
        clock.now_ms = to_utc_ms(t2)
        _pin_now(monkeypatch, t2)
        receipt2 = _make_download_job(
            job_id="job_day2", created_at_ns=_sh_ns(d2.year, d2.month, d2.day, 15, 5, 0),
            done=1000, total=1000, failed=0,
        )
        src2 = _FakeForwardSource(
            sessions=csi500_fixture["sessions"],
            downloads=[receipt2, receipt1],
            bundle=csi500_fixture["bundle_day2"],
        )
        res2 = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src2,
        ))
        assert res2["status"] == "published"
        assert res2["reused"] is False
        assert res2["payload"]["sessionDate"] == day2_iso
        assert res2["payload"]["diff"]["first"] is False
        assert res2["payload"]["diff"]["previousSnapshotId"] == res1["snapshotId"]
        assert src2.gap_calls == [("XSHG", d1, d2)]
    finally:
        store.close()


def test_run_forward_watch_blocks_on_missing_data_and_releases_lease(tmp_path, monkeypatch, csi500_fixture):
    day1_iso = csi500_fixture["day1_iso"]
    d1 = date.fromisoformat(day1_iso)
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15, 0)
    clock = FakeClock(to_utc_ms(t1))
    store, binding_id = _live_store(tmp_path, clock)
    try:
        _pin_now(monkeypatch, t1)
        # Drop today's bar from 1 constituent -> 499/500 unknown gap must block
        base_bundle = csi500_fixture["bundle_day1"]
        broken_bars = dict(base_bundle.bars)
        victim_id = "vi2_fwd_0000"
        victim = dict(broken_bars[victim_id])
        victim["dates"] = list(victim["dates"][:-1])
        victim["close"] = list(victim["close"][:-1])
        victim["volume"] = list(victim["volume"][:-1])
        victim["lastBarDate"] = victim["dates"][-1]
        broken_bars[victim_id] = victim
        broken_bundle = dataclasses.replace(base_bundle, bars=broken_bars)

        receipt = _make_download_job(
            job_id="job_day1_ok", created_at_ns=_sh_ns(d1.year, d1.month, d1.day, 15, 5, 0),
        )
        src = _FakeForwardSource(sessions=csi500_fixture["sessions"], downloads=[receipt], bundle=broken_bundle)

        res = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src,
        ))
        assert res["status"] == "blocked"
        assert res["published"] is False
        assert res["snapshotId"] is None
        assert res["payload"] is None
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in res["blockingCodes"]
        assert res["attemptId"] is not None

        # Blocked attempt recorded, zero snapshots written
        attempts = store.list_slot_attempts(WORKSPACE, res["slotId"])
        assert len(attempts) == 1
        assert attempts[0]["job_state"] == JobState.BLOCKED.value
        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []

        # Lease was released in finally (not leaked)
        lease_after = store.acquire_lease(WORKSPACE, res["slotId"], "next-worker", 10_000, explicit_validation=False)
        store.release_lease(WORKSPACE, res["slotId"], lease_after.token)
    finally:
        store.close()


def test_run_forward_watch_publication_expired_blocks_without_snapshot(tmp_path, monkeypatch, csi500_fixture):
    day1_iso = csi500_fixture["day1_iso"]
    day2_iso = csi500_fixture["day2_iso"]
    d1 = date.fromisoformat(day1_iso)
    d2 = date.fromisoformat(day2_iso)

    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15, 0)
    after_deadline = _sh_dt(d2.year, d2.month, d2.day, 9, 30, 0)  # exact next open = validUntil
    clock = FakeClock(to_utc_ms(t1))
    store, binding_id = _live_store(tmp_path, clock)
    try:
        _pin_now(monkeypatch, t1)
        receipt = _make_download_job(
            job_id="job_day1_ok", created_at_ns=_sh_ns(d1.year, d1.month, d1.day, 15, 5, 0),
        )

        # Case 1: clock advances past validUntil during source.collect -> blocked before writing snapshot
        def _expire_clock(_recipe, _day):
            clock.now_ms = to_utc_ms(after_deadline)

        src = _FakeForwardSource(
            sessions=csi500_fixture["sessions"],
            downloads=[receipt],
            bundle=csi500_fixture["bundle_day1"],
            on_collect=_expire_clock,
        )
        res = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src,
        ))
        assert res["status"] == "blocked"
        assert res["published"] is False
        assert res["snapshotId"] is None
        assert res["payload"] is None
        assert res["blockingCodes"] == ["publication_expired"]
        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []

        # Lease was released cleanly
        slot_id = store.ensure_slot(WORKSPACE, binding_id, 1, "CN", d1, Channel.WATCH, Mode.FORWARD)
        lease = store.acquire_lease(WORKSPACE, slot_id, "probe", 10_000, explicit_validation=False)
        store.release_lease(WORKSPACE, slot_id, lease.token)

        # Case 2: _persist_watch_bundle raises DomainError(code="publication_expired") inside commit -> clean blocked
        clock.now_ms = to_utc_ms(t1)
        src2 = _FakeForwardSource(
            sessions=csi500_fixture["sessions"],
            downloads=[receipt],
            bundle=csi500_fixture["bundle_day1"],
        )

        def _raise_expired(*args, **kwargs):
            raise DomainError(code="publication_expired", message="The publication window has closed")

        monkeypatch.setattr(forward, "_persist_watch_bundle", _raise_expired)
        res2 = asyncio.run(run_forward_watch(
            store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
            recipe_id="lowvol-daily-v1", source=src2,
        ))
        assert res2["status"] == "blocked"
        assert res2["published"] is False
        assert res2["blockingCodes"] == ["publication_expired"]
        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []
    finally:
        store.close()


def test_run_forward_watch_lease_lost_and_desk_cancel(tmp_path, monkeypatch, csi500_fixture):
    day1_iso = csi500_fixture["day1_iso"]
    d1 = date.fromisoformat(day1_iso)
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15, 0)
    clock = FakeClock(to_utc_ms(t1))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    assert isinstance(store, DeskStore)
    try:
        _pin_now(monkeypatch, t1)
        receipt = _make_download_job(
            job_id="job_day1_ok", created_at_ns=_sh_ns(d1.year, d1.month, d1.day, 15, 5, 0),
        )

        # 1) User cancels a desk job during source.collect -> DeskStore.acquire_lease raises attempt_cancelled
        job_id = "fwd-job-cancel"
        store.enqueue(WORKSPACE, job_id, binding_id, 1, "forward", day1_iso, {"recipeId": "lowvol-daily-v1"})
        claimed = store.claim()
        assert claimed is not None

        def _cancel_mid_collect(_recipe, _day):
            store.cancel(WORKSPACE, job_id)

        src_cancel = _FakeForwardSource(
            sessions=csi500_fixture["sessions"],
            downloads=[receipt],
            bundle=csi500_fixture["bundle_day1"],
            on_collect=_cancel_mid_collect,
        )
        with pytest.raises(DomainError) as exc_cancel:
            asyncio.run(run_forward_watch(
                store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                recipe_id="lowvol-daily-v1", source=src_cancel, actor=f"desk:{job_id}",
            ))
        assert exc_cancel.value.code == "attempt_cancelled"
        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []

        # 2) Binding paused after lease acquired (revoking lease token) -> raises DomainError, zero snapshot written
        job_id_2 = "fwd-job-revoked"
        store.enqueue(WORKSPACE, job_id_2, binding_id, 1, "forward", day1_iso, {"recipeId": "lowvol-daily-v1"})
        assert store.claim() is not None

        orig_compute = forward.compute_daily_watch

        def _pause_during_compute(*args, **kwargs):
            # Desk job is already in 'publishing' stage; pausing the binding revokes all live leases
            assert store.job(WORKSPACE, job_id_2)["stage"] == "publishing"
            assert store.job(WORKSPACE, job_id_2)["cancellable"] is False
            store.set_activation(WORKSPACE, binding_id, expected_current_revision=1, activation=Activation.PAUSED)
            return orig_compute(*args, **kwargs)

        monkeypatch.setattr(forward, "compute_daily_watch", _pause_during_compute)
        src_revoked = _FakeForwardSource(
            sessions=csi500_fixture["sessions"],
            downloads=[receipt],
            bundle=csi500_fixture["bundle_day1"],
        )
        with pytest.raises(DomainError) as exc_revoked:
            asyncio.run(run_forward_watch(
                store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                recipe_id="lowvol-daily-v1", source=src_revoked, actor=f"desk:{job_id_2}",
            ))
        assert exc_revoked.value.code in {"lease_stale", "binding_paused"}
        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []
    finally:
        store.close()
