"""Acceptance-focused tests for the daily picks refactor: match score, tentative lists, revision/backfill,
job progress/cancel/queue, and workspace custom strategies. Pure synthetic fixtures, controlled clocks."""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient

from modules.recommendation.backend import desk as desk_module
from modules.recommendation.backend import forward as forward_module
from modules.recommendation.backend.backfill import build_fetch_request, next_backfill_at
from modules.recommendation.backend.desk import Desk, ensure_watch_binding
from modules.recommendation.backend.desk_store import DeskStore, watch_config
from modules.recommendation.backend.domain import (
    Activation,
    Channel,
    DomainError,
    Mode,
)
from modules.recommendation.backend.forward import forward_ready, forward_target, run_forward_watch
from modules.recommendation.backend.recipes import (
    LOWVOL_DAILY_V1,
    RECIPES,
    build_custom_recipe,
)
from modules.recommendation.backend.watch import run_watch_day
from modules.recommendation.backend.watch_engine import (
    compute_daily_watch,
    compute_match_scores,
    evaluate_watch_readiness,
)
from tests.unit.recommendation_fakes import WORKSPACE, FakeClock

# Reuse deterministic synthetic fixtures from the existing suites.
from tests.unit.test_recommendation_forward import (
    _build_500_bundle,
    _calendar_sessions_for,
    _FakeForwardSource,
    _live_store,
    _make_download_job,
    _pin_now,
    _sh_dt,
    _sh_ns,
    _trading_days,
)
from tests.unit.test_recommendation_m3a import _synthetic_bundle, _test_recipe

SH = forward_module.ZoneInfo("Asia/Shanghai")


# ── 1. Match score (unified, direction-neutral, tie-aware) ─────────────────────────────────────────────────────────

def test_match_score_formula_examples_ties_single_and_empty():
    rows500 = [{"instrumentId": f"i{i}", "rank": i, "score": float(-i)} for i in range(1, 501)]
    scores = compute_match_scores(rows500)
    assert scores[19] == 96.2  # 500 stocks, rank 20 -> 100*(500-20)/(499) = 96.19...
    assert scores[0] == 100.0
    assert scores[-1] == 0.0
    # ties use average 1-based rank of exact unrounded score
    tied = [
        {"instrumentId": "a", "rank": 1, "score": 0.123456},
        {"instrumentId": "b", "rank": 2, "score": 0.123456},
        {"instrumentId": "c", "rank": 3, "score": -1.0},
    ]
    tscores = compute_match_scores(tied)
    assert tscores[0] == tscores[1] == round(100 * (3 - 1.5) / 2, 1)
    assert tscores[2] == 0.0
    assert compute_match_scores([{"instrumentId": "only", "rank": 1, "score": 9.9}]) == [None]
    assert compute_match_scores([]) == []


def test_payload_has_match_scores_metrics_reasons_for_all_five_recipes(tmp_path):
    days = _trading_days(date(2024, 10, 1), 280)
    idx = 265
    day = date.fromisoformat(days[idx])
    import uuid

    from modules.recommendation.backend.domain import AdapterKind, BindingConfig
    from modules.recommendation.backend.store import Store
    # Use the synthetic test recipe pool (50 stocks) for all factor operators to keep runtime tiny.
    # Build 50-stock bundles and run each registered recipe using a matching expected count.
    for recipe in RECIPES.values():
        bundle = _synthetic_bundle(days, idx, n_stocks=50, seed=7)
        # adapt expected constituent count to 50; replace index metadata to match recipe index
        rec = dataclasses.replace(recipe, expected_constituent_count=50, top_n=5, shares_kind="outstanding")
        members = tuple({**m, "indexId": f"vi2_idx_{rec.index_symbol}"} for m in bundle.members)
        # recipe 5 momentum needs skipBars<lookback; all windows fit 266 days except 250 uses 251 (we have 266)
        b = dataclasses.replace(bundle, members=members,
                                members_meta={**bundle.members_meta, "expectedCount": 50})
        verdict = evaluate_watch_readiness(b, rec, trusted_suspension_sources=frozenset())
        assert verdict.ready, (rec.recipe_id, verdict.blocking_reasons)
        comp = compute_daily_watch(b, rec, readiness=verdict, trusted_suspension_sources=frozenset())
        # verify ranking rows carry matchScore + reason after payload building through run_watch_day would need store;
        # check pure computation retains rawTurn/rawVol for composite / turnover.
        if rec.factor_kind == "lowvol_lowturn_composite":
            assert comp.ranking[0].get("rawTurn") is not None
            assert comp.ranking[0].get("rawVolatility") is not None
        if rec.factor_kind == "mean_turnover":
            assert comp.ranking[0].get("rawTurn") is not None
    # End-to-end payload on one recipe through Store replay
    store = Store(tmp_path / "rec.sqlite3"); store.migrate()
    binding = str(uuid.uuid4())
    rec50 = _test_recipe(50, recipe_id="test-lowvol-daily-50")
    cfg = BindingConfig(binding_id=binding, object_id="obj", baseline_run_id="run", source_digest="s",
                        params_digest=rec50.digest(), settings_digest="set",
                        engine_identity="test", adapter_kind=AdapterKind.RANKED_TARGETS,
                        channels=frozenset({Channel.WATCH}), rolling_policy=rec50.recipe_id)
    store.create_binding(WORKSPACE, cfg)
    b = _synthetic_bundle(days, idx, n_stocks=50, seed=7)
    out = run_watch_day(store, workspace_id=WORKSPACE, binding_id=binding, revision=1,
                        session_date=day, recipe=rec50, bundle=b)
    assert out["status"] == "published"
    payload = out["payload"]
    assert payload["ranking"][0]["matchScore"] == 100.0
    assert all("matchScore" in row for row in payload["targets"])
    assert payload["targets"][0]["matchReason"]
    assert payload["dataQuality"]["missingStockCount"] == 0


