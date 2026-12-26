"""QAC-1470: CSI 800 daily rolling minimum-variance daily watch + Market contract fixes.

Covers:
* registered 4th built-in recipe, composite CSI 800 pool (CSI 300 ∪ CSI 500) and unchanged legacy digests;
* Market ``downloads`` (canRetry/failures) and ``fetch`` failed-state contract validation;
* G08 composite completeness (dedupe union, 800 size, truncation/missing component blocking);
* synthetic daily min-variance weights (sum 95%, cap 5%, Top 20 selected, zero-weight exclusions),
  ST known exclusion, new-listing exclusion, insufficient pool/common rows/solver failure blocking;
* G07 lookahead safety: perturbing data after the session leaves weights/ranking/exclusions bit-exact;
* composite forward_ready receipts/conflicts and backfill request grouping (no invalid 000906.SH fetch).
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import math
import os
import shutil
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from talyx_sdk import wire

from modules.market.backend import models as market_models
from modules.market.backend import public_results as market_outputs
from modules.market.backend.jobs import Jobs
from modules.recommendation.backend.backfill import build_fetch_requests
from modules.recommendation.backend.domain import CoverageClass, DomainError, Outcome
from modules.recommendation.backend.forward import (
    _active_job_conflicts,
    _evaluate_receipt,
    forward_ready,
)
from modules.recommendation.backend.providers.market_watch import _merge_composite_members
from modules.recommendation.backend.recipes import (
    ALLOWED_POOLS,
    COMPOSITE_INDEX_COMPONENTS,
    CSI300_LOW_TURNOVER_V1,
    CSI500_HIGH_250_V1,
    CSI800_MINV_DAILY_V1,
    LOWVOL_DAILY_V1,
    RECIPES,
    get_recipe,
    pool_index_symbols,
)
from modules.recommendation.backend.watch_engine import (
    WatchInputBundle,
    compute_daily_watch,
    evaluate_watch_readiness,
)
from tests.unit.test_recommendation_forward import (
    _FakeForwardSource,
    _calendar_sessions_for,
    _make_download_job,
    _sh_ns,
)

LOCKED_LOWVOL_DIGEST = "e239d8b341e3b66cd0c725f581015e75b3dc81919babfdcec6d1aa677f0f91b3"
LOCKED_CSI300_LOW_TURNOVER_DIGEST = "f65e204807d0ebc8b8dd7108a3faadf5652b99a14af414ea6158be4cd2bb4538"
LOCKED_CSI500_HIGH_250_DIGEST = "8ad9564abdd479b8340440f449fc3d7fb6edb538aaa1ee3cec7dcdd8967d9015"


def _trading_days(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _problem(code: str = "source_unavailable") -> dict[str, Any]:
    return {
        "code": code,
        "message": "synthetic failure",
        "program": None,
        "sourceName": "synthetic",
        "sourceId": "synthetic",
        "status": 503,
        "retryAt": None,
        "remedy": None,
    }


def test_registered_recipes_composite_pool_and_backward_compatible_digests():
    assert LOWVOL_DAILY_V1.digest() == LOCKED_LOWVOL_DIGEST
    assert CSI300_LOW_TURNOVER_V1.digest() == LOCKED_CSI300_LOW_TURNOVER_DIGEST
    assert CSI500_HIGH_250_V1.digest() == LOCKED_CSI500_HIGH_250_DIGEST
    assert list(RECIPES) == [
        "lowvol-daily-v1", "csi300-low-turnover-v1", "csi500-high-250-v1", "csi800-minv-daily-v1",
    ]
    recipe = get_recipe("csi800-minv-daily-v1")
    assert recipe is CSI800_MINV_DAILY_V1
    assert recipe.recipe_id == "csi800-minv-daily-v1" and recipe.recipe_version == "1.0.0"
    assert recipe.strategy_name == "中证800最小方差（日频滚动）"
    assert recipe.display_name == "中证800最小方差（日频滚动 · Top 20 / 95%组合）"
    assert recipe.index_symbol == "000906.SH" and recipe.expected_constituent_count == 800
    assert ALLOWED_POOLS["000906.SH"] == {"name": "中证800", "expectedConstituentCount": 800}
    assert COMPOSITE_INDEX_COMPONENTS == {"000906.SH": ("000300.SH", "000905.SH")}
    assert pool_index_symbols("000906.SH") == ("000300.SH", "000905.SH")
    assert pool_index_symbols("000905.SH") == ("000905.SH",)
    assert recipe.factor_kind == "min_variance_weights"
    assert recipe.lookback_window == 252 and recipe.warmup_bars == 127
    assert recipe.adjustment == "split_dividend" and recipe.adjustment_anchor == "session_date"
    assert recipe.leave_out_halted is True and recipe.leave_out_new_listings is True
    assert recipe.new_listing_days == 60
    assert recipe.extremes == "none" and recipe.scale == "none" and recipe.neutralize == "none"
    assert recipe.rank_direction == "desc" and recipe.top_n == 20
    assert recipe.tie_break == ("symbol", "instrumentId")
    assert recipe.derived_from["strategyObjectId"] == "str_ecd121c451a440"
    assert recipe.derived_from["signalObjectId"] == "sig_dfb78fb20c0b41"
    assert recipe.derived_from["rolloutDoc"] == "docs/quant-strategy-round5-rollout.md"
    disclosure = " ".join(str(item.get("detail") or "") for item in (*recipe.derived_changes, *recipe.original_only_omitted))
    assert "+7.44%" in disclosure and "-12.66%" in disclosure and "0.733" in disclosure
    assert "95%" in disclosure and "不直接归属" in disclosure


def test_market_contract_downloads_and_fetch_failed_state():
    def summary(failed: bool) -> dict[str, Any]:
        item = {
            "id": "i1", "target": "600000.SH", "name": "bars:1d",
            "instrument": {"instrumentId": "vi2_inst", "symbol": "600000.SH"},
            "state": "failed" if failed else "done", "rows": 0, "bytes": 0,
            "problem": _problem() if failed else None,
        }
        record = {
            "jobId": "job_contract", "state": "failed" if failed else "completed",
            "createdAt": "2026-12-26T00:00:00Z",
            "request": {"targets": [{"symbol": "600000.SH"}], "targetCount": 1,
                        "kinds": [{"kind": "bars", "timeframe": "1d"}], "environment": "production"},
            "items": [item], "expansionFailures": [], "estimatedTotal": 1,
            "waitingFor": None, "waitingUntil": None, "interruption": None,
        }
        return Jobs.summary(record)

    failed_summary = summary(True)
    assert failed_summary["canRetry"] is True
    assert len(failed_summary["failures"]) == 1
    clean_summary = summary(False)
    assert clean_summary["canRetry"] is False and clean_summary["failures"] == []
    for row in (failed_summary, clean_summary):
        validated = market_outputs.Downloads.model_validate({"jobs": [row], "nextCursor": None})
        assert validated.jobs[0].jobId == "job_contract"
        assert validated.jobs[0].canRetry is row["canRetry"]
        assert len(validated.jobs[0].failures) == len(row["failures"])
    with pytest.raises(Exception):
        market_outputs.Downloads.model_validate({"jobs": [{**clean_summary, "unexpected": 1}], "nextCursor": None})

    base = {
        "jobId": "job_fetch", "instruments": 1, "completed": 0, "rows": 0, "bytes": 0,
        "failures": [], "failureCount": 0, "unmappedMembers": 0, "failureCounts": {},
    }
    for state in ("completed", "interrupted", "cancelled", "failed"):
        out = market_models.FetchOutput.model_validate({**base, "state": state})
        assert out.root.state == state
    failed_payload = {
        **base, "state": "failed", "failureCount": 1, "failureCounts": {"source_unavailable": 1},
        "failures": [{"target": "600000.SH", "instrumentId": "vi2_inst", "kind": "bars:1d",
                      "problem": _problem()}],
    }
    assert market_models.FetchOutput.model_validate(failed_payload).root.failureCount == 1
    with pytest.raises(Exception):
        market_models.FetchOutput.model_validate({**base, "state": "running"})


def _member_response(rows: list[dict[str, Any]], *, revision: int, total: int | None = None,
                     truncated: bool = False, pagination_error: str | None = None,
                     meta_present: bool = True, problem: Any = None, unmapped: int = 0,
                     note: str | None = None) -> dict[str, Any]:
    return {
        "rows": rows,
        "meta": [{"instrumentId": "vi2_idx", "revision": revision, "source": "baostock",
                  "start": "2018-01-01", "end": "2026-12-26", "problem": problem}] if meta_present else [],
        "total": total if total is not None else len(rows),
        "received": len(rows),
        "pages": 1,
        "truncated": truncated,
        "paginationError": pagination_error,
        "metaPresent": meta_present,
        "unmapped": unmapped,
        "note": note,
    }


def test_composite_member_merge_dedupe_and_g08_blocking():
    rows_300 = [
        {"instrumentId": f"vi2_c{i:04d}", "code": f"{600000 + i:06d}.SH", "symbol": f"{600000 + i:06d}.SH",
         "start": "2020-01-01", "end": None, "knownAt": "2020-01-01T00:00:00+08:00"}
        for i in range(300)
    ]
    rows_500 = [
        {"instrumentId": f"vi2_c{300 + i:04d}", "code": f"{601000 + i:06d}.SH", "symbol": f"{601000 + i:06d}.SH",
         "start": "2020-01-01", "end": None, "knownAt": "2020-01-01T00:00:00+08:00"}
        for i in range(499)
    ]
    # One overlapping instrument appears in both component documents: the union must dedupe by instrumentId.
    rows_500.append(rows_300[0])
    merged_rows, meta, revisions = _merge_composite_members(
        [("000300.SH", _member_response(rows_300, revision=10)),
         ("000905.SH", _member_response(rows_500, revision=20, total=501))],
        day_iso="2026-12-25",
    )
    assert len(merged_rows) == 799  # 300 + 500 - 1 duplicate
    assert len({r["instrumentId"] for r in merged_rows}) == 799
    assert revisions == {"000300.SH": 10, "000905.SH": 20}
    assert meta["revision"] == 30 and meta["total"] == 799 and meta["componentTotalSum"] == 801
    assert meta["composite"] is True and meta["truncated"] is False and "problem" not in meta

    # Missing/truncated/pagination-abnormal component always leaves explicit blocking metadata.
    for kwargs in (
        {"truncated": True},
        {"pagination_error": "total_changed_across_pages"},
        {"meta_present": False},
        {"problem": {"code": "source_unavailable", "message": "missing"}},
    ):
        bad_rows = [] if kwargs.get("problem") else rows_300
        _, bad_meta, _ = _merge_composite_members(
            [("000300.SH", _member_response(rows_300, revision=10)),
             ("000905.SH", _member_response(bad_rows, revision=20, **kwargs))],
            day_iso="2026-12-25",
        )
        assert "problem" in bad_meta or bad_meta["truncated"] or bad_meta["paginationError"] \
            or not bad_meta["metaPresent"]


def _minv_recipe(*, expected: int) -> Any:
    return dataclasses.replace(
        CSI800_MINV_DAILY_V1,
        recipe_id="test-csi800-minv-daily",
        expected_constituent_count=expected,
    )


def _minv_bundle(
    *,
    n_stocks: int = 28,
    n_days: int = 280,
    seed: int = 17,
    expected_count: int | None = None,
    st_rows: dict[int, dict[str, Any]] | None = None,
    omit_st: set[int] | None = None,
    listed_from: dict[int, str] | None = None,
    bar_start_idx: dict[int, int] | None = None,
    bar_index_overrides: dict[int, list[int]] | None = None,
    mixed_block_bars: bool = False,
) -> tuple[WatchInputBundle, Any]:
    days = _trading_days(date(2025, 1, 2), n_days)
    day_idx = n_days - 1
    day_iso = days[day_idx]
    cutoff = f"{day_iso}T15:00:00+08:00"
    recipe = _minv_recipe(expected=n_stocks if expected_count is None else expected_count)
    rng = np.random.default_rng(seed)
    market_ret = rng.normal(0.0004, 0.009, size=n_days)
    cal_sessions = tuple({"date": d, "close": f"{d}T15:00:00+08:00"} for d in days)
    members = []
    instruments: dict[str, dict[str, Any]] = {}
    bars: dict[str, dict[str, Any]] = {}
    factors: dict[str, dict[str, Any]] = {}
    st_docs: dict[str, dict[str, Any]] = {}
    split_idx = day_idx - 80 if day_idx > 100 else None
    for i in range(n_stocks):
        iid = f"vi2_mv{i:04d}"
        symbol = f"{600000 + i:06d}.SH"
        name = f"最小方差测试{i:02d}"
        members.append({
            "instrumentId": iid, "code": symbol, "symbol": symbol, "name": name,
            "start": days[0], "end": None, "knownAt": f"{days[0]}T00:00:00+08:00",
        })
        instruments[iid] = {
            "instrumentId": iid, "symbol": symbol, "displaySymbol": symbol, "name": name,
            "assetClass": "equity", "listedFrom": (listed_from or {}).get(i, "2015-01-05"),
            "adjustmentEligible": True,
        }
        beta = 0.35 + 0.08 * (i % 7)
        idio = 0.004 + 0.0012 * (i % 11)
        rets = beta * market_ret + rng.normal(0.0, idio, size=n_days)
        prices = 20.0 * np.cumprod(1.0 + rets)
        volumes = np.full(n_days, 1_000_000.0 + 20_000.0 * (i % 9))
        factor_rows: list[dict[str, Any]] = []
        if split_idx is not None and i == 0:
            prices[split_idx:] = prices[split_idx:] / 1.5
            volumes[split_idx:] = volumes[split_idx:] * 1.5
            split_day = days[split_idx]
            factor_rows.append({
                "exDate": split_day, "splitFactor": 1.5, "dividendFactor": 1.0,
                "knownAt": f"{split_day}T00:00:00+08:00", "basis": "source",
            })
        if bar_index_overrides and i in bar_index_overrides:
            idxs = list(bar_index_overrides[i])
        elif mixed_block_bars:
            tail = days[-(252 + 1):]
            if i % 2 == 0:
                selected = list(tail[1:128]) + [day_iso]
            else:
                selected = list(tail[-127:])
            idxs = [days.index(d) for d in selected]
        else:
            start_idx = (bar_start_idx or {}).get(i, 0)
            idxs = list(range(start_idx, n_days))
        bars[iid] = {
            "dates": [days[j] for j in idxs],
            "close": [float(round(prices[j], 6)) for j in idxs],
            "volume": [float(round(volumes[j], 2)) for j in idxs],
            "gaps": [], "revision": 1, "lastBarDate": day_iso,
        }
        factors[iid] = {
            "rows": factor_rows, "revision": 1, "source": "baostock",
            "start": days[0], "end": day_iso, "total": len(factor_rows),
            "metaPresent": True, "problem": None,
        }
        if (omit_st or set()) and i in omit_st:
            continue
        override = (st_rows or {}).get(i) or {"isST": False, "knownAt": f"{day_iso}T00:00:00+08:00"}
        st_docs[iid] = {
            "rows": [{"date": day_iso, "isST": bool(override["isST"]), "knownAt": override["knownAt"]}],
            "revision": 1, "metaPresent": True, "problem": None,
        }
    bundle = WatchInputBundle(
        session_date=date.fromisoformat(day_iso),
        data_cutoff_at=cutoff,
        calendar_id="XSHG",
        calendar_evidence="verified",
        calendar_covered_until=day_iso,
        calendar_sessions=cal_sessions,
        members_meta={
            "revision": 1, "total": n_stocks, "received": n_stocks,
            "metaPresent": True, "unmapped": 0, "truncated": False, "paginationError": None,
        },
        members=tuple(members),
        instruments=instruments,
        bars=bars,
        factors=factors,
        classifications={},
        shares={},
        st=st_docs,
        data_through=day_iso,
    )
    return bundle, recipe


def test_minv_compute_weights_st_and_listing_exclusions():
    day_iso = _trading_days(date(2025, 1, 2), 280)[-1]
    bundle, recipe = _minv_bundle(
        st_rows={
            1: {"isST": True, "knownAt": f"{day_iso}T00:00:00+08:00"},   # known ST on D -> excluded
            2: {"isST": True, "knownAt": f"{day_iso}T15:00:01+08:00"},   # known after cutoff -> not excluded
        },
        omit_st={3},                                                     # no ST document -> not blocked
    )
    verdict = evaluate_watch_readiness(bundle, recipe, trusted_suspension_sources=frozenset())
    assert verdict.ready, verdict.blocking_reasons
    st_coverage = verdict.data_quality["stCoverage"]
    assert st_coverage["constituentCount"] == 28
    assert st_coverage["documentedCount"] == 27 and st_coverage["undocumentedCount"] == 1
    assert st_coverage["knownStExcludedCount"] == 1
    excluded = {r.instrument_id: r for r in verdict.records if r.coverage_class is not CoverageClass.VALID}
    st_excluded = [r for r in excluded.values() if r.exclusion_code == "st_excluded"]
    assert len(st_excluded) == 1 and st_excluded[0].coverage_class is CoverageClass.NOT_APPLICABLE
    assert st_excluded[0].instrument_id == "vi2_mv0001"
    assert "vi2_mv0002" not in excluded

    computation = compute_daily_watch(bundle, recipe, trusted_suspension_sources=frozenset())
    assert computation.outcome is Outcome.SELECTED
    assert computation.universe_count == 28
    ranking = list(computation.ranking)
    weights = [row["weight"] for row in ranking]
    assert ranking and all(math.isfinite(w) and w > 0 for w in weights)
    assert max(weights) <= 0.05 + 1e-9
    assert abs(sum(weights) - 0.95) <= 1e-6
    assert all(row["score"] == row["weight"] == row["rawValue"] for row in ranking)
    assert [row["rank"] for row in ranking] == list(range(1, len(ranking) + 1))
    assert all(ranking[idx]["weight"] >= ranking[idx + 1]["weight"] for idx in range(len(ranking) - 1))
    assert all(row["selected"] is (row["rank"] <= recipe.top_n) for row in ranking)
    assert list(computation.top_list) == ranking[: recipe.top_n]
    assert len(computation.top_list) <= recipe.top_n == 20
    stats = computation.preprocessing_stats
    assert stats["targetWeightSum"] == 0.95 and stats["cashWeight"] == 0.05
    assert stats["nonZeroCount"] == len(ranking)
    assert stats["top20WeightSum"] == pytest.approx(sum(row["weight"] for row in computation.top_list), abs=1e-12)
    assert stats["qualifiedPoolCount"] >= len(ranking) >= 20 and stats["commonReturnDays"] >= 126
    assert stats["solverStatus"] in {"optimal", "optimal_inaccurate"}
    assert "vi2_mv0001" not in {row["instrumentId"] for row in ranking}
    exclusions = list(computation.exclusions)
    assert any(e["instrumentId"] == "vi2_mv0001" and e["exclusionCode"] == "st_excluded" for e in exclusions)
    assert not any(e["instrumentId"] == "vi2_mv0002" and e["exclusionCode"] == "st_excluded" for e in exclusions)
    ranked_ids = {row["instrumentId"] for row in ranking}
    for ex in exclusions:
        if ex["instrumentId"] in ranked_ids:
            continue
        if ex["exclusionCode"] == "zero_minv_weight":
            assert ex["coverageClass"] == CoverageClass.NOT_APPLICABLE.value
            assert "最小方差优化分配权重为 0" in ex["reason"]

    # New listing under 60 trading days is explainable insufficient history, not an unknown block.
    listed_day = _trading_days(date(2025, 1, 2), 280)[-31]
    listing_bundle, listing_recipe = _minv_bundle(
        listed_from={4: listed_day}, bar_start_idx={4: 280 - 31},
    )
    listing_verdict = evaluate_watch_readiness(listing_bundle, listing_recipe,
                                               trusted_suspension_sources=frozenset())
    assert listing_verdict.ready
    listing_rec = next(r for r in listing_verdict.records if r.instrument_id == "vi2_mv0004")
    assert listing_rec.exclusion_code == "new_listing_under_60d"
    assert listing_rec.coverage_class is CoverageClass.INSUFFICIENT_HISTORY

    # A stock with fewer than 127 valid closes in the trailing 252-session window is explainably excluded.
    sample_bundle, sample_recipe = _minv_bundle(n_stocks=22, bar_start_idx={5: 190})
    sample_verdict = evaluate_watch_readiness(sample_bundle, sample_recipe,
                                              trusted_suspension_sources=frozenset())
    assert sample_verdict.ready
    sample_rec = next(r for r in sample_verdict.records if r.instrument_id == "vi2_mv0005")
    assert sample_rec.exclusion_code == "insufficient_minv_history"


def test_composite_csi800_readiness_size_and_component_gates():
    bundle, recipe = _minv_bundle(n_stocks=800, expected_count=800)
    assert recipe.expected_constituent_count == 800
    verdict = evaluate_watch_readiness(bundle, recipe, trusted_suspension_sources=frozenset())
    assert verdict.ready, verdict.blocking_reasons[:2]
    assert verdict.universe_count == 800

    bad_truncated = copy.deepcopy(bundle)
    bad_truncated.members_meta["truncated"] = True
    v_trunc = evaluate_watch_readiness(bad_truncated, recipe, trusted_suspension_sources=frozenset())
    assert not v_trunc.ready and "coverage_unexplained" in v_trunc.blocking_codes

    bad_component = copy.deepcopy(bundle)
    bad_component.members_meta["problem"] = {"component": "000905.SH",
                                             "problem": {"code": "missing_component_members"}}
    v_component = evaluate_watch_readiness(bad_component, recipe, trusted_suspension_sources=frozenset())
    assert not v_component.ready and "coverage_unexplained" in v_component.blocking_codes

    bad_size = dataclasses.replace(
        copy.deepcopy(bundle),
        members=bundle.members[:-1],
        members_meta={**bundle.members_meta, "total": 799},
    )
    v_size = evaluate_watch_readiness(bad_size, recipe, trusted_suspension_sources=frozenset())
    assert not v_size.ready and "coverage_unexplained" in v_size.blocking_codes


def test_minv_exclusion_categories_dedup_and_invariant():
    n_days = 280
    tail_start = n_days - 252
    # 127 valid closes inside the trailing 252 sessions but only one adjacent valid return pair (<126):
    # passes readiness (>=127 closes) yet must be excluded exactly once as insufficient_minv_history.
    sparse_ids = sorted(set(range(tail_start, n_days, 2)) | {n_days - 1})
    assert len(sparse_ids) == 127
    sparse_bundle, sparse_recipe = _minv_bundle(
        n_stocks=24, n_days=n_days, bar_index_overrides={0: sparse_ids},
    )
    sparse_verdict = evaluate_watch_readiness(
        sparse_bundle, sparse_recipe, trusted_suspension_sources=frozenset(),
    )
    assert sparse_verdict.ready, sparse_verdict.blocking_reasons
    sparse_comp = compute_daily_watch(
        sparse_bundle, sparse_recipe, trusted_suspension_sources=frozenset(),
    )
    assert sparse_comp.universe_count == 24
    assert len(sparse_comp.ranking) + len(sparse_comp.exclusions) == sparse_comp.universe_count
    exclusion_ids = [item["instrumentId"] for item in sparse_comp.exclusions]
    assert len(exclusion_ids) == len(set(exclusion_ids))
    sparse_ex = [item for item in sparse_comp.exclusions if item["instrumentId"] == "vi2_mv0000"]
    assert len(sparse_ex) == 1
    assert sparse_ex[0]["exclusionCode"] == "insufficient_minv_history"
    assert sparse_ex[0]["coverageClass"] == CoverageClass.INSUFFICIENT_HISTORY.value
    assert sparse_comp.excluded_count == len(sparse_comp.exclusions)

    # Common-window trimming: 3 stocks each pass per-stock finite returns (==126) but only 2 can share >=126
    # common return rows with the 21 full-history names; those trimmed names must be marked
    # insufficient_minv_common_window, never zero_minv_weight, and never duplicated.
    full_tail = n_days - 252  # first session used by the 252-return window
    common_overrides = {
        1: list(range(full_tail, full_tail + 127)) + [n_days - 1],
        2: list(range(full_tail + 27, full_tail + 154)) + [n_days - 1],
        3: list(range(full_tail + 54, full_tail + 181)) + [n_days - 1],
    }
    common_bundle, common_recipe = _minv_bundle(
        n_stocks=24, n_days=n_days, bar_index_overrides=common_overrides,
    )
    common_verdict = evaluate_watch_readiness(
        common_bundle, common_recipe, trusted_suspension_sources=frozenset(),
    )
    assert common_verdict.ready, common_verdict.blocking_reasons
    common_comp = compute_daily_watch(
        common_bundle, common_recipe, trusted_suspension_sources=frozenset(),
    )
    assert common_comp.universe_count == 24
    assert len(common_comp.ranking) + len(common_comp.exclusions) == common_comp.universe_count
    common_ids = [item["instrumentId"] for item in common_comp.exclusions]
    assert len(common_ids) == len(set(common_ids))
    trimmed = [item for item in common_comp.exclusions
               if item["exclusionCode"] == "insufficient_minv_common_window"]
    assert {item["instrumentId"] for item in trimmed} == {"vi2_mv0001", "vi2_mv0002"}
    assert all(item["coverageClass"] == CoverageClass.INSUFFICIENT_HISTORY.value for item in trimmed)
    assert all(item["evidence"]["requiredCommonDays"] == 126 for item in trimmed)
    assert not any(item["instrumentId"] in {"vi2_mv0001", "vi2_mv0002"}
                   and item["exclusionCode"] == "zero_minv_weight"
                   for item in common_comp.exclusions)
    assert common_comp.preprocessing_stats["qualifiedPoolCount"] == 22
    assert common_comp.excluded_count == len(common_comp.exclusions)


def test_minv_custom_template_lookback_lower_bound():
    from modules.recommendation.backend.recipes import build_custom_recipe, template_catalog

    catalog = {item["templateId"]: item for item in template_catalog()}
    assert catalog["csi800-minv-daily-v1"]["editable"]["lookbackWindow"] == {"min": 127, "max": 500}
    with pytest.raises(DomainError) as exc_low:
        build_custom_recipe(
            "csi800-minv-daily-v1", recipe_id="custom-minv-low", recipe_version="1.0.0",
            name="minv custom", overrides={"lookbackWindow": 126},
        )
    assert exc_low.value.code == "invalid_input"
    assert exc_low.value.details["min"] == 127
    built = build_custom_recipe(
        "csi800-minv-daily-v1", recipe_id="custom-minv-ok", recipe_version="1.0.0",
        name="minv custom", overrides={"lookbackWindow": 127, "topN": 15},
    )
    assert built.lookback_window == 127 and built.warmup_bars == 127 and built.top_n == 15


def test_minv_g07_future_perturbation_is_bit_exact():
    bundle, recipe = _minv_bundle(n_stocks=24, n_days=280)
    baseline = compute_daily_watch(bundle, recipe, trusted_suspension_sources=frozenset())
    future_day = "2027-01-04"
    perturbed = copy.deepcopy(bundle)
    for iid, bar in perturbed.bars.items():
        bar["dates"] = [*bar["dates"], future_day]
        bar["close"] = [*bar["close"], 999_999.0]
        bar["volume"] = [*bar["volume"], 9_999_999.0]
    first_iid = next(iter(perturbed.factors))
    perturbed.factors[first_iid]["rows"] = [
        *perturbed.factors[first_iid]["rows"],
        {"exDate": future_day, "splitFactor": 3.0, "dividendFactor": 0.01,
         "knownAt": f"{future_day}T00:00:00+08:00", "basis": "source"},
    ]
    perturbed.factors[first_iid]["total"] = len(perturbed.factors[first_iid]["rows"])
    perturbed.st[first_iid]["rows"] = [
        *perturbed.st[first_iid]["rows"],
        {"date": future_day, "isST": True, "knownAt": f"{future_day}T00:00:00+08:00"},
    ]
    # Also mutate a future ST row on the session date that is only known after the cutoff.
    another_iid = sorted(perturbed.st)[1]
    perturbed.st[another_iid]["rows"].append({
        "date": bundle.session_date.isoformat(), "isST": True,
        "knownAt": f"{bundle.session_date.isoformat()}T15:00:01+08:00",
    })
    after = compute_daily_watch(perturbed, recipe, trusted_suspension_sources=frozenset())
    assert after.ranking == baseline.ranking
    assert after.top_list == baseline.top_list
    assert after.exclusions == baseline.exclusions
    assert after.preprocessing_stats == baseline.preprocessing_stats
    assert [(r["instrumentId"], r["weight"]) for r in after.ranking] == \
        [(r["instrumentId"], r["weight"]) for r in baseline.ranking]


def test_minv_insufficient_pool_solver_failure_and_common_rows_block():
    small_bundle, small_recipe = _minv_bundle(n_stocks=18)
    with pytest.raises(DomainError) as exc_pool:
        compute_daily_watch(small_bundle, small_recipe, trusted_suspension_sources=frozenset())
    assert exc_pool.value.code == "minv_insufficient_pool"

    bundle, recipe = _minv_bundle(n_stocks=24)
    import cvxpy as cp

    original_solve = cp.Problem.solve

    def broken_solve(self, *args, **kwargs):
        return None

    cp.Problem.solve = broken_solve
    try:
        with pytest.raises(DomainError) as exc_solver:
            compute_daily_watch(bundle, recipe, trusted_suspension_sources=frozenset())
        assert exc_solver.value.code == "minv_solver_failed"
    finally:
        cp.Problem.solve = original_solve

    # Stocks whose valid returns are disjoint across the 252-row window cannot reach 126 common rows.
    blocks_bundle, blocks_recipe = _minv_bundle(n_stocks=22, mixed_block_bars=True)
    with pytest.raises(DomainError) as exc_common:
        compute_daily_watch(blocks_bundle, blocks_recipe, trusted_suspension_sources=frozenset())
    assert exc_common.value.code in {"minv_insufficient_common_rows", "minv_insufficient_pool"}


def test_minv_real_data_reconciliation_with_r5_snapshot(tmp_path):
    """Same-source local Market replay on 2026-11-30 vs frozen R5-MINV monthly research weights.

    The daily engine uses the established watch-engine ``split_dividend`` adjustment anchored at the session
    (Market Baostock factor rows, rounded to Market's adjusted-close precision), while the frozen research used
    exact cash-dividend multipliers (e.g. 000333.SZ on ex-date 2026-11-30: Market dividendFactor 0.9948382646 vs
    exact 0.5/92.99 = 0.9946230778). That known adjustment-source difference shifts weights by at most ~0.0016 and
    moves two boundary names in/out of the non-zero set; the Top 20 membership and 95% budget agree exactly.
    """
    market_src = Path("/opt/pro/TalyxTerminal/data/store/modules/market")
    snapshot_json = Path("/opt/pro/TalyxTerminal/output/quant-strategy-round5-rev2/R5-MINV_snapshots.json")
    if os.name != "posix" or not (market_src / "identity.sqlite").is_file() or not snapshot_json.is_file():
        pytest.skip("local Market store or frozen R5 snapshot is unavailable")

    root = tmp_path / "market"
    root.mkdir()
    for name in ("series", "actions", "research", "cn-st"):
        os.symlink(market_src / name, root / name)
    shutil.copytree(market_src / "calendar-cache", root / "calendar-cache", dirs_exist_ok=True)
    source_db = sqlite3.connect(f"file:{market_src / 'identity.sqlite'}?mode=ro", uri=True)
    dest_db = sqlite3.connect(root / "identity.sqlite")
    try:
        source_db.backup(dest_db)
    finally:
        dest_db.close()
        source_db.close()

    from modules.market.backend.app import Market
    from modules.recommendation.backend.providers.market_watch import MarketWatchSource

    market = Market(None, root, sources=[])

    class _LocalCtx:
        async def call(self, action: str, payload: dict[str, Any], workspace: str | None = None):
            if action == "market.read_research":
                result = await market.public.research(payload)
            elif action == "market.instruments.get":
                result = await market.public.get(payload)
            elif action == "market.read_series":
                result = await market.public.series(payload)
            elif action == "market.calendar.sessions":
                result = await market.public.sessions(payload)
            elif action == "market.downloads":
                result = await market.public.downloads(payload, workspace)
            else:
                raise AssertionError(action)
            return wire.decode(wire.encode(result))

    async def replay() -> tuple[dict[str, Any], Any]:
        try:
            source = MarketWatchSource(_LocalCtx(), workspace="ws-recon")
            bundle = await source.collect(CSI800_MINV_DAILY_V1, date(2026, 11, 30))
            verdict = evaluate_watch_readiness(bundle, CSI800_MINV_DAILY_V1)
            assert verdict.ready, verdict.blocking_reasons[:2]
            computation = compute_daily_watch(bundle, CSI800_MINV_DAILY_V1, readiness=verdict)
            return {row["symbol"]: row["weight"] for row in computation.ranking}, verdict
        finally:
            await market.close()

    ours, verdict = asyncio.run(replay())
    assert verdict.data_quality["stCoverage"]["constituentCount"] == 800
    assert abs(sum(ours.values()) - 0.95) <= 1e-6
    assert max(ours.values()) <= 0.05 + 1e-9
    snap_row = next(row for row in json.loads(snapshot_json.read_text(encoding="utf-8"))
                    if row["day"] == "2026-11-30")
    targets: dict[str, float] = snap_row["targets"]
    top_ours = [k for k, _v in sorted(ours.items(), key=lambda kv: (-kv[1], kv[0]))[:20]]
    top_snap = [k for k, _v in sorted(targets.items(), key=lambda kv: (-kv[1], kv[0]))[:20]]
    assert set(top_ours) == set(top_snap)
    common = set(ours) & set(targets)
    assert len(common) >= 70
    assert len(set(ours) ^ set(targets)) <= 4
    assert max(abs(ours[k] - targets[k]) for k in common) <= 0.002
    assert abs(sum(targets.values()) - 0.95) <= 1e-6


def test_composite_forward_ready_conflicts_and_backfill_requests():
    sessions = _calendar_sessions_for(["2026-06-15", "2026-06-16"])
    session_day = date(2026, 6, 15)
    created = _sh_ns(2026, 6, 15, 15, 5, 0)
    receipt_300 = _make_download_job(
        job_id="job_csi300", created_at_ns=created,
        target={"index": {"instrumentId": "vi2_idx_300", "symbol": "000300.SH", "venueId": "CN"}},
    )
    receipt_500 = _make_download_job(
        job_id="job_csi500", created_at_ns=created + 1_000_000,
        target={"index": {"instrumentId": "vi2_idx_500", "symbol": "000905.SH", "venueId": "CN"}},
    )
    # Both component receipts -> ready combined clue covering the composite pool.
    source = _FakeForwardSource(sessions=sessions, downloads=[receipt_300, receipt_500])
    ready = asyncio.run(forward_ready(source, "csi800-minv-daily-v1", session_date=session_day))
    assert ready["status"] == "ready", ready
    receipt = ready["receipt"]
    assert receipt["indexSymbol"] == "000906.SH"
    assert receipt["componentIndexSymbols"] == ["000300.SH", "000905.SH"]
    assert len(receipt["componentReceipts"]) == 2
    assert receipt["jobId"] == "job_csi300+job_csi500"

    # Only one component receipt -> verify, never a false ready clue.
    only_300 = _FakeForwardSource(sessions=sessions, downloads=[receipt_300])
    incomplete = asyncio.run(forward_ready(only_300, "csi800-minv-daily-v1", session_date=session_day))
    assert incomplete["status"] == "verify" and incomplete["code"] == "no_download_receipt"

    # Any active download touching either component index conflicts (waiting_market).
    active_300 = _make_download_job(job_id="job_active_300", state="running", done=1, total=10,
                                    created_at_ns=created, target=receipt_300["request"]["targets"][0])
    active_source = _FakeForwardSource(sessions=sessions, downloads=[active_300, receipt_500])
    waiting = asyncio.run(forward_ready(active_source, "csi800-minv-daily-v1", session_date=session_day))
    assert waiting["status"] == "waiting_market" and waiting["code"] == "download_in_progress"
    active_500 = _make_download_job(job_id="job_active_500", state="queued", done=0, total=10,
                                    created_at_ns=created, target=receipt_500["request"]["targets"][0])
    assert _active_job_conflicts(active_500, CSI800_MINV_DAILY_V1) is True
    unrelated_us = _make_download_job(
        job_id="job_us", state="running", done=0, total=1, created_at_ns=created,
        target={"instrument": {"instrumentId": "vi2_us", "symbol": "AAPL", "venueId": "US"}},
    )
    assert _active_job_conflicts(unrelated_us, CSI800_MINV_DAILY_V1) is False

    # Backfill requests map missing stocks to symbols and never emit an invalid 000906.SH index fetch.
    day = date(2026, 6, 15)
    missing_requests = build_fetch_requests(CSI800_MINV_DAILY_V1, day, [
        {"instrumentId": "vi2_1", "symbol": "600000.SH", "fields": ["bars"]},
        {"instrumentId": "vi2_2", "symbol": "000001.SZ", "fields": ["actions"]},
    ])
    assert [req["symbols"] for req in missing_requests] == [["600000.SH"], ["000001.SZ"]]
    assert all("index" not in req for req in missing_requests)
    no_gap_requests = build_fetch_requests(CSI800_MINV_DAILY_V1, day, [])
    assert [req["index"]["symbol"] for req in no_gap_requests] == ["000300.SH", "000905.SH"]
    assert all(req["index"]["symbol"] != "000906.SH" for req in no_gap_requests)

    # Receipt evaluation helper stays reusable for a single component.
    child = dataclasses.replace(CSI800_MINV_DAILY_V1, index_symbol="000300.SH")
    from zoneinfo import ZoneInfo

    child_receipt, failure = _evaluate_receipt(
        receipt_300, child, zone=ZoneInfo("Asia/Shanghai"), session_iso="2026-06-15",
        close_ns=int(__import__("datetime").datetime(2026, 6, 15, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1_000_000_000),
    )
    assert failure is None and child_receipt is not None and child_receipt["indexSymbol"] == "000300.SH"
