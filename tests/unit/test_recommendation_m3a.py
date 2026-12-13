"""M3-A unit tests: #8 independent daily watch list — G06, G07, G08, G10.

Pure synthetic fixtures, zero production data, zero network. Every test verifies strict separation between the
independent daily ``watch`` channel and the original monthly ``decision`` / ``simulation`` channels.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import uuid
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from modules.recommendation.backend.domain import (
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    JobState,
    LongOnlyEqualBudget,
    Mode,
    Outcome,
    Publication,
    ReasonCode,
    SignalPin,
    Validity,
)
from modules.recommendation.backend.recipes import (
    LOWVOL_DAILY_V1,
    DailyWatchRecipe,
    get_recipe,
    list_recipes,
)
from modules.recommendation.backend.store import Store
from modules.recommendation.backend.watch import (
    render_watch_markdown,
    run_watch_day,
    run_watch_day_async,
    watch_detail,
)
from modules.recommendation.backend.watch_engine import (
    WatchInputBundle,
    adjust_close_pit,
    compare_watch_snapshots,
    compute_daily_watch,
    evaluate_watch_readiness,
)


def _test_recipe(expected_constituents: int | None, *, recipe_id: str | None = None, **overrides) -> DailyWatchRecipe:
    """Explicit synthetic-pool test recipe (never bypasses formal ``LOWVOL_DAILY_V1``)."""
    rid = recipe_id or (
        f"test-lowvol-daily-{expected_constituents}" if expected_constituents is not None
        else "test-lowvol-daily-unspecified"
    )
    return dataclasses.replace(
        LOWVOL_DAILY_V1,
        recipe_id=rid,
        expected_constituent_count=expected_constituents,
        **overrides,
    )

# ── Synthetic fixture builders ─────────────────────────────────────────────────────────────────────────────────────

def _trading_days(start: date, count: int) -> list[str]:
    days: list[str] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def _make_sessions(days: list[str]) -> tuple[dict, ...]:
    return tuple(
        {"date": d, "open": f"{d}T01:30:00Z", "close": f"{d}T07:00:00Z", "breaks": []}
        for d in days
    )


def _synthetic_bundle(
    days: list[str],
    session_index: int,
    *,
    n_stocks: int = 30,
    seed: int = 42,
    listed_offsets: dict[int, int] | None = None,
    missing_on_session: set[int] | None = None,
    not_fetched_gap_on_session: set[int] | None = None,
    suspended_evidence: dict[int, dict] | None = None,
    industries_override: dict[int, str] | None = None,
    factors_override: dict[int, list[dict]] | None = None,
    extra_future_days: int = 0,
    future_price_mult: float = 1.0,
    future_factor_on_next_day: dict[int, dict] | None = None,
    member_indices: list[int] | None = None,
    unmapped_members: int = 0,
    downloads: tuple[dict, ...] = (),
    calendar_evidence: str = "verified",
    calendar_covered_until: str = "2027-12-31",
) -> WatchInputBundle:
    """Build a deterministic synthetic WatchInputBundle up to ``days[session_index]``."""
    session_iso = days[session_index]
    session_day = date.fromisoformat(session_iso)
    cutoff_iso = f"{session_iso}T15:00:00+08:00"
    total_days = days[: session_index + 1 + extra_future_days]
    listed_offsets = listed_offsets or {}
    missing_on_session = missing_on_session or set()
    not_fetched_gap_on_session = not_fetched_gap_on_session or set()
    suspended_evidence = suspended_evidence or {}
    industries_override = industries_override or {}
    factors_override = factors_override or {}
    future_factor_on_next_day = future_factor_on_next_day or {}

    chosen = member_indices if member_indices is not None else list(range(n_stocks))
    industries_pool = ["电子", "医药", "机械", "化工", "金融"]

    members: list[dict] = []
    instruments: dict[str, dict] = {}
    bars: dict[str, dict] = {}
    factors: dict[str, dict] = {}
    classifications: dict[str, dict] = {}
    shares: dict[str, dict] = {}
    susp_map: dict[str, dict] = {}

    for idx in chosen:
        stock_rng = np.random.default_rng(seed * 10000 + idx)
        iid = f"vi2_syn_{idx:04d}"
        symbol = f"{600000 + idx:06d}.SH"
        name = f"测试股{idx:03d}"
        start_offset = listed_offsets.get(idx, 0)
        listed_iso = days[start_offset] if start_offset > 0 else "2015-01-05"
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
            "listedFrom": listed_iso,
            "active": True,
        }
        # Distinct volatility per stock; draw over full ``days`` so extra_future_days never shifts historical draws.
        sigma = 0.008 + (idx % 25) * 0.0012
        rets = stock_rng.normal(0.0002, sigma, size=len(days))[: len(total_days)]
        prices = 10.0 * np.exp(np.cumsum(rets))
        if extra_future_days > 0 and future_price_mult != 1.0:
            prices[session_index + 1 :] *= future_price_mult
        vols = stock_rng.integers(100_000, 5_000_000, size=len(days))[: len(total_days)].astype(float)

        b_dates, b_close, b_vol = [], [], []
        for t, d in enumerate(total_days):
            if t < start_offset:
                continue
            if t == session_index and (idx in missing_on_session or idx in not_fetched_gap_on_session):
                continue
            b_dates.append(d)
            b_close.append(round(float(prices[t]), 4))
            b_vol.append(float(vols[t]))

        gaps: list[dict] = []
        if idx in not_fetched_gap_on_session:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            d_dt = datetime(session_day.year, session_day.month, session_day.day, tzinfo=ZoneInfo("Asia/Shanghai"))
            s_ns = int(d_dt.timestamp()) * 1_000_000_000
            gaps.append({"start": str(s_ns), "end": str(s_ns + 86_400 * 1_000_000_000), "reason": "not_fetched"})

        bars[iid] = {
            "dates": b_dates,
            "close": b_close,
            "volume": b_vol,
            "gaps": gaps,
            "revision": 1 + extra_future_days,
            "source": {"sourceId": "synthetic", "name": "Synthetic"},
            "lastBarDate": b_dates[-1] if b_dates else None,
        }
        fac_rows = list(factors_override.get(idx, []))
        if idx in future_factor_on_next_day:
            fac_rows.append(future_factor_on_next_day[idx])
        factors[iid] = {"rows": fac_rows, "revision": 1 + len(fac_rows), "source": None}
        ind = industries_override.get(idx, industries_pool[idx % len(industries_pool)])
        classifications[iid] = {
            "rows": [{"level": "industry", "name": ind, "code": f"C{idx % 5}",
                      "start": "2020-01-01", "end": None, "knownAt": "2020-01-01T00:00:00Z"}],
            "revision": 1, "source": None, "problem": None,
        }
        shares[iid] = {
            "rows": [{"date": "2024-09-30", "shares": float((1 + (idx % 10)) * 1e8),
                      "kind": "outstanding", "knownAt": "2024-10-30T16:00:00Z"}],
            "revision": 1, "source": None, "problem": None,
        }
        if idx in suspended_evidence:
            susp_map[iid] = suspended_evidence[idx]

    for u in range(unmapped_members):
        members.append({
            "indexId": "vi2_idx_000905", "instrumentId": None,
            "code": f"900{u:03d}.SH", "symbol": f"900{u:03d}.SH", "name": None,
            "start": "2020-01-01", "end": None, "knownAt": "2020-01-01T00:00:00Z",
        })

    return WatchInputBundle(
        session_date=session_day,
        data_cutoff_at=cutoff_iso,
        calendar_id="XSHG",
        calendar_evidence=calendar_evidence,
        calendar_covered_until=calendar_covered_until,
        calendar_sessions=_make_sessions(total_days),
        members_meta={"revision": 10, "unmapped": unmapped_members, "problem": None},
        members=tuple(members),
        instruments=instruments,
        bars=bars,
        factors=factors,
        classifications=classifications,
        shares=shares,
        market_downloads=downloads,
        suspension_evidence=susp_map,
        data_through=session_iso,
    )


def _create_store_and_binding(tmp_path, *, include_decision: bool = True) -> tuple[Store, str, str]:
    store = Store(tmp_path / "recommendation.sqlite3")
    store.migrate()
    workspace_id = "ws-m3a-test"
    binding_id = str(uuid.uuid4())
    channels = frozenset({Channel.WATCH, Channel.DECISION, Channel.SIMULATION} if include_decision else {Channel.WATCH})
    cfg = BindingConfig(
        binding_id=binding_id,
        object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
        baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
        source_digest="src-digest-1",
        params_digest="params-digest-1",
        settings_digest="settings-digest-1",
        engine_identity="python-3.13",
        adapter_kind=AdapterKind.RANKED_TARGETS,
        signal_pins=(SignalPin(parameter="signal", version_id="ver-5165bcf4042e"),),
        market="CN",
        timezone="Asia/Shanghai",
        channels=channels,
        budget=LongOnlyEqualBudget(weight_each=0.0475, cash_weight=0.05),
    )
    store.create_binding(workspace_id, cfg)
    return store, workspace_id, binding_id


# ── Recipe tests ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_recipe_lowvol_daily_v1_traceable_and_separated():
    recipe = get_recipe("lowvol-daily-v1")
    assert recipe is LOWVOL_DAILY_V1
    assert recipe.recipe_version == "1.1.0"
    assert recipe.expected_constituent_count == 500
    spec = recipe.specification()
    assert spec["recipeVersion"] == "1.1.0"
    assert spec["universe"]["expectedConstituentCount"] == 500
    assert spec["factor"]["formula"] == "Std($close/Ref($close,1)-1, 250)"
    assert spec["derivedFrom"]["originalFormula"] == 'TResample(Std($close/Ref($close,1)-1, 250), "1m")'
    assert spec["factor"]["lookbackWindow"] == 250
    assert spec["factor"]["warmupBars"] == 250
    assert spec["preprocessing"]["extremes"] == "mad3"
    assert spec["preprocessing"]["scale"] == "zscore"
    assert spec["preprocessing"]["neutralize"] == "industry+size"
    assert spec["ranking"]["direction"] == "asc"
    assert spec["ranking"]["topN"] == 20
    assert spec["ranking"]["positionsFabricated"] is False
    assert spec["ranking"]["weightsFabricated"] is False
    assert spec["availability"]["carryForward"] is False
    assert len(recipe.digest()) == 64
    assert recipe.digest() == get_recipe("lowvol-daily-v1").digest()
    assert len(list_recipes()) >= 1
    with pytest.raises(DomainError) as exc:
        get_recipe("nonexistent-recipe")
    assert exc.value.code == "unknown_recipe"

    # Formal CSI 500 recipe MUST refuse small pools (no test bypass in formal recipe)
    days = _trading_days(date(2025, 1, 2), 275)
    v_small = evaluate_watch_readiness(_synthetic_bundle(days, 270, n_stocks=30, seed=7), LOWVOL_DAILY_V1)
    assert v_small.ready is False
    assert v_small.data_quality["expectedConstituentCount"] == 500
    assert v_small.data_quality["activeConstituentCount"] == 30


# ── G06: Formula parity, preprocessing, tie-breaking, multi-day & adjustment day ───────────────────────────────────

def test_g06_exact_formula_preprocessing_and_tie_breaking():
    days = _trading_days(date(2025, 1, 2), 275)
    recipe_30 = _test_recipe(30)
    # Give stocks 0 and 1 unique single-member industries -> both have exact residual 0.0 -> tests deterministic tie-break!
    bundle = _synthetic_bundle(
        days, 270, n_stocks=30, seed=7,
        industries_override={0: "唯一行业A", 1: "唯一行业B"},
    )
    comp = compute_daily_watch(bundle, recipe_30)
    assert comp.outcome is Outcome.SELECTED
    assert comp.universe_count == 30
    assert comp.ranked_count == 30
    assert comp.selected_count == 20
    assert comp.excluded_count == 0
    assert comp.preprocessing_stats["tiePairs"] >= 1

    # Verify the two sole-industry stocks both have exact 0.0 score and rank in symbol ascending order
    by_sym = {row["symbol"]: row for row in comp.ranking}
    assert by_sym["600000.SH"]["score"] == 0.0
    assert by_sym["600001.SH"]["score"] == 0.0
    assert by_sym["600000.SH"]["rank"] < by_sym["600001.SH"]["rank"]

    # Independent mathematical cross-check against pandas rolling std + MAD3 + zscore + Frisch-Waugh OLS
    raw_vals = {}
    log_sizes = {}
    inds = {}
    w_dates = days[:271]
    for iid, bar in bundle.bars.items():
        s = pd.Series(bar["close"], index=bar["dates"], dtype=float).reindex(w_dates)
        ret = s / s.shift(1) - 1.0
        raw_vals[iid] = float(ret.rolling(250, min_periods=1).std(ddof=1).iloc[-1])
        sh = bundle.shares[iid]["rows"][-1]["shares"]
        log_sizes[iid] = math.log(bar["close"][-1] * sh)
        inds[iid] = bundle.classifications[iid]["rows"][-1]["name"]
    iids = sorted(raw_vals)
    arr = np.array([raw_vals[i] for i in iids], dtype=float)
    med = np.median(arr)
    mad = np.median(np.abs(arr - med)) * 1.4826
    arr = np.clip(arr, med - 3 * mad, med + 3 * mad)
    arr = (arr - np.mean(arr)) / np.std(arr, ddof=1)
    # OLS with industry dummies + log_size
    df = pd.DataFrame({"y": arr, "size": [log_sizes[i] for i in iids], "ind": [inds[i] for i in iids]}, index=iids)
    dummies = pd.get_dummies(df["ind"], dtype=float)
    X = np.column_stack([dummies.to_numpy(), df["size"].to_numpy()])
    coef, *_ = np.linalg.lstsq(X, df["y"].to_numpy(), rcond=None)
    expected = df["y"].to_numpy() - X @ coef
    computed = {row["instrumentId"]: row["score"] for row in comp.ranking}
    max_err = max(abs(computed[iid] - expected[k]) for k, iid in enumerate(iids))
    assert max_err < 1e-12

    # Never invent weights or positions
    for row in comp.top_list:
        assert row["weight"] is None
        assert row["direction"] is None


def test_g06_ordinary_month_end_cross_month_and_constituent_adjustment_days(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_30 = _test_recipe(30)
    try:
        # Build calendar spanning month-end (2026-05-29 -> 2026-06-01), ordinary days, and constituent adjustment day
        days = _trading_days(date(2025, 4, 1), 320)
        idx_me = next(i for i in range(260, len(days) - 5) if days[i][:7] != days[i + 1][:7])
        # Day 0: month-end (first observation)
        r0 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=date.fromisoformat(days[idx_me]), recipe=recipe_30,
                           bundle=_synthetic_bundle(days, idx_me, n_stocks=30, seed=11))
        assert r0["status"] == "published"
        assert r0["payload"]["diff"]["first"] is True
        assert r0["payload"]["diff"]["comparisonState"] == "first_observation"
        assert r0["payload"]["diff"]["entered"] == []
        assert r0["payload"]["mode"] == "replay"
        assert r0["payload"]["validity"] == "historical"

        # Day 1: cross-month trading day
        r1 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=date.fromisoformat(days[idx_me + 1]), recipe=recipe_30,
                           bundle=_synthetic_bundle(days, idx_me + 1, n_stocks=30, seed=11))
        assert r1["payload"]["diff"]["first"] is False
        assert r1["payload"]["diff"]["previousSessionDate"] == days[idx_me]
        assert r1["payload"]["diff"]["historyGap"] is False

        # Days 2, 3, 4: three ordinary trading days
        for offset in (2, 3, 4):
            r = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=date.fromisoformat(days[idx_me + offset]), recipe=recipe_30,
                              bundle=_synthetic_bundle(days, idx_me + offset, n_stocks=30, seed=11))
            assert r["status"] == "published"
            assert r["payload"]["diff"]["previousSessionDate"] == days[idx_me + offset - 1]

        # Day 5: index constituent adjustment day — drop rank-1 stock from universe & add new stock 30
        prev_top1_iid = r["payload"]["targets"][0]["instrumentId"]
        prev_top1_idx = int(prev_top1_iid.split("_")[-1])
        new_members = [i for i in range(30) if i != prev_top1_idx] + [30]
        r_adj = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=date.fromisoformat(days[idx_me + 5]), recipe=recipe_30,
                              bundle=_synthetic_bundle(days, idx_me + 5, n_stocks=31, seed=11,
                                                       member_indices=new_members))
        assert r_adj["status"] == "published"
        exited_map = {e["instrumentId"]: e for e in r_adj["payload"]["diff"]["exitedDetails"]}
        assert prev_top1_iid in exited_map
        assert exited_map[prev_top1_iid]["exitReason"] == "left_universe"
        assert exited_map[prev_top1_iid]["currentRank"] is None
    finally:
        store.close()


# ── G07: Future data perturbation invariance & historical adjustment revision audit ────────────────────────────────

def test_g07_future_perturbation_does_not_affect_historical_watch_list(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_30 = _test_recipe(30)
    try:
        days = _trading_days(date(2025, 1, 2), 280)
        d_idx = 265
        session_day = date.fromisoformat(days[d_idx])
        next_day_iso = days[d_idx + 1]

        clean_bundle = _synthetic_bundle(days, d_idx, n_stocks=30, seed=19)
        r_clean = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                session_date=session_day, recipe=recipe_30,
                                bundle=clean_bundle, observed_at="2026-12-13T12:00:00Z")

        # Wildly perturb future data AFTER D: 10x future prices + fake 5:1 split on D+1 + future share & industry rows
        perturbed_bundle = _synthetic_bundle(
            days, d_idx, n_stocks=30, seed=19,
            extra_future_days=5,
            future_price_mult=10.0,
            future_factor_on_next_day={
                0: {"exDate": next_day_iso, "splitFactor": 5.0, "dividendFactor": 0.5,
                    "knownAt": f"{next_day_iso}T00:00:00Z"},
            },
        )
        # Also append future shares and future industry classification with knownAt > cutoff_D
        perturbed_bundle.shares["vi2_syn_0000"]["rows"].append({
            "date": next_day_iso, "shares": 9.9e12, "kind": "outstanding",
            "knownAt": f"{next_day_iso}T08:00:00Z",
        })
        perturbed_bundle.classifications["vi2_syn_0000"]["rows"].append({
            "level": "industry", "name": "未来新行业", "code": "Z99",
            "start": next_day_iso, "end": None, "knownAt": f"{next_day_iso}T08:00:00Z",
        })
        # Re-run on the same store -> must produce bit-exact identical scores, requestKey, and reuse snapshotId!
        r_perturbed = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                    session_date=session_day, recipe=recipe_30,
                                    bundle=perturbed_bundle, observed_at="2026-12-13T12:05:00Z")
        assert r_perturbed["snapshotId"] == r_clean["snapshotId"]
        assert r_perturbed["reused"] is True
        assert r_perturbed["requestKey"] == r_clean["requestKey"]
        assert r_perturbed["resultDigest"] == r_clean["resultDigest"]
        assert r_perturbed["payload"]["ranking"] == r_clean["payload"]["ranking"]
    finally:
        store.close()


def test_g07_historical_adjustment_revision_appends_new_auditable_revision(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_25 = _test_recipe(25)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d_idx = 265
        ex_day = days[200]
        session_day = date.fromisoformat(days[d_idx])

        b1 = _synthetic_bundle(days, d_idx, n_stocks=25, seed=23)
        r1 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=session_day, recipe=recipe_25, bundle=b1)
        assert r1["revisionNo"] == 1

        # Revise a corporate action BEFORE D -> produces new requestKey & appends revision #2, keeping #1 intact
        b2 = _synthetic_bundle(
            days, d_idx, n_stocks=25, seed=23,
            factors_override={0: [{"exDate": ex_day, "splitFactor": 2.0, "dividendFactor": 0.95,
                                   "knownAt": f"{ex_day}T00:00:00Z"}]},
        )
        r2 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=session_day, recipe=recipe_25, bundle=b2)
        assert r2["revisionNo"] == 2
        assert r2["snapshotId"] != r1["snapshotId"]
        assert r2["reused"] is False
        # Revision 1 stays untouched and readable, revision 2 points back to revision 1
        s1 = store.get_snapshot(ws, r1["snapshotId"])
        s2 = store.get_snapshot(ws, r2["snapshotId"])
        assert s1["revisionNo"] == 1
        assert s2["previousSnapshotId"] == r1["snapshotId"]
    finally:
        store.close()


def test_g07_adjust_close_pit_ignores_future_actions():
    dates = ["2026-11-27", "2026-11-30", "2026-12-01"]
    raw = np.array([10.0, 10.2, 10.5])
    past_only = [{"exDate": "2026-11-30", "splitFactor": 1.0, "dividendFactor": 0.98,
                  "knownAt": "2026-11-30T00:00:00Z"}]
    with_future = past_only + [{"exDate": "2026-12-02", "splitFactor": 2.0, "dividendFactor": 0.5,
                                "knownAt": "2026-12-02T00:00:00Z"}]
    a1 = adjust_close_pit(dates, raw, past_only, session_date_iso="2026-12-01",
                          cutoff_ms=1796108400000, adjustment="split_dividend")
    a2 = adjust_close_pit(dates, raw, with_future, session_date_iso="2026-12-01",
                          cutoff_ms=1796108400000, adjustment="split_dividend")
    assert np.array_equal(a1, a2)
    assert a1[0] == pytest.approx(9.8)
    assert a1[1] == pytest.approx(10.2)
    assert a1[2] == pytest.approx(10.5)


# ── G08: Coverage anomalies, 499/500 unknown gap blocking, explainable exclusions ──────────────────────────────────

def test_g08_499_of_500_unknown_gap_must_block(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        days = _trading_days(date(2025, 1, 2), 270)
        d_idx = 265
        session_day = date.fromisoformat(days[d_idx])

        # Case A: 499/500 with explicit not_fetched gap (mirrors real 2026-12-11 301611.SZ!)
        b_gap = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5, not_fetched_gap_on_session={499})
        r_gap = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_gap)
        assert r_gap["status"] == "blocked"
        assert r_gap["published"] is False
        assert r_gap["snapshotId"] is None
        assert r_gap["jobState"] == JobState.BLOCKED.value
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in r_gap["blockingCodes"]
        assert ReasonCode.SIGNAL_STALE.value in r_gap["blockingCodes"]
        assert r_gap["dataQuality"]["unknownMissingCount"] == 1
        assert r_gap["dataQuality"]["validInputCount"] == 499
        assert store.query_history(ws, channel=Channel.WATCH.value) == []
        attempts = store.list_slot_attempts(ws, r_gap["slotId"])
        assert len(attempts) == 1 and attempts[0]["job_state"] == JobState.BLOCKED.value

        # Case B: missing bar with NO gaps reported and untrusted suspension claim -> MUST still block!
        b_missing = _synthetic_bundle(
            days, d_idx, n_stocks=50, seed=5, missing_on_session={0},
            suspended_evidence={0: {"suspended": True, "evidence": {"source": "untrusted_guess",
                                                                    "from": days[d_idx], "to": days[d_idx],
                                                                    "receipt": "fake"}}},
        )
        verdict = evaluate_watch_readiness(b_missing, _test_recipe(50))
        assert verdict.ready is False
        assert verdict.unknown_missing_count == 1
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in verdict.blocking_codes
    finally:
        store.close()


def test_g08_explainable_exclusions_suspended_new_listing_warmup_and_market_failures(tmp_path):
    days = _trading_days(date(2025, 1, 2), 275)
    d_idx = 270
    day_iso = days[d_idx]
    recipe_30 = _test_recipe(30)
    recipe_25 = _test_recipe(25)

    # Stock 0: trusted confirmed suspension
    # Stock 1: new listing (< 60 trading days)
    # Stock 2: listed > 60d but < 251d warm-up
    bundle = _synthetic_bundle(
        days, d_idx, n_stocks=30, seed=31,
        missing_on_session={0},
        listed_offsets={1: d_idx - 25, 2: d_idx - 120},
        suspended_evidence={0: {"suspended": True, "evidence": {
            "source": "exchange_official_halt", "from": day_iso, "to": day_iso, "receipt": "SSE-2026-001",
        }}},
    )
    # Default (production) trusted sources is empty -> stock 0 blocks until P3 is approved
    verdict_default = evaluate_watch_readiness(bundle, recipe_30)
    assert verdict_default.ready is False
    assert verdict_default.unknown_missing_count == 1

    # With explicit trusted suspension source -> all 3 exclusions are explainable and computation succeeds!
    trusted = frozenset({"exchange_official_halt"})
    comp = compute_daily_watch(bundle, recipe_30, trusted_suspension_sources=trusted)
    assert comp.outcome is Outcome.SELECTED
    assert comp.universe_count == 30
    assert comp.ranked_count == 27
    assert comp.excluded_count == 3
    excl_by_sym = {e["symbol"]: e for e in comp.exclusions}
    assert excl_by_sym["600000.SH"]["coverageClass"] == "confirmed_suspended"
    assert excl_by_sym["600001.SH"]["exclusionCode"] == "new_listing_under_60d"
    assert excl_by_sym["600002.SH"]["exclusionCode"] == "insufficient_window_under_251d"

    # Market download partial failure affecting universe blocks; unrelated failure passes
    b_dl_bad = _synthetic_bundle(
        days, d_idx, n_stocks=25, seed=31,
        downloads=({"jobId": "job-1", "market": "CN", "state": "completed",
                    "failures": [{"instrumentId": "vi2_syn_0003", "code": "timeout"}]},),
    )
    v_bad = evaluate_watch_readiness(b_dl_bad, recipe_25)
    assert v_bad.ready is False
    assert ReasonCode.MARKET_INCOMPLETE.value in v_bad.blocking_codes

    b_dl_unrelated = _synthetic_bundle(
        days, d_idx, n_stocks=25, seed=31,
        downloads=({"jobId": "job-2", "market": "CN", "state": "completed",
                    "failures": [{"instrumentId": "vi2_other_9999", "code": "timeout"}],
                    "failureCounts": {"timeout": 1}},),
    )
    assert evaluate_watch_readiness(b_dl_unrelated, recipe_25).ready is True

    # Unmapped constituent & non-trading day & unknown calendar all block
    assert evaluate_watch_readiness(_synthetic_bundle(days, d_idx, n_stocks=25, unmapped_members=1),
                                    recipe_25).ready is False
    b_cal = _synthetic_bundle(days, d_idx, n_stocks=25, calendar_evidence="unknown")
    v_cal = evaluate_watch_readiness(b_cal, recipe_25)
    assert v_cal.ready is False
    assert ReasonCode.CALENDAR_UNKNOWN.value in v_cal.blocking_codes


# ── G10: First observation, normal empty list, data failure does NOT cause false exits, idempotency ────────────────

def test_g10_empty_list_vs_data_failure_and_no_false_exits_across_gap(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_30 = _test_recipe(30)
    recipe_10 = _test_recipe(10)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d1, d2, d3 = 265, 266, 267

        # Day 1: valid watch list (first observation)
        r1 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=date.fromisoformat(days[d1]), recipe=recipe_30,
                           bundle=_synthetic_bundle(days, d1, n_stocks=30, seed=41))
        assert r1["status"] == "published"
        assert r1["payload"]["outcome"] == Outcome.SELECTED.value
        assert r1["payload"]["diff"]["first"] is True
        assert r1["payload"]["diff"]["entered"] == []
        assert r1["payload"]["diff"]["exited"] == []

        # Day 2: data failure (1 missing bar) -> blocked, NO snapshot written, NO false exits!
        r2 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=date.fromisoformat(days[d2]), recipe=recipe_30,
                           bundle=_synthetic_bundle(days, d2, n_stocks=30, seed=41, not_fetched_gap_on_session={5}))
        assert r2["status"] == "blocked"
        assert r2["published"] is False
        assert r2["falseExitsReported"] is False
        assert r2["lastValidSnapshot"]["snapshotId"] == r1["snapshotId"]
        assert r2["lastValidSnapshot"]["sessionDate"] == days[d1]
        assert len(store.query_history(ws, channel=Channel.WATCH.value)) == 1

        # Day 3: data recovers -> compares against Day 1 with historyGap=True and gapTradingDays=[Day 2]!
        r3 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=date.fromisoformat(days[d3]), recipe=recipe_30,
                           bundle=_synthetic_bundle(days, d3, n_stocks=30, seed=41))
        assert r3["status"] == "published"
        assert r3["payload"]["diff"]["first"] is False
        assert r3["payload"]["diff"]["previousSnapshotId"] == r1["snapshotId"]
        assert r3["payload"]["diff"]["previousSessionDate"] == days[d1]
        assert r3["payload"]["diff"]["historyGap"] is True
        assert r3["payload"]["diff"]["gapTradingDays"] == [days[d2]]
        assert r3["payload"]["diff"]["comparisonState"] == "compared_across_gap"

        # Normal empty watch list (every constituent is a new listing < 60d -> proven empty, NOT failure!)
        d4 = 268
        b_empty = _synthetic_bundle(days, d4, n_stocks=30, seed=41,
                                    listed_offsets={i: d4 - 20 for i in range(30)})
        r4 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=date.fromisoformat(days[d4]), recipe=recipe_30,
                           bundle=b_empty)
        assert r4["status"] == "published"
        assert r4["payload"]["outcome"] == Outcome.EMPTY.value
        assert r4["payload"]["targets"] == []
        assert r4["payload"]["rankedCount"] == 0
        assert r4["payload"]["excludedCount"] == 30
        assert r4["payload"]["diff"]["comparisonState"] == "empty_list"

        # Also verify standalone 10-stock explicit test recipe produces proven empty list cleanly
        b_empty_10 = _synthetic_bundle(days, d4, n_stocks=10, seed=41,
                                       listed_offsets={i: d4 - 20 for i in range(10)})
        comp_empty_10 = compute_daily_watch(b_empty_10, recipe_10)
        assert comp_empty_10.outcome is Outcome.EMPTY and comp_empty_10.excluded_count == 10

        # Verify Markdown renders all 3 states cleanly without error
        md_pub = render_watch_markdown(r3)
        md_blk = render_watch_markdown(r2)
        md_emp = render_watch_markdown(r4)
        assert "replay" in md_pub and "不虚构交易仓位" in md_pub and days[d2] in md_pub
        assert "数据门禁阻断" in md_blk and "不误报整榜退出" in md_blk
        assert "正常空榜" in md_emp
    finally:
        store.close()


def test_g10_repeat_determinism_and_non_interference_with_decision_simulation(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path, include_decision=True)
    recipe_30 = _test_recipe(30)
    try:
        days = _trading_days(date(2025, 1, 2), 270)
        d_idx = 265
        session_day = date.fromisoformat(days[d_idx])

        # Pre-seed an existing monthly decision snapshot on the EXACT same date & binding!
        dec_slot = store.ensure_slot(ws, bid, 1, "CN", session_day, Channel.DECISION, Mode.REPLAY)
        dec_lease = store.acquire_lease(ws, dec_slot, "history-replay", 60_000, explicit_validation=True)
        dec_key = "decision-req-key-1"
        dec_att = store.record_attempt(ws, dec_slot, dec_key)["attemptId"]
        store.update_attempt(ws, dec_att, job_state=JobState.CHECKING)
        store.update_attempt(ws, dec_att, job_state=JobState.RUNNING)
        store.update_attempt(ws, dec_att, job_state=JobState.VALIDATING)
        dec_manifest, _ = store.save_manifest(ws, dec_slot, dec_key, {"kind": "decision-test"})
        dec_targets = [{"instrumentId": f"vi2_dec_{i:02d}", "rank": i + 1, "score": -2.0 + i * 0.05,
                        "weight": 0.0475, "direction": "long", "reasonCodes": []} for i in range(20)]
        dec_payload = {
            "schemaVersion": 2, "bindingId": bid, "bindingRevision": 1, "market": "CN",
            "sessionDate": session_day.isoformat(), "channel": Channel.DECISION.value,
            "mode": Mode.REPLAY.value, "outcome": Outcome.DECIDED.value,
            "validity": Validity.HISTORICAL.value, "publication": Publication.RESEARCH_ONLY.value,
            "decisionId": "dec-1", "decisionAt": f"{session_day.isoformat()}T15:00:00+08:00",
            "targetCashWeight": 0.05, "targets": dec_targets, "events": [],
        }
        dec_snap_id = store.publish_snapshot(ws, dec_slot, dec_lease.token, dec_att, dec_key,
                                             dec_payload, manifest_id=dec_manifest,
                                             notify=False, explicit_validation=True)
        store.release_lease(ws, dec_slot, dec_lease.token)
        dec_before = store.get_snapshot(ws, dec_snap_id)

        # Now run watch twice with identical inputs
        b = _synthetic_bundle(days, d_idx, n_stocks=30, seed=55)
        w1 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=session_day, recipe=recipe_30, bundle=b,
                           observed_at="2026-12-13T10:00:00Z")
        w2 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                           session_date=session_day, recipe=recipe_30, bundle=b,
                           observed_at="2026-12-13T11:00:00Z")
        assert w1["snapshotId"] == w2["snapshotId"]
        assert w1["reused"] is False and w2["reused"] is True
        assert w1["resultDigest"] == w2["resultDigest"]

        # Verify existing decision snapshot is 100% untouched and watch_detail refuses decision snapshot
        dec_after = store.get_snapshot(ws, dec_snap_id)
        assert dec_after == dec_before
        assert json.dumps(dec_after["payload"], sort_keys=True) == json.dumps(dec_before["payload"], sort_keys=True)
        with pytest.raises(DomainError) as exc:
            watch_detail(store, ws, dec_snap_id)
        assert exc.value.code == "invalid_channel"
        # Cross-workspace isolation
        with pytest.raises(DomainError) as exc2:
            watch_detail(store, "other-ws", w1["snapshotId"])
        assert exc2.value.code == "not_found"
        assert store.pending_outbox(ws) == []
    finally:
        store.close()


def test_compare_watch_snapshots_refuses_cross_mode_or_recipe_mismatch():
    base = {
        "workspaceId": "ws", "bindingId": "b", "bindingRevision": 1, "market": "CN",
        "channel": "watch", "mode": "replay", "validity": "historical", "outcome": "selected",
        "recipeId": "lowvol-daily-v1", "recipeDigest": "aaa", "targets": [],
    }
    other_recipe = {**base, "recipeDigest": "bbb"}
    with pytest.raises(DomainError) as exc:
        compare_watch_snapshots(base, other_recipe)
    assert exc.value.code == "comparison_mismatch"

    other_mode = {**base, "mode": "forward", "validity": "current"}
    with pytest.raises(DomainError) as exc2:
        compare_watch_snapshots(base, other_mode)
    assert exc2.value.code == "comparison_mismatch"


# ── M3-A.1 targeted regression tests: P0-1 universe completeness, P0-2 historical window, P1-3 factor evidence ────

def test_m3a1_p0_universe_completeness_blocks_missing_or_future_known_at_and_preserves_valid(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d_prev, d_idx = 264, 265
        prev_day = date.fromisoformat(days[d_prev])
        session_day = date.fromisoformat(days[d_idx])

        # Seed a valid prior day snapshot so we can prove blocked runs do NOT pollute it or emit false exits
        b_prev = _synthetic_bundle(days, d_prev, n_stocks=500, seed=5)
        r_prev = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                               session_date=prev_day, recipe_id="lowvol-daily-v1", bundle=b_prev)
        assert r_prev["status"] == "published"
        prev_snap_before = store.get_snapshot(ws, r_prev["snapshotId"])

        base_500 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)

        # Counterexample 1A: drop last member, declare members_meta total=500 -> MUST BLOCK
        b_1a = dataclasses.replace(
            base_500,
            members=base_500.members[:-1],
            members_meta={**base_500.members_meta, "total": 500},
        )
        r_1a = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                             session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_1a)
        assert r_1a["status"] == "blocked"
        assert r_1a["published"] is False
        assert r_1a["snapshotId"] is None
        assert r_1a["falseExitsReported"] is False
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in r_1a["blockingCodes"]
        assert r_1a["dataQuality"]["expectedConstituentCount"] == 500
        assert r_1a["dataQuality"]["receivedMemberCount"] == 499
        assert r_1a["dataQuality"]["activeConstituentCount"] == 499
        assert r_1a["dataQuality"]["mappedConstituentCount"] == 499
        assert r_1a["lastValidSnapshot"]["snapshotId"] == r_prev["snapshotId"]

        # Counterexample 1B: set one active member's knownAt to the future -> MUST BLOCK
        m_future = list(base_500.members)
        m_future[-1] = {**m_future[-1], "knownAt": "2099-01-01T00:00:00Z"}
        b_1b = dataclasses.replace(base_500, members=tuple(m_future))
        r_1b = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                             session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_1b)
        assert r_1b["status"] == "blocked"
        assert r_1b["published"] is False
        assert r_1b["snapshotId"] is None
        assert r_1b["falseExitsReported"] is False
        assert r_1b["dataQuality"]["futureKnownAtMemberCount"] == 1

        # Pagination truncation, revision=0, problem, and recipe-level expected_constituent_count all block
        for bad_meta in (
            {**base_500.members_meta, "truncated": True},
            {**base_500.members_meta, "paginationError": "total_changed_across_pages"},
            {**base_500.members_meta, "revision": 0},
            {**base_500.members_meta, "problem": "not_fetched"},
            {**base_500.members_meta, "metaPresent": False},
        ):
            v = evaluate_watch_readiness(dataclasses.replace(base_500, members_meta=bad_meta), LOWVOL_DAILY_V1)
            assert v.ready is False
            assert ReasonCode.COVERAGE_UNEXPLAINED.value in v.blocking_codes

        strict_500_recipe = dataclasses.replace(LOWVOL_DAILY_V1, expected_constituent_count=500)
        b_499_no_total = dataclasses.replace(base_500, members=base_500.members[:-1])
        v_recipe = evaluate_watch_readiness(b_499_no_total, strict_500_recipe)
        assert v_recipe.ready is False
        assert v_recipe.data_quality["expectedConstituentCount"] == 500
        assert v_recipe.data_quality["activeConstituentCount"] == 499

        # Previous valid snapshot is completely untouched and no snapshot was written for session_day
        assert len(store.query_history(ws, channel=Channel.WATCH.value)) == 1
        assert store.get_snapshot(ws, r_prev["snapshotId"]) == prev_snap_before

        # Positive: purely future member addition (start > D, knownAt > cutoff_D) does NOT block historical D (G07)
        recipe_25 = _test_recipe(25)
        b_small = _synthetic_bundle(days, d_idx, n_stocks=25, seed=5)
        future_member = {
            "indexId": "vi2_idx_000905", "instrumentId": "vi2_future_9999",
            "code": "609999.SH", "symbol": "609999.SH", "name": "未来成分",
            "start": days[d_idx + 1], "end": None, "knownAt": f"{days[d_idx + 1]}T00:00:00Z",
        }
        v_future_add = evaluate_watch_readiness(
            dataclasses.replace(b_small, members=b_small.members + (future_member,)),
            recipe_25,
        )
        assert v_future_add.ready is True
        assert v_future_add.universe_count == 25
    finally:
        store.close()


def test_m3a1_p0_historical_price_window_validation_and_future_invariance(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_25 = _test_recipe(25)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d_prev, d_idx = 264, 265
        prev_day = date.fromisoformat(days[d_prev])
        session_day = date.fromisoformat(days[d_idx])

        r_prev = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                               session_date=prev_day, recipe_id="lowvol-daily-v1",
                               bundle=_synthetic_bundle(days, d_prev, n_stocks=500, seed=5))
        assert r_prev["status"] == "published"
        prev_snap_before = store.get_snapshot(ws, r_prev["snapshotId"])

        base_500 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)

        # Counterexample 2: vi2_syn_0000 bars.close[-4] = -1 -> MUST BLOCK
        bars_neg = {k: dict(v) for k, v in base_500.bars.items()}
        c0 = list(bars_neg["vi2_syn_0000"]["close"])
        c0[-4] = -1.0
        bars_neg["vi2_syn_0000"]["close"] = c0
        r_neg = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=session_day, recipe_id="lowvol-daily-v1",
                              bundle=dataclasses.replace(base_500, bars=bars_neg))
        assert r_neg["status"] == "blocked"
        assert r_neg["published"] is False
        assert r_neg["snapshotId"] is None
        assert r_neg["falseExitsReported"] is False
        assert r_neg["dataQuality"]["invalidCount"] == 1
        assert r_neg["exclusions"][0]["exclusionCode"] == "invalid_historical_close"
        assert r_neg["lastValidSnapshot"]["snapshotId"] == r_prev["snapshotId"]

        # Other corrupt historical values: 0, NaN, Inf, negative volume, conflicting duplicate date, invalid factor
        b_small = _synthetic_bundle(days, d_idx, n_stocks=25, seed=5)
        for bad_close in (0.0, float("nan"), float("inf"), float("-inf"), None):
            bars_bad = {k: dict(v) for k, v in b_small.bars.items()}
            cs = list(bars_bad["vi2_syn_0000"]["close"])
            cs[-10] = bad_close
            bars_bad["vi2_syn_0000"]["close"] = cs
            v = evaluate_watch_readiness(dataclasses.replace(b_small, bars=bars_bad), recipe_25)
            assert v.ready is False and v.invalid_count == 1

        bars_neg_vol = {k: dict(v) for k, v in b_small.bars.items()}
        vs = list(bars_neg_vol["vi2_syn_0000"]["volume"])
        vs[-5] = -10.0
        bars_neg_vol["vi2_syn_0000"]["volume"] = vs
        v_vol = evaluate_watch_readiness(dataclasses.replace(b_small, bars=bars_neg_vol), recipe_25)
        assert v_vol.ready is False and v_vol.invalid_count == 1

        bars_dup = {k: dict(v) for k, v in b_small.bars.items()}
        bars_dup["vi2_syn_0000"]["dates"] = list(bars_dup["vi2_syn_0000"]["dates"]) + [days[d_idx - 3]]
        bars_dup["vi2_syn_0000"]["close"] = list(bars_dup["vi2_syn_0000"]["close"]) + [999.99]
        bars_dup["vi2_syn_0000"]["volume"] = list(bars_dup["vi2_syn_0000"]["volume"]) + [100_000.0]
        v_dup = evaluate_watch_readiness(dataclasses.replace(b_small, bars=bars_dup), recipe_25)
        assert v_dup.ready is False and v_dup.invalid_count == 1
        assert any(r.exclusion_code == "duplicate_conflicting_bar_date" for r in v_dup.records)

        # Invalid historical adjustment factor blocks cleanly (no unhandled exception)
        b_bad_fac = _synthetic_bundle(
            days, d_idx, n_stocks=25, seed=5,
            factors_override={0: [{"exDate": days[d_idx - 10], "splitFactor": 0.0, "dividendFactor": 1.0,
                                   "knownAt": f"{days[d_idx - 10]}T00:00:00Z"}]},
        )
        v_fac = evaluate_watch_readiness(b_bad_fac, recipe_25)
        assert v_fac.ready is False and v_fac.invalid_count == 1

        # Store still has only prev_day snapshot, untouched
        assert len(store.query_history(ws, channel=Channel.WATCH.value)) == 1
        assert store.get_snapshot(ws, r_prev["snapshotId"]) == prev_snap_before

        # Positive 1: Future corrupt bar (D+1 close=-1, NaN, duplicate) & future invalid factor do NOT block D!
        b_clean = _synthetic_bundle(days, d_idx, n_stocks=25, seed=5)
        b_future_corrupt = _synthetic_bundle(days, d_idx, n_stocks=25, seed=5, extra_future_days=2)
        bars_fc = {k: dict(v) for k, v in b_future_corrupt.bars.items()}
        bars_fc["vi2_syn_0000"]["close"] = list(bars_fc["vi2_syn_0000"]["close"])
        bars_fc["vi2_syn_0000"]["close"][-1] = -1.0
        bars_fc["vi2_syn_0000"]["close"][-2] = float("nan")
        fac_fc = {k: dict(v) for k, v in b_future_corrupt.factors.items()}
        fac_fc["vi2_syn_0000"]["rows"] = [{"exDate": days[d_idx + 1], "splitFactor": -1.0, "dividendFactor": 0.0,
                                           "knownAt": f"{days[d_idx + 1]}T00:00:00Z"}]
        comp_clean = compute_daily_watch(b_clean, recipe_25)
        comp_fc = compute_daily_watch(
            dataclasses.replace(b_future_corrupt, bars=bars_fc, factors=fac_fc), recipe_25,
        )
        assert comp_fc.ranking == comp_clean.ranking

        # Positive 2: Legitimate absent historical trading days (no not_fetched gap) still pass
        bars_absent = {k: dict(v) for k, v in b_clean.bars.items()}
        del bars_absent["vi2_syn_0000"]["dates"][-15:-10]
        del bars_absent["vi2_syn_0000"]["close"][-15:-10]
        del bars_absent["vi2_syn_0000"]["volume"][-15:-10]
        comp_absent = compute_daily_watch(dataclasses.replace(b_clean, bars=bars_absent), recipe_25)
        assert comp_absent.outcome is Outcome.SELECTED and comp_absent.ranked_count == 25
    finally:
        store.close()


def test_m3a1_p1_adjustment_factor_evidence_and_raw_recipe_exemption(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_25 = _test_recipe(25)
    try:
        days = _trading_days(date(2025, 1, 2), 270)
        d_prev, d_idx = 264, 265
        prev_day = date.fromisoformat(days[d_prev])
        session_day = date.fromisoformat(days[d_idx])

        r_prev = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                               session_date=prev_day, recipe_id="lowvol-daily-v1",
                               bundle=_synthetic_bundle(days, d_prev, n_stocks=500, seed=5))
        assert r_prev["status"] == "published"
        prev_snap_before = store.get_snapshot(ws, r_prev["snapshotId"])

        base_500 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)

        # Counterexample 3: factors = {"rows": [], "problem": "not_fetched", "revision": 0} -> MUST BLOCK
        fac_bad = {k: dict(v) for k, v in base_500.factors.items()}
        fac_bad["vi2_syn_0000"] = {"rows": [], "problem": "not_fetched", "revision": 0}
        r_fac = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=session_day, recipe_id="lowvol-daily-v1",
                              bundle=dataclasses.replace(base_500, factors=fac_bad))
        assert r_fac["status"] == "blocked"
        assert r_fac["published"] is False
        assert r_fac["snapshotId"] is None
        assert r_fac["falseExitsReported"] is False
        assert r_fac["dataQuality"]["unknownMissingCount"] == 1
        assert r_fac["exclusions"][0]["exclusionCode"] == "factors_error"
        assert r_fac["lastValidSnapshot"]["snapshotId"] == r_prev["snapshotId"]

        # Unfetched without problem, empty spans, short coverage, missing meta, total mismatch all block
        b_small = _synthetic_bundle(days, d_idx, n_stocks=25, seed=5)
        for bad_doc, expected_code in (
            ({"rows": [], "revision": 0, "source": None}, "factors_unverified"),
            ({"rows": [], "revision": 1, "source": None, "start": None, "end": None, "metaPresent": True},
             "factors_coverage_unknown"),
            ({"rows": [], "revision": 1, "source": {"sourceId": "baostock"}, "start": days[0],
              "end": days[d_idx - 1], "metaPresent": True}, "factors_coverage_incomplete"),
            ({"rows": [], "revision": 1, "source": {"sourceId": "baostock"}, "start": days[10],
              "end": days[d_idx], "metaPresent": True}, "factors_coverage_incomplete"),
            ({"rows": [], "revision": 1, "source": None, "metaPresent": False}, "factors_coverage_unknown"),
            ({"rows": [], "revision": 1, "source": {"sourceId": "baostock"}, "total": 2}, "factors_total_mismatch"),
        ):
            fac_map = {k: dict(v) for k, v in b_small.factors.items()}
            fac_map["vi2_syn_0000"] = bad_doc
            v = evaluate_watch_readiness(dataclasses.replace(b_small, factors=fac_map), recipe_25)
            assert v.ready is False
            assert any(r.exclusion_code == expected_code for r in v.records), (bad_doc, v.records)

        assert len(store.query_history(ws, channel=Channel.WATCH.value)) == 1
        assert store.get_snapshot(ws, r_prev["snapshotId"]) == prev_snap_before

        # Positive 1: Legitimate no-corporate-actions stock with proven coverage & source passes even if revision=0
        fac_legit_empty = {k: dict(v) for k, v in b_small.factors.items()}
        fac_legit_empty["vi2_syn_0000"] = {
            "rows": [], "revision": 0, "source": {"sourceId": "baostock"}, "problem": None,
            "start": "2020-01-01T00:00:00Z", "end": f"{days[d_idx]}T16:00:00Z",
            "total": 0, "truncated": False, "paginationError": None, "metaPresent": True,
        }
        v_legit = evaluate_watch_readiness(dataclasses.replace(b_small, factors=fac_legit_empty), recipe_25)
        assert v_legit.ready is True

        # Positive 2: Raw-price recipe is NOT blocked by missing/not_fetched factors
        raw_recipe = _test_recipe(25, recipe_id="test-lowvol-raw-25", adjustment="raw")
        fac_raw_missing = {k: dict(v) for k, v in b_small.factors.items()}
        fac_raw_missing["vi2_syn_0000"] = {"rows": [], "problem": "not_fetched", "revision": 0}
        v_raw = evaluate_watch_readiness(dataclasses.replace(b_small, factors=fac_raw_missing), raw_recipe)
        assert v_raw.ready is True
    finally:
        store.close()


# ── M3-A.2 targeted regression tests: P0 filtered-total bypass, P1 invalid factor date/knownAt, P1 future close ───

def test_m3a2_p0_total_not_expected_proof_and_cardinality_matrix(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d_prev, d_idx, d_adj = 264, 265, 266
        prev_day = date.fromisoformat(days[d_prev])
        session_day = date.fromisoformat(days[d_idx])
        adj_day = date.fromisoformat(days[d_adj])

        # 1) Market `total` alone is NEVER sufficient proof of expected index size (must block when neither recipe nor
        #    independent `expectedCount` is configured)
        unspecified_recipe = _test_recipe(None)
        b_499_only_total = _synthetic_bundle(days, d_idx, n_stocks=499, seed=5)
        b_499_only_total = dataclasses.replace(
            b_499_only_total, members_meta={**b_499_only_total.members_meta, "total": 499},
        )
        v_no_proof = evaluate_watch_readiness(b_499_only_total, unspecified_recipe)
        assert v_no_proof.ready is False
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in v_no_proof.blocking_codes
        assert v_no_proof.data_quality["expectedConstituentCount"] is None
        assert v_no_proof.data_quality["declaredMemberTotal"] == 499
        assert v_no_proof.data_quality["receivedMemberCount"] == 499
        assert v_no_proof.data_quality["activeConstituentCount"] == 499

        # Explicit test recipe cannot masquerade as formal recipe_id="lowvol-daily-v1"
        with pytest.raises(DomainError) as mismatch_exc:
            run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                          session_date=session_day, recipe_id="lowvol-daily-v1",
                          recipe=_test_recipe(30), bundle=b_499_only_total)
        assert mismatch_exc.value.code == "recipe_mismatch"

        # 2) Not globally hardcoded to 500: independent `expectedCount` proof on a 25-stock index passes!
        b_25_proof = _synthetic_bundle(days, d_idx, n_stocks=25, seed=5)
        b_25_proof = dataclasses.replace(
            b_25_proof, members_meta={**b_25_proof.members_meta, "total": 25, "expectedCount": 25},
        )
        v_25_proof = evaluate_watch_readiness(b_25_proof, unspecified_recipe)
        assert v_25_proof.ready is True
        assert v_25_proof.data_quality["expectedConstituentCount"] == 25
        assert v_25_proof.data_quality["declaredMemberTotal"] == 25

        # 3) Conflicting recipe expected count (500) vs market expectedCount (499) blocks
        b_500 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)
        v_conflict = evaluate_watch_readiness(
            dataclasses.replace(b_500, members_meta={**b_500.members_meta, "total": 500, "expectedCount": 499}),
            LOWVOL_DAILY_V1,
        )
        assert v_conflict.ready is False
        assert ReasonCode.COVERAGE_UNEXPLAINED.value in v_conflict.blocking_codes

        # 4) Normal 500 on formal LOWVOL_DAILY_V1 (seed prior day snapshot) -> PUBLISHED
        r_prev = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=prev_day, recipe_id="lowvol-daily-v1",
            bundle=dataclasses.replace(
                _synthetic_bundle(days, d_prev, n_stocks=500, seed=5),
                members_meta={"revision": 10, "unmapped": 0, "problem": None, "total": 500},
            ),
        )
        assert r_prev["status"] == "published"
        assert r_prev["payload"]["dataQuality"]["expectedConstituentCount"] == 500
        assert r_prev["payload"]["dataQuality"]["declaredMemberTotal"] == 500
        assert r_prev["payload"]["dataQuality"]["activeConstituentCount"] == 500
        prev_snap_before = store.get_snapshot(ws, r_prev["snapshotId"])

        # 5) 499/500 (received 499, declared total 500) -> BLOCKED
        b_499_500 = dataclasses.replace(
            b_500, members=b_500.members[:-1],
            members_meta={**b_500.members_meta, "total": 500},
        )
        r_499_500 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                  session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_499_500)
        assert r_499_500["status"] == "blocked"
        assert r_499_500["published"] is False and r_499_500["snapshotId"] is None
        assert r_499_500["falseExitsReported"] is False
        assert r_499_500["dataQuality"]["expectedConstituentCount"] == 500
        assert r_499_500["dataQuality"]["declaredMemberTotal"] == 500
        assert r_499_500["dataQuality"]["receivedMemberCount"] == 499
        assert r_499_500["dataQuality"]["activeConstituentCount"] == 499

        # 6) 499/499 (filtered total bypass: Market filtered 1 knownAt>asOf member -> received=499, total=499) -> BLOCKED!
        b_499_499 = dataclasses.replace(
            b_500, members=b_500.members[:-1],
            members_meta={**b_500.members_meta, "total": 499},
        )
        r_499_499 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                  session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_499_499)
        assert r_499_499["status"] == "blocked"
        assert r_499_499["published"] is False and r_499_499["snapshotId"] is None
        assert r_499_499["falseExitsReported"] is False
        assert r_499_499["evidenceStatus"] == "blocked"
        assert r_499_499["dataQuality"]["status"] == "blocked"
        assert r_499_499["dataQuality"]["expectedConstituentCount"] == 500
        assert r_499_499["dataQuality"]["declaredMemberTotal"] == 499
        assert r_499_499["dataQuality"]["receivedMemberCount"] == 499
        assert r_499_499["dataQuality"]["activeConstituentCount"] == 499
        assert r_499_499["lastValidSnapshot"]["snapshotId"] == r_prev["snapshotId"]

        # 7) 501/501 (received 501 active members, total=501) -> BLOCKED!
        b_501 = _synthetic_bundle(days, d_idx, n_stocks=501, seed=5)
        b_501 = dataclasses.replace(b_501, members_meta={**b_501.members_meta, "total": 501})
        r_501 = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_501)
        assert r_501["status"] == "blocked"
        assert r_501["published"] is False and r_501["snapshotId"] is None
        assert r_501["falseExitsReported"] is False
        assert r_501["dataQuality"]["expectedConstituentCount"] == 500
        assert r_501["dataQuality"]["declaredMemberTotal"] == 501
        assert r_501["dataQuality"]["receivedMemberCount"] == 501
        assert r_501["dataQuality"]["activeConstituentCount"] == 501

        # Prior snapshot untouched, zero snapshots written for blocked session_day
        assert len(store.query_history(ws, channel=Channel.WATCH.value)) == 1
        assert store.get_snapshot(ws, r_prev["snapshotId"]) == prev_snap_before

        # 8) Legitimate constituent adjustment day (50 removed, 50 added -> still 500/500) -> PUBLISHED!
        adj_indices = list(range(50, 550))
        b_adj = _synthetic_bundle(days, d_adj, n_stocks=550, seed=5, member_indices=adj_indices)
        b_adj = dataclasses.replace(b_adj, members_meta={**b_adj.members_meta, "total": 500})
        r_adj = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                              session_date=adj_day, recipe_id="lowvol-daily-v1", bundle=b_adj)
        assert r_adj["status"] == "published"
        assert r_adj["payload"]["universeCount"] == 500
        assert r_adj["payload"]["rankedCount"] == 500
        assert r_adj["payload"]["dataQuality"]["expectedConstituentCount"] == 500
    finally:
        store.close()


def test_m3a2_p1_invalid_factor_date_and_known_at_blocked_without_exception(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d_prev, d_idx = 264, 265
        prev_day = date.fromisoformat(days[d_prev])
        session_day = date.fromisoformat(days[d_idx])

        r_prev = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                               session_date=prev_day, recipe_id="lowvol-daily-v1",
                               bundle=_synthetic_bundle(days, d_prev, n_stocks=500, seed=5))
        assert r_prev["status"] == "published"
        prev_snap_before = store.get_snapshot(ws, r_prev["snapshotId"])

        base_500 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)
        comp_base = compute_daily_watch(base_500, LOWVOL_DAILY_V1)
        assert comp_base.top_list[0]["symbol"] == "600452.SH"

        # Exact counterexample: nonexistent exDate "2025-11-35" must BLOCK (never shift top1 to 600400.SH!)
        for bad_ex_row in (
            {"exDate": "2025-11-35", "knownAt": "2025-11-01T00:00:00Z", "splitFactor": 5},
            {"exDate": "2025-02-29", "knownAt": "2025-02-01T00:00:00Z", "splitFactor": 2},
            {"exDate": "2025-11-01garbage", "knownAt": "2025-11-01T00:00:00Z", "splitFactor": 2},
            {"exDate": "", "knownAt": "2025-11-01T00:00:00Z", "splitFactor": 2},
            {"exDate": None, "knownAt": "2025-11-01T00:00:00Z", "splitFactor": 2},
        ):
            fac_bad = {k: dict(v) for k, v in base_500.factors.items()}
            fac_bad["vi2_syn_0000"] = {"rows": [bad_ex_row], "revision": 2, "source": None}
            res = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                session_date=session_day, recipe_id="lowvol-daily-v1",
                                bundle=dataclasses.replace(base_500, factors=fac_bad))
            assert res["status"] == "blocked"
            assert res["published"] is False and res["snapshotId"] is None
            assert res["falseExitsReported"] is False
            assert res["dataQuality"]["invalidCount"] == 1
            assert res["exclusions"][0]["exclusionCode"] == "invalid_factor_date"
            assert res["lastValidSnapshot"]["snapshotId"] == r_prev["snapshotId"]

        # Invalid knownAt ("BAD", "", naive, invalid date) must BLOCK cleanly with NO unhandled ValueError!
        for bad_known_row in (
            {"exDate": "2025-11-01", "knownAt": "BAD", "splitFactor": 5},
            {"exDate": "2025-11-01", "knownAt": "", "splitFactor": 5},
            {"exDate": "2025-11-01", "knownAt": "2025-11-01T00:00:00", "splitFactor": 5},
            {"exDate": "2025-11-01", "knownAt": "2025-11-35T00:00:00Z", "splitFactor": 5},
            {"exDate": days[d_idx + 1], "knownAt": "BAD", "splitFactor": 5},
        ):
            fac_bad = {k: dict(v) for k, v in base_500.factors.items()}
            fac_bad["vi2_syn_0000"] = {"rows": [bad_known_row], "revision": 2, "source": None}
            res = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                session_date=session_day, recipe_id="lowvol-daily-v1",
                                bundle=dataclasses.replace(base_500, factors=fac_bad))
            assert res["status"] == "blocked"
            assert res["published"] is False and res["snapshotId"] is None
            assert res["falseExitsReported"] is False
            assert res["dataQuality"]["invalidCount"] == 1
            assert res["exclusions"][0]["exclusionCode"] == "invalid_factor_known_at"

        # Prior snapshot untouched, zero snapshots published on session_day
        assert len(store.query_history(ws, channel=Channel.WATCH.value)) == 1
        assert store.get_snapshot(ws, r_prev["snapshotId"]) == prev_snap_before

        # Positive: valid future events (exDate > D OR knownAt > cutoff_D) do NOT affect historical D (G07)!
        r_clean = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                session_date=session_day, recipe_id="lowvol-daily-v1", bundle=base_500)
        assert r_clean["status"] == "published"
        assert r_clean["payload"]["targets"][0]["symbol"] == "600452.SH"

        fac_future_valid = {k: dict(v) for k, v in base_500.factors.items()}
        fac_future_valid["vi2_syn_0000"] = {
            "rows": [
                {"exDate": days[d_idx + 1], "knownAt": f"{days[d_idx + 1]}T00:00:00Z", "splitFactor": 5.0},
                {"exDate": days[d_idx - 10], "knownAt": f"{days[d_idx + 1]}T00:00:00Z", "splitFactor": 3.0},
            ],
            "revision": 3,
            "source": None,
        }
        r_future_valid = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                       session_date=session_day, recipe_id="lowvol-daily-v1",
                                       bundle=dataclasses.replace(base_500, factors=fac_future_valid))
        assert r_future_valid["status"] == "published"
        assert r_future_valid["reused"] is True
        assert r_future_valid["snapshotId"] == r_clean["snapshotId"]
        assert r_future_valid["payload"]["ranking"] == r_clean["payload"]["ranking"]
    finally:
        store.close()


def test_m3a2_p1_future_corrupt_close_does_not_fail_compute_while_window_corrupt_blocks(tmp_path):
    store, ws, bid = _create_store_and_binding(tmp_path)
    recipe_30 = _test_recipe(30)
    try:
        days = _trading_days(date(2025, 1, 2), 275)
        d_prev, d_idx = 264, 265
        prev_day = date.fromisoformat(days[d_prev])
        session_day = date.fromisoformat(days[d_idx])
        next_day_iso = days[d_idx + 1]

        r_prev = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                               session_date=prev_day, recipe=recipe_30,
                               bundle=_synthetic_bundle(days, d_prev, n_stocks=30, seed=5))
        assert r_prev["status"] == "published"

        b_clean = _synthetic_bundle(days, d_idx, n_stocks=30, seed=5)
        r_clean = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                session_date=session_day, recipe=recipe_30, bundle=b_clean)
        assert r_clean["status"] == "published"
        comp_clean = compute_daily_watch(b_clean, recipe_30)

        # Future D+1 corrupt close values (None, "bad", NaN, negative) MUST NOT fail readiness, compute, or persistence!
        for bad_future_close in (None, "bad", float("nan"), -1.0, float("inf")):
            bars_f = {k: dict(v) for k, v in b_clean.bars.items()}
            b0 = bars_f["vi2_syn_0000"]
            b0["dates"] = list(b0["dates"]) + [next_day_iso]
            b0["close"] = list(b0["close"]) + [bad_future_close]
            b0["volume"] = list(b0["volume"]) + ["bad_vol"]
            b_future = dataclasses.replace(b_clean, bars=bars_f)

            # 1) Standard evaluate + compute (reusing validated window bars)
            v_f = evaluate_watch_readiness(b_future, recipe_30)
            assert v_f.ready is True
            c_f = compute_daily_watch(b_future, recipe_30, readiness=v_f)
            assert c_f.ranking == comp_clean.ranking

            # 2) Even if ReadinessVerdict has no cached validated_window_bars, compute_daily_watch filters date FIRST!
            v_uncached = dataclasses.replace(v_f, validated_window_bars={}, validated_adjusted_closes={})
            c_uncached = compute_daily_watch(b_future, recipe_30, readiness=v_uncached)
            assert c_uncached.ranking == comp_clean.ranking

            # 3) Full run_watch_day persistence + sealed fingerprint -> bit-exact reuse of clean snapshot!
            r_f = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                session_date=session_day, recipe=recipe_30, bundle=b_future)
            assert r_f["status"] == "published"
            assert r_f["reused"] is True
            assert r_f["snapshotId"] == r_clean["snapshotId"]
            assert r_f["requestKey"] == r_clean["requestKey"]
            assert r_f["payload"]["ranking"] == r_clean["payload"]["ranking"]

        # Corrupt values INSIDE the participating window [window_start, D] MUST still block cleanly (no crash)!
        d_next = date.fromisoformat(days[d_idx + 1])
        b_next = _synthetic_bundle(days, d_idx + 1, n_stocks=30, seed=5)
        for bad_win_close in (None, "bad", float("nan"), -1.0, 0.0, float("inf")):
            bars_bad = {k: dict(v) for k, v in b_next.bars.items()}
            c0 = list(bars_bad["vi2_syn_0000"]["close"])
            c0[-4] = bad_win_close
            bars_bad["vi2_syn_0000"]["close"] = c0
            r_blk = run_watch_day(store, workspace_id=ws, binding_id=bid, revision=1,
                                  session_date=d_next, recipe=recipe_30,
                                  bundle=dataclasses.replace(b_next, bars=bars_bad))
            assert r_blk["status"] == "blocked"
            assert r_blk["published"] is False and r_blk["snapshotId"] is None
            assert r_blk["falseExitsReported"] is False
            assert r_blk["dataQuality"]["invalidCount"] == 1
            assert r_blk["exclusions"][0]["exclusionCode"] == "invalid_historical_close"
    finally:
        store.close()


def test_m3a2_explicit_registered_recipe_identity_enforced_sync_and_async(tmp_path):
    """Registered recipe_id passed explicitly must strictly match registered version & digest.

    Reproduces spoofing ``LOWVOL_DAILY_V1`` with ``expected_constituent_count=499`` while keeping
    ``recipe_id`` and ``recipe_version`` unchanged: both sync and async entrypoints (with or without
    ``recipe_id``) must reject with ``recipe_mismatch`` before any Market read or store write,
    preserving the original Revision 1 snapshot and slot attempts untouched.
    """
    class _SpyMarketSource:
        def __init__(self, workspace: str, bundle: WatchInputBundle, *, fail_if_called: bool = False) -> None:
            self.workspace = workspace
            self.bundle = bundle
            self.fail_if_called = fail_if_called
            self.collect_calls = 0
            self.trading_days_calls = 0

        async def collect(self, recipe: DailyWatchRecipe, session_date: date) -> WatchInputBundle:
            self.collect_calls += 1
            if self.fail_if_called:
                raise AssertionError("Market source.collect must not be called for invalid explicit recipe")
            return self.bundle

        async def trading_days_between(self, calendar_id: str, prev_day: date, session_date: date) -> list[str]:
            self.trading_days_calls += 1
            if self.fail_if_called:
                raise AssertionError("Market source.trading_days_between must not be called for invalid explicit recipe")
            return []

    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        days = _trading_days(date(2025, 1, 2), 270)
        d_idx = 265
        session_day = date.fromisoformat(days[d_idx])
        b_500 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)
        b_499 = dataclasses.replace(
            b_500, members=b_500.members[:-1], members_meta={**b_500.members_meta, "total": 499},
        )

        # 1) Formal 500-stock recipe publishes verified Revision 1 via run_watch_day_async
        src_500 = _SpyMarketSource(ws, b_500)
        r1 = asyncio.run(run_watch_day_async(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", source=src_500,
        ))
        assert r1["status"] == "published"
        assert r1["revisionNo"] == 1
        assert r1["evidenceStatus"] == "verified"
        assert src_500.collect_calls == 1

        # 2) Formal recipe with 499-stock input on same binding/date blocks cleanly (no Revision 2)
        src_499_formal = _SpyMarketSource(ws, b_499)
        r_blk = asyncio.run(run_watch_day_async(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", source=src_499_formal,
        ))
        assert r_blk["status"] == "blocked"
        assert r_blk["published"] is False
        assert r_blk["snapshotId"] is None
        assert src_499_formal.collect_calls == 1

        snap_before = store.get_snapshot(ws, r1["snapshotId"])
        history_before = store.query_history(ws, channel=Channel.WATCH.value)
        attempts_before = store.list_slot_attempts(ws, r1["slotId"])
        assert len(history_before) == 1
        assert snap_before["revisionNo"] == 1

        # 3) Forged explicit recipes reusing registered recipe_id="lowvol-daily-v1" MUST be rejected
        forged_499 = dataclasses.replace(LOWVOL_DAILY_V1, expected_constituent_count=499)
        forged_version = dataclasses.replace(LOWVOL_DAILY_V1, recipe_version="1.1.1")
        forged_param = dataclasses.replace(LOWVOL_DAILY_V1, top_n=10)
        forged_none_expected = dataclasses.replace(LOWVOL_DAILY_V1, expected_constituent_count=None)

        invalid_cases: list[tuple[str | None, DailyWatchRecipe]] = [
            ("lowvol-daily-v1", forged_499),
            (None, forged_499),
            ("lowvol-daily-v1", forged_version),
            (None, forged_version),
            ("lowvol-daily-v1", forged_param),
            (None, forged_param),
            ("lowvol-daily-v1", forged_none_expected),
            (None, forged_none_expected),
            ("other-recipe-id", LOWVOL_DAILY_V1),
            ("lowvol-daily-v1", _test_recipe(499)),
        ]

        for passed_id, passed_recipe in invalid_cases:
            # Async entrypoint rejects BEFORE any Market read
            spy_strict = _SpyMarketSource(ws, b_499, fail_if_called=True)
            with pytest.raises(DomainError) as exc_async:
                asyncio.run(run_watch_day_async(
                    store, workspace_id=ws, binding_id=bid, revision=1,
                    session_date=session_day, recipe_id=passed_id, recipe=passed_recipe,
                    source=spy_strict,
                ))
            assert exc_async.value.code == "recipe_mismatch", (passed_id, passed_recipe.recipe_id)
            assert spy_strict.collect_calls == 0
            assert spy_strict.trading_days_calls == 0

            # Sync entrypoint rejects identically
            with pytest.raises(DomainError) as exc_sync:
                run_watch_day(
                    store, workspace_id=ws, binding_id=bid, revision=1,
                    session_date=session_day, recipe_id=passed_id, recipe=passed_recipe,
                    bundle=b_499,
                )
            assert exc_sync.value.code == "recipe_mismatch", (passed_id, passed_recipe.recipe_id)

        # Confirm zero new snapshots, zero new attempts, and original Revision 1 record is untouched
        assert store.query_history(ws, channel=Channel.WATCH.value) == history_before
        assert store.get_snapshot(ws, r1["snapshotId"]) == snap_before
        assert store.list_slot_attempts(ws, r1["slotId"]) == attempts_before

        # 4) Exact unmodified registered recipe passed explicitly (with or without recipe_id) succeeds & reuses Rev 1
        exact_copy = dataclasses.replace(LOWVOL_DAILY_V1)
        for passed_id, passed_recipe in (
            ("lowvol-daily-v1", LOWVOL_DAILY_V1),
            (None, LOWVOL_DAILY_V1),
            ("lowvol-daily-v1", exact_copy),
            (None, exact_copy),
        ):
            r_sync_ok = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id=passed_id, recipe=passed_recipe, bundle=b_500,
            )
            assert r_sync_ok["status"] == "published"
            assert r_sync_ok["reused"] is True
            assert r_sync_ok["revisionNo"] == 1
            assert r_sync_ok["snapshotId"] == r1["snapshotId"]

            src_ok = _SpyMarketSource(ws, b_500)
            r_async_ok = asyncio.run(run_watch_day_async(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id=passed_id, recipe=passed_recipe, source=src_ok,
            ))
            assert r_async_ok["status"] == "published"
            assert r_async_ok["reused"] is True
            assert r_async_ok["revisionNo"] == 1
            assert r_async_ok["snapshotId"] == r1["snapshotId"]
            assert src_ok.collect_calls == 1

        # 5) Independent unregistered test recipe keeps working with its own independent recipe_id
        test_recipe_499 = _test_recipe(499, recipe_id="test-lowvol-daily-499")
        other_day = date.fromisoformat(days[d_idx - 1])
        b_other_499 = _synthetic_bundle(days, d_idx - 1, n_stocks=499, seed=5)
        src_test = _SpyMarketSource(ws, b_other_499)
        r_indep = asyncio.run(run_watch_day_async(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=other_day, recipe=test_recipe_499, source=src_test,
        ))
        assert r_indep["status"] == "published"
        assert r_indep["payload"]["recipeId"] == "test-lowvol-daily-499"
        assert r_indep["payload"]["universeCount"] == 499
        assert src_test.collect_calls == 1
    finally:
        store.close()


def test_m3a3_p1_future_member_revision_reuses_snapshot_and_genuine_revision_creates_new(tmp_path):
    """M3-A.3 P1: future-only members revision bump reuses snapshot untouched; real D revision creates rev 2.

    Store's strict manifest/snapshot consistency checks must remain intact and original audit evidence preserved.
    """
    days = _trading_days(date(2024, 11, 1), 280)
    d_idx = 265
    session_day = date.fromisoformat(days[d_idx])
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        b1 = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)
        r1 = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b1,
        )
        assert r1["status"] == "published"
        assert r1["reused"] is False
        assert r1["revisionNo"] == 1
        snap1_before = store.get_snapshot(ws, r1["snapshotId"])
        man1_before = store.get_manifest(ws, r1["manifestId"])

        # Future-only update: members revision advances (e.g. D+1 constituent added with knownAt=D+1)
        # plus future bars/factors appended after D; effective inputs for D are unchanged.
        b_future = _synthetic_bundle(
            days, d_idx, n_stocks=500, seed=5, extra_future_days=2, future_price_mult=2.5,
            future_factor_on_next_day={
                0: {"exDate": days[d_idx + 1], "splitFactor": 3.0, "dividendFactor": 0.8,
                    "knownAt": f"{days[d_idx + 1]}T00:00:00Z"},
            },
        )
        b_future = dataclasses.replace(
            b_future,
            members_meta={**b_future.members_meta, "revision": int(b1.members_meta["revision"]) + 1},
        )
        r_reuse = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_future,
        )
        assert r_reuse["status"] == "published"
        assert r_reuse["reused"] is True
        assert r_reuse["revisionNo"] == 1
        assert r_reuse["snapshotId"] == r1["snapshotId"]
        assert r_reuse["manifestId"] == r1["manifestId"]
        assert r_reuse["requestKey"] == r1["requestKey"]
        assert r_reuse["resultDigest"] == r1["resultDigest"]
        assert r_reuse["revisionsAudit"]["members"] == int(b1.members_meta["revision"]) + 1
        # Original snapshot & manifest must be byte-for-byte untouched
        assert store.get_snapshot(ws, r1["snapshotId"]) == snap1_before
        assert store.get_manifest(ws, r1["manifestId"]) == man1_before

        # Audit log must preserve BOTH original publication revision and reuse revision
        audit_rows = store._conn().execute(
            "SELECT action, subject_json FROM audit_log WHERE workspace_id=? ORDER BY audit_id ASC", (ws,),
        ).fetchall()
        rev_audits = [
            (r["action"], json.loads(r["subject_json"]))
            for r in audit_rows
            if r["action"] == "watch_revisions_audit"
        ]
        assert len(rev_audits) == 2
        assert rev_audits[0][1]["reused"] is False
        assert rev_audits[0][1]["revisionsAudit"]["members"] == int(b1.members_meta["revision"])
        assert rev_audits[1][1]["reused"] is True
        assert rev_audits[1][1]["revisionsAudit"]["members"] == int(b1.members_meta["revision"]) + 1
        assert any(r["action"] == "manifest_reused" for r in audit_rows)
        assert any(r["action"] == "snapshot_reused" for r in audit_rows)

        # Store consistency check must NOT be globally relaxed: semantic mutation under same requestKey still fails
        mutated_manifest = {**man1_before["content"], "exclusionsCount": 999}
        with pytest.raises(DomainError) as exc_nd:
            store.save_manifest(ws, r1["slotId"], r1["requestKey"], mutated_manifest)
        assert exc_nd.value.code == "nondeterministic"

        # Genuine historical revision affecting D (e.g. historical adjustment event known on D) -> new rev 2
        b_real_rev = _synthetic_bundle(
            days, d_idx, n_stocks=500, seed=5,
            factors_override={
                0: [{"exDate": days[d_idx - 1], "splitFactor": 2.0, "dividendFactor": 1.0,
                     "knownAt": f"{days[d_idx - 1]}T00:00:00Z"}],
            },
        )
        b_real_rev = dataclasses.replace(
            b_real_rev,
            members_meta={**b_real_rev.members_meta, "revision": int(b1.members_meta["revision"]) + 2},
        )
        r2 = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_real_rev,
        )
        assert r2["status"] == "published"
        assert r2["reused"] is False
        assert r2["revisionNo"] == 2
        assert r2["snapshotId"] != r1["snapshotId"]
        assert r2["manifestId"] != r1["manifestId"]
        assert r2["requestKey"] != r1["requestKey"]
        # Original revision 1 remains intact
        assert store.get_snapshot(ws, r1["snapshotId"]) == snap1_before
        assert store.get_manifest(ws, r1["manifestId"]) == man1_before
    finally:
        store.close()


def test_m3a3_p1_exact_known_at_boundary_timezone_and_missing_known_at(tmp_path):
    """M3-A.3 P1: exact nanosecond knownAt boundary, timezone conversion, and missing/invalid knownAt blocking."""
    days = _trading_days(date(2024, 11, 1), 280)
    d_idx = 265
    day_iso = days[d_idx]
    ex_prev = days[d_idx - 1]
    session_day = date.fromisoformat(day_iso)

    base = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:
        r_base = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", bundle=base,
        )
        assert r_base["status"] == "published"
        base_top1 = r_base["payload"]["targets"][0]["symbol"]
        base_ranking = r_base["payload"]["ranking"]

        def with_factor(row: dict) -> WatchInputBundle:
            fac = dict(base.factors)
            fac["vi2_syn_0000"] = {**fac["vi2_syn_0000"], "rows": [row]}
            return dataclasses.replace(base, factors=fac)

        # 1) Strictly AFTER cutoff by 1us / 1ns / across timezones -> MUST NOT participate (identical to baseline!)
        after_cutoff_cases = [
            f"{day_iso}T15:00:00.000001+08:00",
            f"{day_iso}T15:00:00.000000001+08:00",
            f"{day_iso}T07:00:00.000001Z",
            f"{day_iso}T07:00:00.000000001Z",
            f"{day_iso}T02:00:00.000001-05:00",
        ]
        for ts in after_cutoff_cases:
            b_after = with_factor({"exDate": ex_prev, "splitFactor": 5.0, "dividendFactor": 1.0, "knownAt": ts})
            r_after = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_after,
            )
            assert r_after["status"] == "published", ts
            assert r_after["reused"] is True, ts
            assert r_after["snapshotId"] == r_base["snapshotId"], ts
            assert r_after["payload"]["targets"][0]["symbol"] == base_top1, ts
            assert r_after["payload"]["ranking"] == base_ranking, ts

        # 2) EQUAL to cutoff or EARLIER than cutoff (including timezone conversions) -> MUST participate!
        at_or_before_cases = [
            f"{day_iso}T15:00:00+08:00",
            f"{day_iso}T15:00:00.000000+08:00",
            f"{day_iso}T07:00:00Z",
            f"{day_iso}T02:00:00-05:00",
            f"{day_iso}T14:59:59.999999+08:00",
            f"{day_iso}T06:59:59.999999999Z",
        ]
        adj_ranking_ref = None
        for ts in at_or_before_cases:
            b_in = with_factor({"exDate": ex_prev, "splitFactor": 5.0, "dividendFactor": 1.0, "knownAt": ts})
            r_in = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1", bundle=b_in,
            )
            assert r_in["status"] == "published", ts
            assert r_in["payload"]["targets"][0]["symbol"] != base_top1, ts
            if adj_ranking_ref is None:
                adj_ranking_ref = r_in["payload"]["ranking"]
            else:
                assert r_in["payload"]["ranking"] == adj_ranking_ref, ts

        # 3) Missing knownAt (null or omitted) -> MUST BLOCK with missing_factor_known_at
        for missing_row in (
            {"exDate": ex_prev, "splitFactor": 5.0, "dividendFactor": 1.0, "knownAt": None},
            {"exDate": ex_prev, "splitFactor": 5.0, "dividendFactor": 1.0},
        ):
            r_miss = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1", bundle=with_factor(missing_row),
            )
            assert r_miss["status"] == "blocked"
            assert r_miss["published"] is False
            assert r_miss["snapshotId"] is None
            assert r_miss["dataQuality"]["invalidCount"] == 1
            assert any(e["exclusionCode"] == "missing_factor_known_at" for e in r_miss["exclusions"])

        # 4) Invalid knownAt (garbage, empty, naive, invalid calendar date, >9 frac digits) -> MUST BLOCK
        for bad_ts in (
            "BAD",
            "",
            f"{day_iso}T15:00:00",
            "2025-02-29T15:00:00+08:00",
            f"{day_iso}T15:00:00.1234567890+08:00",
            123456,
        ):
            r_bad = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1",
                bundle=with_factor({"exDate": ex_prev, "splitFactor": 5.0, "dividendFactor": 1.0, "knownAt": bad_ts}),
            )
            assert r_bad["status"] == "blocked", bad_ts
            assert r_bad["published"] is False, bad_ts
            assert r_bad["snapshotId"] is None, bad_ts
            assert any(e["exclusionCode"] == "invalid_factor_known_at" for e in r_bad["exclusions"]), bad_ts

        # 5) Missing knownAt on members / classifications / shares also blocks explicitly
        m_null = list(base.members)
        m_null[0] = {**m_null[0], "knownAt": None}
        r_mnull = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1",
            bundle=dataclasses.replace(base, members=tuple(m_null)),
        )
        assert r_mnull["status"] == "blocked" and r_mnull["snapshotId"] is None

        cls_null = dict(base.classifications)
        cls_null["vi2_syn_0000"] = {
            **cls_null["vi2_syn_0000"],
            "rows": [{**cls_null["vi2_syn_0000"]["rows"][0], "knownAt": None}],
        }
        r_cnull = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1",
            bundle=dataclasses.replace(base, classifications=cls_null),
        )
        assert r_cnull["status"] == "blocked" and r_cnull["snapshotId"] is None

        sh_null = dict(base.shares)
        sh_null["vi2_syn_0000"] = {
            **sh_null["vi2_syn_0000"],
            "rows": [{**sh_null["vi2_syn_0000"]["rows"][0], "knownAt": None}],
        }
        r_snull = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1",
            bundle=dataclasses.replace(base, shares=sh_null),
        )
        assert r_snull["status"] == "blocked" and r_snull["snapshotId"] is None
    finally:
        store.close()


def test_m3a4_p1_watch_revisions_audit_is_atomic_with_publish_and_reuse(tmp_path):
    """M3-A.4 P1: SQLite fault injection proves watch_revisions_audit commits/rolls back atomically with publish & reuse."""
    import sqlite3

    days = _trading_days(date(2024, 11, 1), 280)
    d_idx = 265
    base = _synthetic_bundle(days, d_idx, n_stocks=500, seed=7)
    session_day = base.session_date
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:

        # Inject a temporary SQLite trigger that aborts any watch_revisions_audit insert.
        with store._tx() as conn:
            conn.execute(
                "CREATE TRIGGER fail_watch_revisions_audit "
                "BEFORE INSERT ON audit_log "
                "WHEN NEW.action = 'watch_revisions_audit' "
                "BEGIN SELECT RAISE(ABORT, 'injected_audit_failure'); END;"
            )

        # 1) New snapshot publish: audit failure must roll back snapshot, slot pointer, attempt state, and publish audit.
        with pytest.raises(sqlite3.IntegrityError, match="injected_audit_failure"):
            run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1", bundle=base,
            )

        with store._lock:
            conn = store._conn()
            assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE workspace_id=?", (ws,)).fetchone()[0] == 0
            slot = conn.execute("SELECT success_snapshot_id, lease_owner FROM day_slots WHERE workspace_id=?", (ws,)).fetchone()
            assert slot is not None and slot["success_snapshot_id"] is None and slot["lease_owner"] is None
            attempts = conn.execute("SELECT job_state FROM attempts WHERE workspace_id=?", (ws,)).fetchall()
            assert attempts and all(row["job_state"] != "succeeded" for row in attempts)
            audits = conn.execute(
                "SELECT action FROM audit_log WHERE workspace_id=? AND action IN ('publish_snapshot', 'watch_revisions_audit')",
                (ws,),
            ).fetchall()
            assert audits == []

        # Remove trigger -> clean publish succeeds with revisionNo=1 and atomic watch_revisions_audit (reused=False).
        with store._tx() as conn:
            conn.execute("DROP TRIGGER fail_watch_revisions_audit")

        r1 = run_watch_day(
            store, workspace_id=ws, binding_id=bid, revision=1,
            session_date=session_day, recipe_id="lowvol-daily-v1", bundle=base,
        )
        assert r1["status"] == "published" and r1["reused"] is False and r1["revisionNo"] == 1
        snap1_before = store.get_snapshot(ws, r1["snapshotId"])
        with store._lock:
            rev_audits_before = [
                json.loads(r["subject_json"])
                for r in store._conn().execute(
                    "SELECT subject_json FROM audit_log WHERE workspace_id=? AND action='watch_revisions_audit' ORDER BY audit_id ASC",
                    (ws,),
                ).fetchall()
            ]
        assert len(rev_audits_before) == 1
        assert rev_audits_before[0]["snapshotId"] == r1["snapshotId"]
        assert rev_audits_before[0]["reused"] is False

        # 2) Reuse path: re-inject fault trigger, bump future member revision, re-run D -> must roll back retry attempt
        #    and snapshot_reused audit without polluting the existing snapshot or its original audit evidence.
        with store._tx() as conn:
            conn.execute(
                "CREATE TRIGGER fail_watch_revisions_audit "
                "BEFORE INSERT ON audit_log "
                "WHEN NEW.action = 'watch_revisions_audit' "
                "BEGIN SELECT RAISE(ABORT, 'injected_audit_failure'); END;"
            )

        future_bundle = dataclasses.replace(
            base,
            members_meta={**base.members_meta, "revision": int(base.members_meta["revision"]) + 1},
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected_audit_failure"):
            run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1", bundle=future_bundle,
            )

        # Existing snapshot #1 and its audit evidence remain 100% intact; failed retry is not succeeded; lease released.
        snap1_after = store.get_snapshot(ws, r1["snapshotId"])
        assert snap1_after == snap1_before
        with store._lock:
            conn = store._conn()
            assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE workspace_id=?", (ws,)).fetchone()[0] == 1
            slot = conn.execute("SELECT success_snapshot_id, lease_owner FROM day_slots WHERE workspace_id=?", (ws,)).fetchone()
            assert slot["success_snapshot_id"] == r1["snapshotId"] and slot["lease_owner"] is None
            latest_attempt = conn.execute(
                "SELECT job_state FROM attempts WHERE workspace_id=? ORDER BY attempt_no DESC LIMIT 1",
                (ws,),
            ).fetchone()
            assert latest_attempt["job_state"] != "succeeded"
            reused_audits = conn.execute(
                "SELECT action FROM audit_log WHERE workspace_id=? AND action='snapshot_reused'",
                (ws,),
            ).fetchall()
            assert reused_audits == []
            rev_audits_after = [
                json.loads(r["subject_json"])
                for r in conn.execute(
                    "SELECT subject_json FROM audit_log WHERE workspace_id=? AND action='watch_revisions_audit' ORDER BY audit_id ASC",
                    (ws,),
                ).fetchall()
            ]
        assert rev_audits_after == rev_audits_before
    finally:
        store.close()


def test_m3a4_p2_invalid_timezone_offsets_and_overflow_block_cleanly(tmp_path):
    """M3-A.4 P2: Reject +07:60/+08:99 etc. and catch OverflowError -> explicit blocked, never crash or pollute."""
    from modules.recommendation.backend.watch_engine import parse_iso_ns

    bad_timestamps = (
        "2025-11-07T15:00:00+07:60",
        "2025-11-07T15:00:00+08:99",
        "2025-11-07T15:00:00-07:60",
        "2025-11-07T15:00:00+24:00",
        "2025-11-07T15:00:00+08:00:60",
        "0001-01-01T00:00:00+08:00",
        "9999-12-31T23:59:59-08:00",
    )
    for raw in bad_timestamps:
        with pytest.raises(DomainError) as exc_info:
            parse_iso_ns(raw)
        assert exc_info.value.code == "invalid_timestamp", raw

    days = _trading_days(date(2024, 11, 1), 280)
    d_idx = 265
    base = _synthetic_bundle(days, d_idx, n_stocks=500, seed=5)
    session_day = base.session_date
    ex_prev = days[d_idx - 1]
    store, ws, bid = _create_store_and_binding(tmp_path)
    try:

        for raw in bad_timestamps:
            facs = dict(base.factors)
            facs["vi2_syn_0000"] = {
                **facs["vi2_syn_0000"],
                "rows": [{"exDate": ex_prev, "splitFactor": 5.0, "dividendFactor": 1.0, "knownAt": raw}],
            }
            r_fac = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1",
                bundle=dataclasses.replace(base, factors=facs),
            )
            assert r_fac["status"] == "blocked", raw
            assert r_fac["published"] is False, raw
            assert r_fac["snapshotId"] is None, raw
            assert any(e["exclusionCode"] == "invalid_factor_known_at" for e in r_fac["exclusions"]), raw

            members = list(base.members)
            members[0] = {**members[0], "knownAt": raw}
            r_mem = run_watch_day(
                store, workspace_id=ws, binding_id=bid, revision=1,
                session_date=session_day, recipe_id="lowvol-daily-v1",
                bundle=dataclasses.replace(base, members=tuple(members)),
            )
            assert r_mem["status"] == "blocked", raw
            assert r_mem["published"] is False, raw
            assert r_mem["snapshotId"] is None, raw
    finally:
        store.close()