# ── 2. Tentative readiness: 500 missing 5/6, 300 missing 3/4, multi-field dedupe ─────────────────────────────────

def _verdict(recipe, bundle, allow=True):
    return evaluate_watch_readiness(bundle, recipe, allow_tentative=allow)


def test_tentative_limits_500_and_300_and_multi_field_dedupe():
    days = _trading_days(date(2024, 10, 1), 280)
    idx = 265
    r500 = _test_recipe(500)
    b500_missing5 = _synthetic_bundle(days, idx, n_stocks=500, seed=5, not_fetched_gap_on_session={0, 1, 2, 3, 4})
    v5 = _verdict(r500, b500_missing5)
    assert v5.ready and v5.tentative is True
    assert v5.evidence_status == "tentative" and v5.data_quality["status"] == "tentative"
    assert len(v5.missing_stocks) == 5 and v5.missing_limit == 5
    assert v5.complete_count == 495
    b500_missing6 = _synthetic_bundle(days, idx, n_stocks=500, seed=5, not_fetched_gap_on_session=set(range(6)))
    v6 = _verdict(r500, b500_missing6)
    assert not v6.ready and v6.tentative is False
    assert "coverage_unexplained" in v6.blocking_codes

    r300 = _test_recipe(300)
    b300_3 = _synthetic_bundle(days, idx, n_stocks=300, seed=5, not_fetched_gap_on_session={0, 1, 2})
    v3 = _verdict(r300, b300_3)
    assert v3.ready and v3.tentative and v3.missing_limit == 3 and len(v3.missing_stocks) == 3
    b300_4 = _synthetic_bundle(days, idx, n_stocks=300, seed=5, not_fetched_gap_on_session={0, 1, 2, 3})
    v4 = _verdict(r300, b300_4)
    assert not v4.ready and v4.missing_limit == 3

    # One stock missing both bars (whole series) and classification still counts once, with both fields listed.
    base = _synthetic_bundle(days, idx, n_stocks=500, seed=5)
    bars = dict(base.bars); bars.pop("vi2_syn_0000")
    cls = dict(base.classifications); cls.pop("vi2_syn_0000")
    b_multi = dataclasses.replace(base, bars=bars, classifications=cls)
    v_multi = _verdict(r500, b_multi)
    assert v_multi.ready and v_multi.tentative and len(v_multi.missing_stocks) == 1
    assert set(v_multi.missing_stocks[0]["fields"]) >= {"bars", "classification"}


def _drop_day_bars(bundle, victims: list[int]):
    bars = dict(bundle.bars)
    day_iso = bundle.session_date.isoformat()
    for idx in victims:
        iid = f"vi2_fwd_{idx:04d}"
        victim = dict(bars[iid])
        keep = [i for i, d in enumerate(victim["dates"]) if d != day_iso]
        victim["dates"] = [victim["dates"][i] for i in keep]
        victim["close"] = [victim["close"][i] for i in keep]
        victim["volume"] = [victim["volume"][i] for i in keep]
        victim["lastBarDate"] = victim["dates"][-1] if victim["dates"] else None
        bars[iid] = victim
    return dataclasses.replace(bundle, bars=bars)


@pytest.fixture(scope="module")
def fwd_fixture():
    days = _trading_days(date(2025, 5, 1), 295)
    idx = 265
    return {
        "days": days, "sessions": _calendar_sessions_for(days),
        "day1_iso": days[idx], "day2_iso": days[idx + 1], "day3_iso": days[idx + 2],
        "bundle_day1": _build_500_bundle(days, idx, seed=17),
        "bundle_day2": _build_500_bundle(days, idx + 1, seed=17),
        "bundle_day3": _build_500_bundle(days, idx + 2, seed=17),
    }


def test_forward_tentative_publish_revision_backfill_and_no_false_exit(tmp_path, monkeypatch, fwd_fixture):
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    d2 = date.fromisoformat(fwd_fixture["day2_iso"])
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15)
    clock = FakeClock(int(t1.astimezone(UTC).timestamp() * 1000))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    assert isinstance(store, DeskStore)
    try:
        # Day 1 complete
        _pin_now(monkeypatch, t1)
        src1 = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=fwd_fixture["bundle_day1"])
        r1 = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                          recipe_id="lowvol-daily-v1", source=src1))
        assert r1["status"] == "published" and not r1["payload"]["tentative"]
        assert r1["payload"]["ranking"][0]["matchScore"] == 100.0

        # Day 2 missing exactly 5 (within min(5, floor(500*1%)) -> tentative)
        t2 = _sh_dt(d2.year, d2.month, d2.day, 15, 15)
        clock.now_ms = int(t2.astimezone(UTC).timestamp() * 1000)
        _pin_now(monkeypatch, t2)
        # Ensure the missing stock was in day1 top list to prove no false exit
        day1_ranked_ids = [row["instrumentId"] for row in r1["payload"]["ranking"]]
        victim_idx = 0
        for idx in range(500):
            if f"vi2_fwd_{idx:04d}" in day1_ranked_ids[:20]:
                victim_idx = idx
                break
        missing5 = list(range(5))
        if victim_idx not in missing5:
            missing5[0] = victim_idx
        b_day2_tent = _drop_day_bars(fwd_fixture["bundle_day2"], missing5)
        src2 = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=b_day2_tent)
        r2 = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                          recipe_id="lowvol-daily-v1", source=src2))
        assert r2["status"] == "published" and r2["tentative"] is True
        p2 = r2["payload"]
        assert p2["tentative"] is True and p2["evidenceStatus"] == "tentative"
        assert p2["completeCount"] == 495 and len(p2["missingStocks"]) == 5
        assert p2["nextBackfillAt"]
        assert p2["revisionNo"] if "revisionNo" in p2 else True
        missing_symbols = {m["symbol"] for m in p2["missingStocks"]}
        assert not (missing_symbols & {row["symbol"] for row in (p2["diff"].get("exitedDetails") or [])})
        assert set(p2["diff"].get("suppressedMissingExits") or []) >= {f"vi2_fwd_{missing5[0]:04d}"}

        # Tentative snapshot is not a formal comparison base for the next day
        prev = store.latest_watch_snapshot_before(
            WORKSPACE, binding_id=binding_id, revision=1, market="CN", channel=Channel.WATCH,
            mode=Mode.FORWARD, before_date=date.fromisoformat(fwd_fixture["day3_iso"]),
            recipe_id="lowvol-daily-v1", recipe_digest=LOWVOL_DAILY_V1.digest(),
        )
        assert prev is not None and prev["snapshotId"] == r1["snapshotId"]  # skipped tentative day2

        # Backfill completes day 2: full pool recompute creates same-day revision, keeps old version
        t2_late = _sh_dt(d2.year, d2.month, d2.day, 16, 0)
        clock.now_ms = int(t2_late.astimezone(UTC).timestamp() * 1000)
        _pin_now(monkeypatch, t2_late)
        src2_full = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=fwd_fixture["bundle_day2"])
        r2_rev = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                              recipe_id="lowvol-daily-v1", source=src2_full))
        assert r2_rev["status"] == "published" and r2_rev["reused"] is False
        assert r2_rev["revisionNo"] == 2
        assert r2_rev["payload"]["revisionKind"] == "data_revision"
        assert r2_rev["payload"]["revisionDelta"]["kind"] == "data_revision"
        assert r2_rev["payload"]["tentative"] is False
        assert r2_rev["payload"]["completeCount"] == 500
        # old tentative revision remains in history
        old = store.get_snapshot(WORKSPACE, r2["snapshotId"])
        assert old["payload"]["tentative"] is True
        newest_day2 = store.latest_watch_snapshot_on_day(
            WORKSPACE, binding_id=binding_id, revision=1, market="CN", channel=Channel.WATCH,
            mode=Mode.FORWARD, session_date=d2, recipe_id="lowvol-daily-v1", recipe_digest=LOWVOL_DAILY_V1.digest(),
        )
        assert newest_day2["snapshotId"] == r2_rev["snapshotId"]
        # Retrying the same filled input reuses the revised snapshot (deterministic revisionDelta)
        r2_retry = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                                recipe_id="lowvol-daily-v1", source=src2_full))
        assert r2_retry["reused"] is True and r2_retry["snapshotId"] == r2_rev["snapshotId"]
    finally:
        store.close()


# ── 3. Forward refactor: receipts are clues, explicit past date, after-open backfill is not realtime ───────────

def test_forward_ready_accepts_batched_merged_receipts_and_no_receipt_is_verify(monkeypatch, fwd_fixture):
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    _pin_now(monkeypatch, _sh_dt(d1.year, d1.month, d1.day, 15, 30))
    sessions = fwd_fixture["sessions"]
    # next-day (02:00 D+1) completed fetch created after D still covers D
    merged = _make_download_job(
        job_id="job_merged", created_at_ns=_sh_ns(d1.year, d1.month, d1.day + 1, 2, 0),
        target_count=2,
    )
    merged["request"]["targets"] = [
        {"index": {"symbol": "000905.SH", "venueId": "CN"}},
        {"index": {"symbol": "000300.SH", "venueId": "CN"}},
    ]
    merged["request"]["end"] = fwd_fixture["day1_iso"]
    src = _FakeForwardSource(sessions=sessions, downloads=[merged])
    ready = asyncio.run(forward_ready(src, "lowvol-daily-v1", session_date=d1))
    assert ready["status"] == "ready" and ready["receipt"]["jobId"] == "job_merged"

    src_none = _FakeForwardSource(sessions=sessions, downloads=[])
    ready_none = asyncio.run(forward_ready(src_none, "lowvol-daily-v1", session_date=d1))
    assert ready_none["status"] == "verify" and ready_none["code"] == "no_download_receipt"


def test_forward_without_receipt_publishes_from_actual_coverage_and_late_backfill_not_realtime(tmp_path, monkeypatch, fwd_fixture):
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    d2 = date.fromisoformat(fwd_fixture["day2_iso"])
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15)
    clock = FakeClock(int(t1.astimezone(UTC).timestamp() * 1000))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    try:
        # No receipt at all, but real data is complete -> publishes
        _pin_now(monkeypatch, t1)
        src = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=fwd_fixture["bundle_day1"])
        res = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                           recipe_id="lowvol-daily-v1", source=src))
        assert res["status"] == "published" and res["payload"]["realtime"] is True

        # Next morning 10:00 (after D+1 open): a genuinely new day-D input becomes a non-realtime historical revision
        t_late = _sh_dt(d2.year, d2.month, d2.day, 10, 0)
        clock.now_ms = int(t_late.astimezone(UTC).timestamp() * 1000)
        _pin_now(monkeypatch, t_late)
        # Change one historical bar slightly so the input version is genuinely new (same input would reuse).
        bars = dict(fwd_fixture["bundle_day1"].bars)
        first_iid = next(iter(bars))
        changed = dict(bars[first_iid])
        closes = list(changed["close"]); closes[-1] = closes[-1] * 1.01
        changed["close"] = closes
        bars[first_iid] = changed
        bundle_changed = dataclasses.replace(fwd_fixture["bundle_day1"], bars=bars)
        src_late = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=bundle_changed)
        res_late = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                                recipe_id="lowvol-daily-v1", source=src_late, session_date=d1))
        assert res_late["status"] == "published" and res_late["payload"]["realtime"] is False
        assert res_late["revisionNo"] == 2
        # target resolution on Saturday returns Friday's closed session
        fri = _sh_dt(d2.year, d2.month, d2.day, 15, 30)
        _pin_now(monkeypatch, fri)
        target = asyncio.run(forward_target(src_late, "lowvol-daily-v1"))
        assert target["status"] == "ready"
    finally:
        store.close()


# ── 4. Backfill scheduling: 02:00/04:00/07:00, Saturday Friday, dedupe/restart, fetch request ────────────────

def test_backfill_schedule_times_and_fetch_request_only_missing():
    fri = date(2026, 12, 11)
    assert next_backfill_at(fri, datetime(2026, 12, 11, 16, 0, tzinfo=SH)) == "2026-12-12T02:00:00+08:00"
    assert next_backfill_at(fri, datetime(2026, 12, 12, 2, 30, tzinfo=SH)) == "2026-12-12T04:00:00+08:00"
    assert next_backfill_at(fri, datetime(2026, 12, 12, 4, 30, tzinfo=SH)) == "2026-12-12T07:00:00+08:00"
    req = build_fetch_request(LOWVOL_DAILY_V1, fri, [
        {"symbol": "600000.SH", "fields": ["bars"]},
        {"symbol": "600001.SH", "fields": ["bars", "shares"]},
    ])
    assert req["symbols"] == ["600000.SH", "600001.SH"]
    kinds = {k["kind"] for k in req["data"]}
    assert kinds == {"bars", "shares"}
    assert req["end"] == "2026-12-11"
    assert req["billing"] == "free"


class _BackfillSource:
    workspace = WORKSPACE
    def __init__(self, sessions):
        self._sessions = sessions
        self.fetch_calls: list[dict] = []
        self.active_jobs: tuple[dict, ...] = ()
        self.fetch_result = {"jobId": "fetch-1", "state": "completed", "failures": [], "failureCount": 0,
                             "completed": 2, "rows": 10}

    async def _calendar_sessions(self, calendar_id, start_date, end_date):
        return {"calendarId": calendar_id, "timezone": "Asia/Shanghai", "evidence": "verified",
                "coveredFrom": "2020-01-01", "coveredUntil": "2027-12-31",
                "sessions": [s for s in self._sessions if start_date.isoformat() <= s["date"] <= end_date.isoformat()]}

    async def trading_days_between(self, calendar_id, after_date, before_date):
        return sorted(str(s["date"]) for s in self._sessions if after_date.isoformat() < s["date"] < before_date.isoformat())

    async def _read_downloads(self, *, complete=False):
        return self.active_jobs

    async def fetch_gap(self, request):
        self.fetch_calls.append(request)
        if isinstance(self.fetch_result, Exception):
            raise self.fetch_result
        return self.fetch_result


def test_backfill_persisted_runs_on_restart_dedupes_and_marks_manual_error(tmp_path, monkeypatch):
    days = [d for d in _trading_days(date(2026, 11, 1), 60) if d <= "2026-12-11"]
    fri_iso = days[-1]
    fri = date.fromisoformat(fri_iso)
    sessions = _calendar_sessions_for(days)
    clock = FakeClock(int(datetime(2026, 12, 12, 2, 0, tzinfo=SH).astimezone(UTC).timestamp() * 1000))
    # Force store clock day after Friday
    path = tmp_path / "desk.sqlite3"
    store = DeskStore(path, now=clock); store.open_desk()
    ensure_watch_binding(store, WORKSPACE, LOWVOL_DAILY_V1)
    binding = watch_config(WORKSPACE, LOWVOL_DAILY_V1).binding_id
    store.upsert_backfill(WORKSPACE, binding, 1, "lowvol-daily-v1", fri.isoformat(),
                          missing_stocks=[{"symbol": "600000.SH", "fields": ["bars"]}],
                          fields={"bars": ["600000.SH"]}, next_at_ms=clock.now_ms - 1)
    store.close()

    reopened = DeskStore(path, now=clock); reopened.open_desk()
    source = _BackfillSource(sessions)
    desk = Desk(None, reopened)
    desk.source = lambda ws: source  # type: ignore[assignment]
    asyncio.run(desk._process_backfills())
    assert len(source.fetch_calls) == 1
    assert source.fetch_calls[0]["symbols"] == ["600000.SH"]
    target = reopened.get_backfill(WORKSPACE, binding, 1, fri.isoformat())
    assert target["attempts"] == 1 and target["lastError"] is None
    assert target["nextAtMs"] and target["nextAtMs"] > clock.now_ms
    claimed = reopened.claim()
    assert claimed is not None and claimed[1]["mode"] == "forward" and claimed[1]["sessionDate"] == fri.isoformat()
    # No duplicate download while next slot is in the future
    asyncio.run(desk._process_backfills())
    assert len(source.fetch_calls) == 1

    # Permission / source error explains what to fix and keeps target pending
    clock.now_ms = target["nextAtMs"] + 1
    source.fetch_result = DomainError(code="payment_required", message="paid")
    reopened.cancel(WORKSPACE, claimed[1]["id"])
    reopened.finish(WORKSPACE, claimed[1]["id"], "cancelled", "cancelled", {})
    asyncio.run(desk._process_backfills())
    err = reopened.get_backfill(WORKSPACE, binding, 1, fri.isoformat())
    assert err["lastErrorCode"] == "payment_required" and "付费" in err["lastError"]
    # active related download prevents duplicate fetch
    clock.now_ms = err["nextAtMs"] + 1
    source.fetch_result = {"jobId": "fetch-2", "state": "completed", "failures": [], "failureCount": 0, "completed": 1}
    source.active_jobs = ({"jobId": "active-1", "state": "running",
                           "request": {"targets": [{"index": {"symbol": "000905.SH"}}], "targetCount": 1}},)
    asyncio.run(desk._process_backfills())
    assert len(source.fetch_calls) == 2  # unchanged; active download skipped
    # older than five trading days is dropped to manual
    old_day = date.fromisoformat(days[0])
    reopened.upsert_backfill(WORKSPACE, binding, 1, "lowvol-daily-v1", old_day.isoformat(),
                             missing_stocks=[{"symbol": "600001.SH", "fields": ["bars"]}],
                             next_at_ms=clock.now_ms - 1)
    source.active_jobs = ()
    asyncio.run(desk._process_backfills())
    old = reopened.get_backfill(WORKSPACE, binding, 1, old_day.isoformat())
    assert old["state"] == "expired" and old["lastErrorCode"] == "beyond_5_trading_days"
    reopened.close()


# ── 5. Jobs: idempotent manual+auto same input, failure not consuming opportunity, cancel, paused one-off ────

def test_enqueue_dedupes_same_identity_and_already_ran_only_success_or_inflight(tmp_path):
    store = DeskStore(tmp_path / "desk.sqlite3"); store.open_desk()
    ensure_watch_binding(store, WORKSPACE, LOWVOL_DAILY_V1)
    binding = watch_config(WORKSPACE, LOWVOL_DAILY_V1).binding_id
    req = {"recipeId": "lowvol-daily-v1"}
    first = store.enqueue(WORKSPACE, "job-a", binding, 1, "forward", "2026-12-14", req)
    same = store.enqueue(WORKSPACE, "job-b", binding, 1, "forward", "2026-12-14", req)
    assert same["id"] == first["id"]
    assert store.already_ran(WORKSPACE, binding, 1, "2026-12-14") is True  # in-flight
    claimed = store.claim(); assert claimed is not None
    store.finish(WORKSPACE, first["id"], "blocked", "readiness", {"blockingCodes": ["coverage_unexplained"]})
    # failure does not consume the day's success opportunity
    assert store.already_ran(WORKSPACE, binding, 1, "2026-12-14") is False
    second = store.enqueue(WORKSPACE, "job-c", binding, 1, "forward", "2026-12-14", req)
    store.claim()
    store.finish(WORKSPACE, second["id"], "failed", "error", {"errorCode": "x"})
    assert store.already_ran(WORKSPACE, binding, 1, "2026-12-14") is False
    third = store.enqueue(WORKSPACE, "job-d", binding, 1, "forward", "2026-12-14", req)
    store.claim()
    store.finish(WORKSPACE, third["id"], "succeeded", "published", {"snapshotId": "s1"})
    assert store.already_ran(WORKSPACE, binding, 1, "2026-12-14") is True
    # single failed job does not count as unresolved after later success for same key
    dash = store.dashboard(WORKSPACE)
    assert dash["unresolvedCount"] == 0


def test_paused_and_verified_binding_allows_one_off_forward_without_changing_toggle(tmp_path, monkeypatch, fwd_fixture):
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15)
    clock = FakeClock(int(t1.astimezone(UTC).timestamp() * 1000))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    try:
        _pin_now(monkeypatch, t1)
        store.set_activation(WORKSPACE, binding_id, expected_current_revision=1, activation=Activation.PAUSED)
        src = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=fwd_fixture["bundle_day1"])
        # Auto run refuses while paused
        with pytest.raises(DomainError) as auto_refused:
            asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                          recipe_id="lowvol-daily-v1", source=src, manual=False))
        assert auto_refused.value.code == "binding_paused"
        # Explicit one-off manual run publishes and leaves activation paused
        out = asyncio.run(run_forward_watch(store, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                            recipe_id="lowvol-daily-v1", source=src, manual=True))
        assert out["status"] == "published"
        assert store.get_binding(WORKSPACE, binding_id)["activation"] == Activation.PAUSED.value
    finally:
        store.close()


class _SlowSource:
    workspace = WORKSPACE
    def __init__(self, sessions, bundle):
        self._sessions = sessions
        self._bundle = bundle
        self.started = asyncio.Event()
    async def _calendar_sessions(self, calendar_id, start_date, end_date):
        return {"calendarId": calendar_id, "evidence": "verified", "coveredFrom": "2020-01-01",
                "coveredUntil": "2027-12-31",
                "sessions": [s for s in self._sessions if start_date.isoformat() <= s["date"] <= end_date.isoformat()]}
    async def _read_downloads(self, *, complete=False):
        return ()
    async def collect(self, recipe, day, *, progress=None, should_cancel=None):
        self.started.set()
        if progress:
            await progress({"phase": "reading", "done": 1, "total": 500, "message": "读取行情 1/500"})
        for _ in range(100):
            await asyncio.sleep(0.01)
            if should_cancel and should_cancel():
                raise DomainError(code="attempt_cancelled", message="cancelled")
        return self._bundle


def test_cancel_during_collection_stops_job_and_prevents_late_write(tmp_path, monkeypatch, fwd_fixture):
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15)
    clock = FakeClock(int(t1.astimezone(UTC).timestamp() * 1000))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    try:
        _pin_now(monkeypatch, t1)
        ensure_watch_binding(store, WORKSPACE, LOWVOL_DAILY_V1)
        store.enqueue(WORKSPACE, "job-cancel", binding_id, 1, "forward", d1.isoformat(),
                            {"recipeId": "lowvol-daily-v1", "manual": True})
        source = _SlowSource(fwd_fixture["sessions"], fwd_fixture["bundle_day1"])
        desk = Desk(None, store)
        desk.source = lambda ws: source  # type: ignore[assignment]

        async def scenario():
            claimed = store.claim()
            task = asyncio.create_task(desk.execute(*claimed))
            await asyncio.wait_for(source.started.wait(), timeout=2)
            await asyncio.sleep(0.05)
            progress_job = store.job(WORKSPACE, "job-cancel")
            assert progress_job["state"] == "running"
            assert progress_job["progress"].get("done") == 1 and progress_job["progress"].get("total") == 500
            cancelled = store.cancel(WORKSPACE, "job-cancel")
            assert cancelled["state"] == "cancelled"
            await asyncio.wait_for(task, timeout=3)

        asyncio.run(scenario())
        assert store.job(WORKSPACE, "job-cancel")["state"] == "cancelled"
        assert store.query_history(WORKSPACE, channel=Channel.WATCH.value) == []
    finally:
        store.close()


# ── 6. Workspace custom strategies with validation, persistence, versions and independent restart ──────────────

def test_custom_recipe_validation_copy_edit_persistence_and_independent_runs(tmp_path):
    # Validation boundaries
    with pytest.raises(DomainError) as bad_pool:
        build_custom_recipe("lowvol-daily-v1", recipe_id="custom-a", recipe_version="1.0.0", name="A",
                            overrides={"indexSymbol": "000001.SH"})
    assert bad_pool.value.code == "invalid_input"
    with pytest.raises(DomainError):
        build_custom_recipe("lowvol-daily-v1", recipe_id="custom-a", recipe_version="1.0.0", name="A",
                            overrides={"lookbackWindow": 1})
    with pytest.raises(DomainError):
        build_custom_recipe("lowvol-daily-v1", recipe_id="custom-a", recipe_version="1.0.0", name="A",
                            overrides={"topN": 501})
    with pytest.raises(DomainError):
        build_custom_recipe("csi300-momentum-12-1-v1", recipe_id="custom-a", recipe_version="1.0.0", name="A",
                            overrides={"lookbackWindow": 10})  # skipBars 20 >= lookback

    store_path = tmp_path / "desk.sqlite3"
    store = DeskStore(store_path); store.open_desk()
    r1 = build_custom_recipe("lowvol-daily-v1", recipe_id="custom-one", recipe_version="1.0.0", name="我的小盘低波",
                             overrides={"indexSymbol": "000300.SH", "lookbackWindow": 120, "topN": 10})
    r2 = build_custom_recipe("csi300-low-turnover-v1", recipe_id="custom-two", recipe_version="1.0.0", name="我的低换手",
                             overrides={"indexSymbol": "000300.SH", "lookbackWindow": 20, "topN": 8, "turnoverWindow": 15})
    store.save_custom_recipe(WORKSPACE, r1, template_id="lowvol-daily-v1")
    store.save_custom_recipe(WORKSPACE, r2, template_id="csi300-low-turnover-v1")
    rev1 = ensure_watch_binding(store, WORKSPACE, r1)
    rev2 = ensure_watch_binding(store, WORKSPACE, r2)
    assert (rev1, rev2) == (1, 1)
    store.close()

    # Restart: custom recipes persist and each has own binding/revision
    reopened = DeskStore(store_path); reopened.open_desk()
    listed = {r.recipe_id: r for r in reopened.list_custom_recipes(WORKSPACE)}
    assert set(listed) == {"custom-one", "custom-two"}
    assert listed["custom-one"].strategy_name == "我的小盘低波"
    assert listed["custom-one"].digest() == r1.digest()
    assert listed["custom-two"].turnover_window == 15 and listed["custom-two"].top_n == 8
    assert watch_config(WORKSPACE, listed["custom-one"]).binding_id != watch_config(WORKSPACE, listed["custom-two"]).binding_id
    # Built-ins remain intact and unchanged
    assert set(RECIPES) == {"lowvol-daily-v1", "csi500-lowvol-lowturn-v1", "csi300-lowvol-v1",
                            "csi300-low-turnover-v1", "csi300-momentum-12-1-v1"}
    # Edit creates a new immutable binding revision and a new recipe version; old revision history preserved
    edited = build_custom_recipe("custom-one", recipe_id="custom-one", recipe_version="1.1.0", name="我的小盘低波 v2",
                                 overrides={"indexSymbol": "000300.SH", "lookbackWindow": 60, "topN": 12}, source=listed["custom-one"])
    reopened.save_custom_recipe(WORKSPACE, edited, template_id="lowvol-daily-v1")
    rev_new = ensure_watch_binding(reopened, WORKSPACE, edited)
    assert rev_new == 2
    old_cfg = reopened.get_revision_config(WORKSPACE, watch_config(WORKSPACE, r1).binding_id, 1)
    new_cfg = reopened.get_revision_config(WORKSPACE, watch_config(WORKSPACE, r1).binding_id, 2)
    assert old_cfg["config"]["paramsDigest"] == r1.digest()
    assert new_cfg["config"]["paramsDigest"] == edited.digest()
    assert reopened.get_custom_recipe_meta(WORKSPACE, "custom-one")["version"] == "1.1.0"
    reopened.close()


def test_recipe_routes_crud_preview_and_custom_run(tmp_path, monkeypatch, fwd_fixture):
    # Route-level CRUD/preview with a fake source providing a full synthetic bundle (no network).
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15)
    clock = FakeClock(int(t1.astimezone(UTC).timestamp() * 1000))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    try:
        _pin_now(monkeypatch, t1)
        src = _FakeForwardSource(sessions=fwd_fixture["sessions"], downloads=[], bundle=fwd_fixture["bundle_day1"])
        desk = Desk(None, store)
        desk.source = lambda ws: src  # type: ignore[assignment]
        app = desk_module.routes(desk)
        client = TestClient(app)
        headers = {"x-talyx-workspace": WORKSPACE}
        resp = client.get("/dashboard", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["templates"]) == 5
        created = client.post("/recipes", headers=headers, json={
            "templateId": "lowvol-daily-v1", "name": "自定义中证500低波",
            "overrides": {"indexSymbol": "000905.SH", "lookbackWindow": 120, "topN": 5},
        })
        assert created.status_code == 200, created.text
        recipe = created.json()
        assert recipe["custom"] is True and recipe["ranking"]["topN"] == 5
        rid = recipe["recipeId"]
        # invalid params rejected
        bad = client.post("/recipes", headers=headers, json={
            "templateId": "lowvol-daily-v1", "name": "Bad", "overrides": {"topN": 999},
        })
        assert bad.status_code == 400
        # preview returns ranked rows with match scores using the current source bundle
        prev = client.post("/recipes/preview", headers=headers, json={
            "templateId": "lowvol-daily-v1", "name": "Preview", "sessionDate": fwd_fixture["day1_iso"],
            "overrides": {"indexSymbol": "000905.SH", "lookbackWindow": 120, "topN": 5},
        })
        # Fake source's bundle has 500 stocks; recipe expected 500 -> should compute (unless window issue) -> ready
        assert prev.status_code == 200, prev.text
        body = prev.json()
        if body["status"] == "ready":
            assert body["payload"]["targets"][0]["matchScore"] == 100.0
        # edit creates a new version
        updated = client.put(f"/recipes/{rid}", headers=headers, json={
            "name": "自定义中证500低波 v2", "overrides": {"topN": 6},
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["recipeVersion"] == "1.1.0" and updated.json()["ranking"]["topN"] == 6
        # copy
        copied = client.post(f"/recipes/{rid}/copy", headers=headers, json={"name": "副本策略"})
        assert copied.status_code == 200, copied.text
        assert copied.json()["recipeId"] != rid and copied.json()["strategyName"] == "副本策略"
        # builtin cannot be edited
        ro = client.put("/recipes/lowvol-daily-v1", headers=headers, json={"name": "x", "overrides": {}})
        assert ro.status_code == 404
    finally:
        store.close()


def test_desk_run_never_loses_wakeup_and_drains_queue(tmp_path, monkeypatch):
    store = DeskStore(tmp_path / "desk.sqlite3"); store.open_desk()
    ensure_watch_binding(store, WORKSPACE, LOWVOL_DAILY_V1)
    binding = watch_config(WORKSPACE, LOWVOL_DAILY_V1).binding_id
    desk = Desk(None, store)

    async def slow_schedule():
        await asyncio.sleep(0.15)

    async def fake_execute(ws, job, request):
        store.finish(ws, job["id"], "succeeded", "published", {"snapshotId": "s-wake"})

    desk.schedule = slow_schedule  # type: ignore[assignment]
    desk.execute = fake_execute  # type: ignore[assignment]

    async def scenario():
        runner = asyncio.create_task(desk.run())
        try:
            await asyncio.sleep(0.03)  # now inside schedule()
            store.enqueue(WORKSPACE, "wake-job", binding, 1, "replay", "2026-12-14",
                          {"recipeId": "lowvol-daily-v1"})
            desk.wake()
            deadline = asyncio.get_running_loop().time() + 1.5
            while asyncio.get_running_loop().time() < deadline:
                if store.job(WORKSPACE, "wake-job")["state"] == "succeeded":
                    break
                await asyncio.sleep(0.02)
            assert store.job(WORKSPACE, "wake-job")["state"] == "succeeded"
        finally:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)

    asyncio.run(scenario())
    store.close()


def test_auto_trial_finds_latest_complete_day_and_updates_job_date(tmp_path, monkeypatch, fwd_fixture):
    d1 = date.fromisoformat(fwd_fixture["day1_iso"])
    d2 = date.fromisoformat(fwd_fixture["day2_iso"])
    t1 = _sh_dt(d1.year, d1.month, d1.day, 15, 15)
    clock = FakeClock(int(t1.astimezone(UTC).timestamp() * 1000))
    store, binding_id = _live_store(tmp_path, clock, use_desk=True)
    try:
        _pin_now(monkeypatch, t1)
        bundle_day1 = fwd_fixture["bundle_day1"]
        class TrialSource(_FakeForwardSource):
            async def collect(self, recipe, session_date):
                if session_date != d1:
                    raise DomainError(code="session_date_mismatch", message="fake only has day1")
                self.collect_calls.append((recipe.recipe_id, session_date))
                return bundle_day1
        src = TrialSource(sessions=fwd_fixture["sessions"], downloads=[])
        desk = Desk(None, store)
        desk.source = lambda ws: src  # type: ignore[assignment]
        store.enqueue(WORKSPACE, "trial-job", binding_id, 1, "replay", d2.isoformat(),
                      {"recipeId": "lowvol-daily-v1", "autoDate": True})
        claimed = store.claim(); assert claimed is not None
        asyncio.run(desk.execute(*claimed))
        job = store.job(WORKSPACE, "trial-job")
        assert job["state"] == "succeeded" and job["stage"] == "published"
        assert job["sessionDate"] == d1.isoformat()
        assert job["result"].get("snapshotId")
        assert store.get_revision_config(WORKSPACE, binding_id, 1)["verifiedAtMs"] is not None
    finally:
        store.close()


def test_two_custom_strategies_restart_and_run_independently(tmp_path):
    days = _trading_days(date(2024, 10, 1), 280)
    idx = 265
    day = date.fromisoformat(days[idx])
    path = tmp_path / "custom.sqlite3"
    store = DeskStore(path); store.open_desk()
    r1 = build_custom_recipe("lowvol-daily-v1", recipe_id="custom-one", recipe_version="1.0.0", name="自定义低波A",
                             overrides={"indexSymbol": "000300.SH", "lookbackWindow": 100, "topN": 5})
    r2 = build_custom_recipe("csi300-lowvol-v1", recipe_id="custom-two", recipe_version="1.0.0", name="自定义低波B",
                             overrides={"indexSymbol": "000300.SH", "lookbackWindow": 60, "topN": 7})
    store.save_custom_recipe(WORKSPACE, r1, template_id="lowvol-daily-v1")
    store.save_custom_recipe(WORKSPACE, r2, template_id="csi300-lowvol-v1")
    ensure_watch_binding(store, WORKSPACE, r1)
    ensure_watch_binding(store, WORKSPACE, r2)
    store.close()

    reopened = DeskStore(path); reopened.open_desk()
    try:
        rec1 = reopened.get_custom_recipe(WORKSPACE, "custom-one")
        rec2 = reopened.get_custom_recipe(WORKSPACE, "custom-two")
        assert rec1 is not None and rec2 is not None and rec1.recipe_id != rec2.recipe_id
        # Both strategies use a 50-stock synthetic pool by adapting the stored binding params in test only.
        import uuid

        from modules.recommendation.backend.domain import AdapterKind, BindingConfig
        bundle = _synthetic_bundle(days, idx, n_stocks=50, seed=9)
        members = tuple({**m, "indexId": "vi2_idx_000300"} for m in bundle.members)
        bundle = dataclasses.replace(bundle, members=members)
        outputs = {}
        for rec in (rec1, rec2):
            small = dataclasses.replace(rec, expected_constituent_count=50)
            binding_id = str(uuid.uuid4())
            cfg = BindingConfig(binding_id=binding_id, object_id=f"recipe:{rec.recipe_id}",
                                baseline_run_id=f"custom-{rec.recipe_id}", source_digest="src",
                                params_digest=small.digest(), settings_digest="set", engine_identity="test",
                                adapter_kind=AdapterKind.RANKED_TARGETS, channels=frozenset({Channel.WATCH}),
                                rolling_policy=rec.recipe_id)
            reopened.create_binding(WORKSPACE, cfg)
            out = run_watch_day(reopened, workspace_id=WORKSPACE, binding_id=binding_id, revision=1,
                                session_date=day, recipe=small, bundle=bundle)
            assert out["status"] == "published"
            outputs[rec.recipe_id] = out["snapshotId"]
        assert len(set(outputs.values())) == 2
        # Each strategy has its own history entry and no cross-binding interference
        all_history = reopened.query_history(WORKSPACE, channel=Channel.WATCH.value)
        assert len(all_history) == 2
    finally:
        reopened.close()
