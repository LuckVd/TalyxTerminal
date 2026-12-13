"""M3-A real multi-process platform test: ``MarketWatchSource`` over ``MarketClient(ctx)`` against the real Market
module process (``fill="none"`` everywhere, zero network, zero production data).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from modules.market.backend import calendars
from modules.market.backend.actions import Actions
from modules.market.backend.identity import IdentityStore
from modules.market.backend.store import DocumentStore, SeriesKey, SeriesStore
from modules.recommendation.backend.domain import AdapterKind, BindingConfig, Channel, SignalPin
from modules.recommendation.backend.store import Store
from tests.platform.harness import run, running, write_contract
from tests.platform.test_recommendation_m2a import restore_proxy_env, sanitize_proxy_env

REPO = Path(__file__).resolve().parents[2]
SHANGHAI = ZoneInfo("Asia/Shanghai")

DRIVER_ENTRY = '''"""Isolated platform driver calling MarketWatchSource -> MarketClient -> run_watch_day_async."""
from __future__ import annotations

import asyncio
import dataclasses
from datetime import date
from pathlib import Path
from typing import Any

from talyx_sdk.declare import Model, Module
from talyx_sdk.process import Call, Context

from modules.recommendation.backend.domain import BindingConfig, DomainError, Mode
from modules.recommendation.backend.providers.market_watch import MarketWatchSource
from modules.recommendation.backend.recipes import LOWVOL_DAILY_V1
from modules.recommendation.backend.store import Store
from modules.recommendation.backend.watch import run_watch_day_async

module = Module("rec_m3a_driver")
CTX: Context | None = None
STORE: Store | None = None


class SetupBindingInput(Model):
    config: dict[str, Any]


class RunWatchInput(Model):
    bindingId: str
    revision: int = 1
    sessionDate: str
    recipeId: str = "lowvol-daily-v1"
    mode: str = "replay"
    testExpectedConstituents: int | None = None


@module.on_start
async def start(ctx: Context) -> None:
    global CTX, STORE
    CTX = ctx
    directories = await ctx.platform.storage()
    candidate = Store(Path(directories["dataDir"]) / "recommendation.sqlite3")
    await asyncio.to_thread(candidate.migrate)
    STORE = candidate


@module.action("setup_binding", effects=["write"])
async def setup_binding(input: SetupBindingInput, call: Call) -> dict[str, Any]:
    """Register one disabled binding in the driver's isolated store."""
    cfg = BindingConfig.from_dict(input.config)
    rev = await asyncio.to_thread(STORE.create_binding, call.workspace_id, cfg)
    return {"bindingId": cfg.binding_id, "revision": rev}


@module.action("run_watch", effects=["write"])
async def run_watch(input: RunWatchInput, call: Call) -> dict[str, Any]:
    """Run one isolated daily watch list via MarketWatchSource and MarketClient."""
    source = MarketWatchSource(CTX, workspace=call.workspace_id)
    explicit_recipe = None
    if input.testExpectedConstituents is not None:
        if input.recipeId == LOWVOL_DAILY_V1.recipe_id:
            raise DomainError(code="formal_recipe_override_forbidden",
                              message="testExpectedConstituents cannot override formal recipe lowvol-daily-v1")
        explicit_recipe = dataclasses.replace(
            LOWVOL_DAILY_V1,
            recipe_id=input.recipeId,
            expected_constituent_count=input.testExpectedConstituents,
        )
    return await run_watch_day_async(
        STORE,
        workspace_id=call.workspace_id,
        binding_id=input.bindingId,
        revision=input.revision,
        session_date=date.fromisoformat(input.sessionDate),
        recipe_id=input.recipeId,
        recipe=explicit_recipe,
        source=source,
        mode=Mode(input.mode),
    )
'''


def _day_ns(day_iso: str) -> int:
    d = date.fromisoformat(day_iso)
    return int(datetime(d.year, d.month, d.day, tzinfo=SHANGHAI).timestamp()) * 1_000_000_000


def _seed_synthetic_market(market_dir: Path, *, n_stocks: int = 25, drop_stock_on: tuple[int, str] | None = None,
                           perturb_after: str | None = None) -> dict:
    """Seed a self-contained synthetic CN Market store using Market's own store primitives (zero production reads)."""
    market_dir.mkdir(parents=True, exist_ok=True)
    (market_dir / "format.json").write_text(json.dumps({"version": 5}), encoding="utf-8")

    # Get real XSHG calendar sessions 2025-02-01 .. 2026-06-15
    cal = calendars.sessions("XSHG", date(2025, 2, 1), date(2026, 6, 15))
    sessions = cal["sessions"]
    day_list = [s["date"] for s in sessions]

    identity = IdentityStore(market_dir / "identity.sqlite")
    # Insert index 000905.SH
    idx_ids = identity.upsert_listings("CN", [{
        "code": "000905.SH", "name": "中证500指数", "assetClass": "index",
        "codeFrom": str(_day_ns("2010-01-01")), "listedFrom": str(_day_ns("2010-01-01")),
    }], source="baostock")
    idx_id = idx_ids[0]

    series_store = SeriesStore(market_dir)
    actions_store = Actions(DocumentStore(market_dir, "actions"), series_store)
    members_doc = DocumentStore(market_dir / "research", "members")
    cls_doc = DocumentStore(market_dir / "research", "classification")
    shares_doc = DocumentStore(market_dir / "research", "shares")

    industries_pool = ["电子设备", "医药制造", "专用设备", "化学制品", "金融服务"]
    member_rows = []
    stock_ids = []
    cls_market_rows = []

    for i in range(n_stocks):
        code = f"{600100 + i:06d}.SH"
        name = f"样本股{i:02d}"
        listed_ns = str(_day_ns("2018-01-02"))
        s_ids = identity.upsert_listings("CN", [{
            "code": code, "name": name, "assetClass": "equity",
            "codeFrom": listed_ns, "listedFrom": listed_ns,
        }], source="baostock")
        iid = s_ids[0]
        stock_ids.append((i, code, iid))
        member_rows.append({
            "code": code, "from": str(_day_ns("2020-01-01")), "until": None,
            "knownAt": str(_day_ns("2020-01-01")), "weight": None,
        })

        # Deterministic prices per stock
        rng = np.random.default_rng(70000 + i)
        sigma = 0.008 + (i % 20) * 0.0014
        rets = rng.normal(0.0001, sigma, size=len(day_list))
        closes = np.round(12.0 * np.exp(np.cumsum(rets)), 4)
        vols = rng.integers(200_000, 4_000_000, size=len(day_list)).astype(np.float64)

        if perturb_after is not None:
            for k, d in enumerate(day_list):
                if d > perturb_after:
                    closes[k] = round(float(closes[k]) * 8.0, 4)

        keep_indices = []
        for k, d in enumerate(day_list):
            if drop_stock_on is not None and drop_stock_on == (i, d):
                continue
            keep_indices.append(k)

        opens_ns = np.asarray([_day_ns(day_list[k]) for k in keep_indices], dtype=np.int64)
        closes_ns = np.asarray([int(sessions[k]["close"]) for k in keep_indices], dtype=np.int64)
        c_arr = closes[keep_indices]
        v_arr = vols[keep_indices]
        key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
        series_store.write(
            key,
            {"time": opens_ns, "close_time": closes_ns, "open": c_arr, "high": c_arr * 1.01,
             "low": c_arr * 0.99, "close": c_arr, "volume": v_arr},
            source="baostock",
            fetched=[(int(opens_ns[0]), int(opens_ns[-1]) + 1)],
        )

        # Historical corporate action before 2026-05-29, plus optional future action after perturb_after
        act_rows = [{
            "exDate": str(_day_ns("2025-07-15")), "kind": "factor",
            "ratio": 1.0, "dividendFactor": 0.985, "knownAt": str(_day_ns("2025-07-15")),
        }]
        if perturb_after is not None and i == 0:
            next_d = next(d for d in day_list if d > perturb_after)
            act_rows.append({
                "exDate": str(_day_ns(next_d)), "kind": "factor",
                "ratio": 3.0, "dividendFactor": 0.6, "knownAt": str(_day_ns(next_d)),
            })
        actions_store.write(iid, act_rows, start=_day_ns("2024-01-01"), end=_day_ns("2026-06-20"),
                            source="baostock", revision=2 if (perturb_after and i == 0) else 1)

        # Shares outstanding
        sh_rows = [{"date": str(_day_ns("2025-09-30")), "shares": str((i + 2) * 100_000_000),
                    "kind": "outstanding", "knownAt": str(_day_ns("2025-10-30"))}]
        if perturb_after is not None and i == 0:
            next_d = next(d for d in day_list if d > perturb_after)
            sh_rows.append({"date": str(_day_ns(next_d)), "shares": str(999_000_000_000),
                            "kind": "outstanding", "knownAt": str(_day_ns(next_d))})
        shares_doc.write(iid, {"source": "baostock", "fetchedAt": _day_ns("2026-06-15"),
                               "rows": sh_rows, "revision": 2 if (perturb_after and i == 0) else 1})

        cls_market_rows.append({
            "stock": code, "scheme": "csrc", "level": "industry", "code": f"C{i % 5}",
            "name": industries_pool[i % len(industries_pool)],
            "knownAt": str(_day_ns("2025-03-31")),
        })

    members_doc.write(idx_id, {"source": "baostock", "fetchedAt": _day_ns("2026-06-15"),
                               "rows": member_rows, "revision": 5})
    for qday in ("2024-12-31", "2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31"):
        cls_doc.write(f"market-CN-{qday}", {
            "source": "baostock", "fetchedAt": _day_ns(qday),
            "rows": [{**r, "knownAt": str(_day_ns(qday))} for r in cls_market_rows],
            "revision": 1,
        })
    return {"indexId": idx_id, "stocks": stock_ids}


def _install_driver(root: Path) -> None:
    import sys
    driver_dir = root / "rec_m3a_driver"
    (driver_dir / "backend").mkdir(parents=True, exist_ok=True)
    (driver_dir / "talyx.module.json").write_text(json.dumps({
        "manifestVersion": 5, "id": "rec_m3a_driver", "name": "M3A Driver", "version": "0.1.0",
        "entries": {"backend": "backend.entry"},
        "requires": {"market": {}, "quant": {}},
    }), encoding="utf-8")
    (driver_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (driver_dir / "backend" / "entry.py").write_text(DRIVER_ENTRY, encoding="utf-8")
    sys.path.insert(0, str(root))
    try:
        write_contract(driver_dir)
    finally:
        sys.path.remove(str(root))


def test_m3a_platform_market_watch_end_to_end_and_future_invariance(tmp_path):
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        data_dir = tmp_path / "data"
        market_dir = data_dir / "modules" / "market"
        # Drop stock 0 on 2026-06-02 to simulate a 24/25 unknown data gap on 2026-06-02!
        seeded = _seed_synthetic_market(market_dir, n_stocks=25, drop_stock_on=(0, "2026-06-02"))

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
            baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-5165bcf4042e"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH, Channel.DECISION, Channel.SIMULATION}),
        ).to_dict()

        async with running(tmp_path, official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform:
            ws = await platform.workspace("m3a-platform")
            await platform.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)

            # Explicit small-pool test recipe (never bypasses formal lowvol-daily-v1)
            test_25 = {"recipeId": "test-lowvol-daily-25", "testExpectedConstituents": 25}

            # 1) Month-end 2026-05-29 (first observation)
            r1 = await platform.call("rec_m3a_driver.run_watch",
                                     {"bindingId": binding_id, "sessionDate": "2026-05-29", **test_25}, workspace=ws)
            assert r1["status"] == "published"
            assert r1["payload"]["universeCount"] == 25
            assert r1["payload"]["rankedCount"] == 25
            assert r1["payload"]["selectedCount"] == 20
            assert r1["payload"]["diff"]["first"] is True
            assert r1["payload"]["mode"] == "replay"
            assert r1["payload"]["validity"] == "historical"

            # 2) Cross-month 2026-06-01
            r2 = await platform.call("rec_m3a_driver.run_watch",
                                     {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25}, workspace=ws)
            assert r2["status"] == "published"
            assert r2["payload"]["diff"]["first"] is False
            assert r2["payload"]["diff"]["previousSessionDate"] == "2026-05-29"
            assert r2["payload"]["diff"]["historyGap"] is False

            # 3) 2026-06-02 has 24/25 unknown missing bar -> MUST BLOCK, zero false exits!
            r3 = await platform.call("rec_m3a_driver.run_watch",
                                     {"bindingId": binding_id, "sessionDate": "2026-06-02", **test_25}, workspace=ws)
            assert r3["status"] == "blocked"
            assert r3["published"] is False
            assert r3["snapshotId"] is None
            assert r3["falseExitsReported"] is False
            assert "coverage_unexplained" in r3["blockingCodes"]
            assert r3["lastValidSnapshot"]["snapshotId"] == r2["snapshotId"]

            # 4) 2026-06-03 recovers -> compares against 2026-06-01 across 1-day gap!
            r4 = await platform.call("rec_m3a_driver.run_watch",
                                     {"bindingId": binding_id, "sessionDate": "2026-06-03", **test_25}, workspace=ws)
            assert r4["status"] == "published"
            assert r4["payload"]["diff"]["previousSessionDate"] == "2026-06-01"
            assert r4["payload"]["diff"]["historyGap"] is True
            assert r4["payload"]["diff"]["gapTradingDays"] == ["2026-06-02"]

            # 5) Repeat 2026-06-01 -> idempotent reuse
            r2_rep = await platform.call("rec_m3a_driver.run_watch",
                                         {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25}, workspace=ws)
            assert r2_rep["snapshotId"] == r2["snapshotId"]
            assert r2_rep["reused"] is True
            assert r2_rep["resultDigest"] == r2["resultDigest"]

        # 6) G07 future perturbation: clone the exact Market directory (same identity.sqlite) and wildly perturb
        #    bars, corporate actions, and shares strictly AFTER 2026-06-01 -> must produce BIT-EXACT identical results!
        data_dir_2 = tmp_path / "data_perturbed"
        shutil.copytree(market_dir, data_dir_2 / "modules" / "market")
        m2 = data_dir_2 / "modules" / "market"
        cal = calendars.sessions("XSHG", date(2025, 2, 1), date(2026, 6, 15))
        sessions = cal["sessions"]
        future_sessions = [s for s in sessions if s["date"] > "2026-06-01"]
        s2_store = SeriesStore(m2)
        act2 = Actions(DocumentStore(m2, "actions"), s2_store)
        sh2 = DocumentStore(m2 / "research", "shares")
        for _i, _code, iid in seeded["stocks"]:
            key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
            f_opens = np.asarray([_day_ns(s["date"]) for s in future_sessions], dtype=np.int64)
            f_closes = np.asarray([int(s["close"]) for s in future_sessions], dtype=np.int64)
            wild = np.full(len(future_sessions), 999.99, dtype=np.float64)
            s2_store.write(
                key,
                {"time": f_opens, "close_time": f_closes, "open": wild, "high": wild * 1.1,
                 "low": wild * 0.9, "close": wild, "volume": np.full(len(future_sessions), 9e6)},
                source="baostock",
                fetched=[(int(f_opens[0]), int(f_opens[-1]) + 1)],
            )
        # Also inject a future 3:1 split & dividend and future share jump on 2026-06-02
        iid0 = seeded["stocks"][0][2]
        act_doc = act2.read(iid0)
        act2.write(
            iid0,
            [*act_doc["rows"], {"exDate": str(_day_ns("2026-06-02")), "kind": "factor",
                                "ratio": 3.0, "dividendFactor": 0.5, "knownAt": str(_day_ns("2026-06-02"))}],
            start=_day_ns("2024-01-01"), end=_day_ns("2026-06-20"), source="baostock", revision=9,
        )
        sh_doc = sh2.read(iid0)
        sh2.write(iid0, {
            **sh_doc, "revision": 9,
            "rows": [*sh_doc["rows"], {"date": str(_day_ns("2026-06-02")), "shares": "999999999999",
                                       "kind": "outstanding", "knownAt": str(_day_ns("2026-06-02"))}],
        })

        async with running(tmp_path / "p2", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir_2) as platform2:
            ws2 = await platform2.workspace("m3a-platform-perturbed")
            await platform2.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws2)
            r1_p = await platform2.call("rec_m3a_driver.run_watch",
                                        {"bindingId": binding_id, "sessionDate": "2026-05-29", **test_25},
                                        workspace=ws2)
            r2_p = await platform2.call("rec_m3a_driver.run_watch",
                                        {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                                        workspace=ws2)
            assert r1_p["payload"]["ranking"] == r1["payload"]["ranking"]
            assert r2_p["payload"]["ranking"] == r2["payload"]["ranking"]
            assert r2_p["payload"]["targets"] == r2["payload"]["targets"]

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)


def test_m3a1_platform_blocks_unfetched_factors_corrupt_bar_and_allows_verified_empty_factors(tmp_path):
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
            baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-5165bcf4042e"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
        ).to_dict()

        test_25 = {"recipeId": "test-lowvol-daily-25", "testExpectedConstituents": 25}

        # Case 1: Legitimate 0 corporate actions (proven fetched span + source) -> MUST PUBLISH
        data_ok = tmp_path / "data_ok"
        m_ok = data_ok / "modules" / "market"
        seeded_ok = _seed_synthetic_market(m_ok, n_stocks=25)
        iid0 = seeded_ok["stocks"][0][2]
        act_ok = Actions(DocumentStore(m_ok, "actions"), SeriesStore(m_ok))
        act_ok.write(iid0, [], start=_day_ns("2024-01-01"), end=_day_ns("2026-06-20"),
                     source="baostock", revision=0)

        async with running(tmp_path / "p_ok", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_ok) as platform_ok:
            ws = await platform_ok.workspace("m3a1-ok")
            await platform_ok.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)
            r_ok = await platform_ok.call("rec_m3a_driver.run_watch",
                                          {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                                          workspace=ws)
            assert r_ok["status"] == "published"
            assert r_ok["payload"]["dataQuality"]["expectedConstituentCount"] == 25
            assert r_ok["payload"]["dataQuality"]["declaredMemberTotal"] == 25
            assert r_ok["payload"]["dataQuality"]["activeConstituentCount"] == 25
            assert r_ok["payload"]["dataQuality"]["mappedConstituentCount"] == 25
            assert r_ok["payload"]["dataQuality"]["barCoveredCount"] == 25

        # Case 2: Unfetched actions (delete actions/<iid0>.json so Market returns empty spans & source=None) -> BLOCK!
        data_unfetched = tmp_path / "data_unfetched"
        shutil.copytree(m_ok, data_unfetched / "modules" / "market")
        (data_unfetched / "modules" / "market" / "actions" / f"{iid0}.json").unlink()

        async with running(tmp_path / "p_unf", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_unfetched) as platform_unf:
            ws2 = await platform_unf.workspace("m3a1-unf")
            await platform_unf.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws2)
            r_unf = await platform_unf.call("rec_m3a_driver.run_watch",
                                            {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                                            workspace=ws2)
            assert r_unf["status"] == "blocked"
            assert r_unf["published"] is False
            assert r_unf["snapshotId"] is None
            assert any(e["exclusionCode"] == "factors_coverage_unknown" for e in r_unf["exclusions"])

        # Case 3: Corrupt historical bar (close = -1.0 four trading days before 2026-06-01) -> BLOCK!
        data_badbar = tmp_path / "data_badbar"
        shutil.copytree(m_ok, data_badbar / "modules" / "market")
        m_bad = data_badbar / "modules" / "market"
        s_bad = SeriesStore(m_bad)
        cal = calendars.sessions("XSHG", date(2025, 2, 1), date(2026, 6, 1))
        bad_sess = cal["sessions"][-4]
        bad_open = np.asarray([_day_ns(bad_sess["date"])], dtype=np.int64)
        bad_close_t = np.asarray([int(bad_sess["close"])], dtype=np.int64)
        s_bad.write(
            SeriesKey(iid0, "ohlcv", "last", "regular", "1d"),
            {"time": bad_open, "close_time": bad_close_t,
             "open": np.asarray([10.0]), "high": np.asarray([10.5]),
             "low": np.asarray([9.5]), "close": np.asarray([-1.0]), "volume": np.asarray([500_000.0])},
            source="baostock",
            fetched=[(int(bad_open[0]), int(bad_open[0]) + 1)],
        )

        async with running(tmp_path / "p_bad", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_badbar) as platform_bad:
            ws3 = await platform_bad.workspace("m3a1-badbar")
            await platform_bad.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws3)
            r_bad = await platform_bad.call("rec_m3a_driver.run_watch",
                                            {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                                            workspace=ws3)
            assert r_bad["status"] == "blocked"
            assert r_bad["published"] is False
            assert r_bad["snapshotId"] is None
            assert any(e["exclusionCode"] == "invalid_historical_close" for e in r_bad["exclusions"])

        # Case 4: Synthetic MarketClient knownAt-filtered total bypass (24/24 returned while recipe expects 25) -> BLOCK!
        data_filtered = tmp_path / "data_filtered"
        shutil.copytree(m_ok, data_filtered / "modules" / "market")
        members_file = data_filtered / "modules" / "market" / "research" / "members" / f"{seeded_ok['indexId']}.json"
        mdoc = json.loads(members_file.read_text(encoding="utf-8"))
        mdoc["rows"][0]["knownAt"] = str(_day_ns("2026-06-02"))
        members_file.write_text(json.dumps(mdoc), encoding="utf-8")

        async with running(tmp_path / "p_filt", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_filtered) as platform_filt:
            ws4 = await platform_filt.workspace("m3a2-synth-filt")
            await platform_filt.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws4)
            r_filt = await platform_filt.call("rec_m3a_driver.run_watch",
                                              {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                                              workspace=ws4)
            assert r_filt["status"] == "blocked"
            assert r_filt["published"] is False and r_filt["snapshotId"] is None
            assert r_filt["falseExitsReported"] is False
            assert r_filt["dataQuality"]["expectedConstituentCount"] == 25
            assert r_filt["dataQuality"]["declaredMemberTotal"] == 24
            assert r_filt["dataQuality"]["receivedMemberCount"] == 24
            assert r_filt["dataQuality"]["activeConstituentCount"] == 24

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def test_m3a2_platform_real_marketclient_blocks_filtered_total_499_and_501(tmp_path):
    """M3-A.2 P0 real multi-process platform counterexample over formal MarketClient + formal LOWVOL_DAILY_V1.

    Uses ``run_m3a_replay.py``'s ``_snapshot_bounded_csi500_market`` to copy real CSI 500 Market data into an isolated
    directory, shifts the 2026-12-10 constituent record of ``002032.SZ`` to ``knownAt=2026-12-11`` (causing Market's
    ``research.py`` to filter it out and emit ``total=499``), and verifies formal ``lowvol-daily-v1`` blocks 499/499
    and 501/501 without publishing snapshots or emitting false exits, while preserving the valid 2026-12-09 snapshot.
    """
    replay_script = REPO / "output" / "recommendation-m3a" / "run_m3a_replay.py"
    prod_market = REPO / "data" / "store" / "modules" / "market"
    if not replay_script.is_file() or not (prod_market / "identity.sqlite").is_file():
        pytest.skip("local real CSI 500 Market store or replay helper not available")

    spec = importlib.util.spec_from_file_location("run_m3a_replay_m3a2", replay_script)
    assert spec is not None and spec.loader is not None
    replay_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay_mod)

    quota_path = prod_market / "baostock-quota.json"
    pre_quota_sha = _sha256_file(quota_path)
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        data_dir = tmp_path / "data"
        market_dir = data_dir / "modules" / "market"
        replay_mod._snapshot_bounded_csi500_market(market_dir, min_date="2026-06-01")
        members_path = market_dir / "research" / "members" / f"{replay_mod.CSI500_ID}.json"
        original_members_text = members_path.read_text(encoding="utf-8")

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
            baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-5165bcf4042e"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
        ).to_dict()

        # 1) Seed valid 2026-12-09 (normal 500/500) over formal lowvol-daily-v1 (no test override!)
        async with running(tmp_path / "p_valid", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform_ok:
            ws = await platform_ok.workspace("m3a2-real-p0")
            await platform_ok.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)
            r_1209 = await platform_ok.call("rec_m3a_driver.run_watch",
                                            {"bindingId": binding_id, "sessionDate": "2026-12-09"}, workspace=ws)
            assert r_1209["status"] == "published"
            assert r_1209["payload"]["dataQuality"]["expectedConstituentCount"] == 500
            assert r_1209["payload"]["dataQuality"]["declaredMemberTotal"] == 500
            assert r_1209["payload"]["dataQuality"]["activeConstituentCount"] == 500

        # 2) Shift 002032.SZ constituent record covering 2026-12-10 -> knownAt = 2026-12-11 (Market returns 499/499!)
        doc_499 = json.loads(original_members_text)
        d10_ns = _day_ns("2026-12-10")
        d11_ns = _day_ns("2026-12-11")
        shifted = 0
        for row in doc_499["rows"]:
            if row.get("code") == "002032.SZ":
                r_from = int(row["from"])
                r_until = int(row["until"]) if row.get("until") else None
                if r_from <= d10_ns and (r_until is None or r_until > d10_ns):
                    row["knownAt"] = str(d11_ns)
                    shifted += 1
        assert shifted == 1
        members_path.write_text(json.dumps(doc_499), encoding="utf-8")

        async with running(tmp_path / "p_499", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform_499:
            r_499 = await platform_499.call("rec_m3a_driver.run_watch",
                                            {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws)
            assert r_499["status"] == "blocked"
            assert r_499["published"] is False
            assert r_499["snapshotId"] is None
            assert r_499["falseExitsReported"] is False
            assert r_499["evidenceStatus"] == "blocked"
            assert r_499["dataQuality"]["status"] == "blocked"
            assert r_499["dataQuality"]["expectedConstituentCount"] == 500
            assert r_499["dataQuality"]["declaredMemberTotal"] == 499
            assert r_499["dataQuality"]["receivedMemberCount"] == 499
            assert r_499["dataQuality"]["activeConstituentCount"] == 499
            assert "coverage_unexplained" in r_499["blockingCodes"]
            assert r_499["lastValidSnapshot"]["snapshotId"] == r_1209["snapshotId"]
            assert r_499["lastValidSnapshot"]["sessionDate"] == "2026-12-09"

        # 3) Restore 002032.SZ and keep 1 extra retired CSI 500 constituent active on 2026-12-10 -> 501/501 MUST BLOCK!
        doc_501 = json.loads(original_members_text)
        active_on_d10 = {
            row["code"] for row in doc_501["rows"]
            if int(row["from"]) <= d10_ns and (row.get("until") is None or int(row["until"]) > d10_ns)
        }
        extra_row = next(
            row for row in doc_501["rows"]
            if row["code"] not in active_on_d10 and row.get("until") is not None
            and int(row["until"]) >= _day_ns("2026-06-01")
        )
        extra_row["until"] = None
        members_path.write_text(json.dumps(doc_501), encoding="utf-8")

        async with running(tmp_path / "p_501", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform_501:
            r_501 = await platform_501.call("rec_m3a_driver.run_watch",
                                            {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws)
            assert r_501["status"] == "blocked"
            assert r_501["published"] is False
            assert r_501["snapshotId"] is None
            assert r_501["falseExitsReported"] is False
            assert r_501["dataQuality"]["expectedConstituentCount"] == 500
            assert r_501["dataQuality"]["declaredMemberTotal"] == 501
            assert r_501["dataQuality"]["receivedMemberCount"] == 501
            assert r_501["dataQuality"]["activeConstituentCount"] == 501
            assert "coverage_unexplained" in r_501["blockingCodes"]
            assert r_501["lastValidSnapshot"]["snapshotId"] == r_1209["snapshotId"]

        driver_db = data_dir / "modules" / "rec_m3a_driver" / "recommendation.sqlite3"
        with Store(driver_db) as s:
            history = s.query_history(ws, channel=Channel.WATCH.value)
            assert len(history) == 1
            assert history[0]["snapshotId"] == r_1209["snapshotId"]
            assert history[0]["sessionDate"] == "2026-12-09"

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)
    assert _sha256_file(quota_path) == pre_quota_sha


def test_m3a3_platform_future_member_revision_reuses_and_real_revision_bumps(tmp_path):
    """M3-A.3 P1 platform test: adding a D+1 constituent (knownAt=D+1) bumps Market members revision;
    rerunning D over real MarketClient must reuse the original snapshot without nondeterministic error,
    while a real historical revision on D must publish a new auditable revisionNo=2.
    """
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        data_dir = tmp_path / "data"
        market_dir = data_dir / "modules" / "market"
        seeded = _seed_synthetic_market(market_dir, n_stocks=25)
        members_file = market_dir / "research" / "members" / f"{seeded['indexId']}.json"
        test_25 = {"recipeId": "test-lowvol-daily-25", "testExpectedConstituents": 25}

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
            baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-5165bcf4042e"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
        ).to_dict()

        # 1) Publish D = 2026-06-01
        async with running(tmp_path / "p1", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform1:
            ws = await platform1.workspace("m3a3-p1-future-member")
            await platform1.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)
            r1 = await platform1.call("rec_m3a_driver.run_watch",
                                      {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25}, workspace=ws)
            assert r1["status"] == "published"
            assert r1["reused"] is False
            assert r1["revisionNo"] == 1
            rev1 = r1["revisionsAudit"]["members"]

        # 2) Add a future-only constituent effective 2026-06-02 with knownAt=2026-06-02 and advance members revision
        mdoc = json.loads(members_file.read_text(encoding="utf-8"))
        mdoc["revision"] = int(mdoc.get("revision") or 1) + 1
        mdoc["rows"].append({
            "code": "609999.SH",
            "from": str(_day_ns("2026-06-02")),
            "until": None,
            "knownAt": str(_day_ns("2026-06-02")),
        })
        members_file.write_text(json.dumps(mdoc), encoding="utf-8")

        async with running(tmp_path / "p2", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform2:
            r_reuse = await platform2.call(
                "rec_m3a_driver.run_watch",
                {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                workspace=ws,
            )
            assert r_reuse["status"] == "published"
            assert r_reuse["reused"] is True
            assert r_reuse["revisionNo"] == 1
            assert r_reuse["snapshotId"] == r1["snapshotId"]
            assert r_reuse["manifestId"] == r1["manifestId"]
            assert r_reuse["requestKey"] == r1["requestKey"]
            assert r_reuse["resultDigest"] == r1["resultDigest"]
            assert r_reuse["revisionsAudit"]["members"] == rev1 + 1

        # 3) Genuine historical revision affecting D = 2026-06-01 (historical factor known on 2026-05-29) -> rev 2
        iid0 = seeded["stocks"][0][2]
        act = Actions(DocumentStore(market_dir, "actions"), SeriesStore(market_dir))
        old_act = act.read(iid0)
        act.write(
            iid0,
            [*old_act["rows"], {"exDate": str(_day_ns("2026-05-29")), "kind": "factor",
                                "ratio": 2.0, "dividendFactor": 1.0, "knownAt": str(_day_ns("2026-05-29"))}],
            start=_day_ns("2024-01-01"), end=_day_ns("2026-06-20"), source="baostock",
            revision=int(old_act.get("revision") or 0) + 1,
        )

        async with running(tmp_path / "p3", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform3:
            r2 = await platform3.call(
                "rec_m3a_driver.run_watch",
                {"bindingId": binding_id, "sessionDate": "2026-06-01", **test_25},
                workspace=ws,
            )
            assert r2["status"] == "published"
            assert r2["reused"] is False
            assert r2["revisionNo"] == 2
            assert r2["snapshotId"] != r1["snapshotId"]
            assert r2["requestKey"] != r1["requestKey"]

        driver_db = data_dir / "modules" / "rec_m3a_driver" / "recommendation.sqlite3"
        with Store(driver_db) as s:
            snaps = s.query_history(ws, channel=Channel.WATCH.value)
            assert {row["revisionNo"] for row in snaps} == {1, 2}

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)


def test_m3a3_p0_market_factor_known_at_loss_reproduction_evidence(tmp_path):
    """M3-A.4 P0 positive regression test (flipped from M3-A.3 reproduction evidence; full isolated platform).

    Verifies that after fixing Market ``actions.py`` / ``research.py``:
    1. ``market.read_research(data="factors", asOf="2026-12-10T15:00:00+08:00")`` excludes an injected
       ``kind="factor"`` row (``exDate=2026-12-09``, ``knownAt=2026-12-11``, ``ratio=2``) on ``002032.SZ``.
    2. ``market.read_research(data="factors", asOf="2026-12-11T15:00:00+08:00")`` returns that row with its
       original ``knownAt="2026-12-10T16:00:00Z"`` preserved (not overwritten to ``exDate`` ``2026-12-08T16:00:00Z``).
    3. Re-querying ``asOf="2026-12-10T15:00:00+08:00"`` after the ``2026-12-11`` query still excludes it (no cache leak).
    4. Running ``lowvol-daily-v1`` on ``2026-12-10`` stays ``published`` / ``verified`` with ``002032.SZ`` still rank #1,
       Top1 still ``002032.SZ``, and full ranking/Top20 100% identical to the unperturbed baseline.
    """
    replay_script = REPO / "output" / "recommendation-m3a" / "run_m3a_replay.py"
    prod_market = REPO / "data" / "store" / "modules" / "market"
    if not replay_script.is_file() or not (prod_market / "identity.sqlite").is_file():
        pytest.skip("local real CSI 500 Market store or replay helper not available")

    spec = importlib.util.spec_from_file_location("run_m3a_replay_m3a3_p0", replay_script)
    assert spec is not None and spec.loader is not None
    replay_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay_mod)

    quota_path = prod_market / "baostock-quota.json"
    pre_quota_sha = _sha256_file(quota_path)
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        data_dir = tmp_path / "data"
        market_dir = data_dir / "modules" / "market"
        replay_mod._snapshot_bounded_csi500_market(market_dir, min_date="2026-06-01")

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
            baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-5165bcf4042e"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
        ).to_dict()

        async with running(tmp_path / "p_base", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform_base:
            ws = await platform_base.workspace("m3a3-p0-base")
            await platform_base.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)
            r_base = await platform_base.call(
                "rec_m3a_driver.run_watch", {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws,
            )
            supor_base = next(r for r in r_base["payload"]["ranking"] if r["symbol"] == "002032.SZ")
            supor_iid = supor_base["instrumentId"]
            assert supor_base["rank"] == 1
            assert r_base["payload"]["targets"][0]["symbol"] == "002032.SZ"

        data_dir_inj = tmp_path / "data_inj"
        shutil.copytree(market_dir, data_dir_inj / "modules" / "market")
        m_inj = data_dir_inj / "modules" / "market"
        act = Actions(DocumentStore(m_inj, "actions"), SeriesStore(m_inj))
        old_doc = act.read(supor_iid)
        act.write(
            supor_iid,
            [*old_doc["rows"], {
                "exDate": str(_day_ns("2026-12-09")),
                "knownAt": str(_day_ns("2026-12-11")),
                "kind": "factor",
                "ratio": 2.0,
                "dividendFactor": 1.0,
            }],
            start=_day_ns("2024-01-01"), end=_day_ns("2026-12-20"),
            source=old_doc.get("source") or "baostock",
            revision=int(old_doc.get("revision") or 0) + 1,
        )

        async with running(tmp_path / "p_inj", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir_inj) as platform_inj:
            ws2 = await platform_inj.workspace("m3a3-p0-inj")
            await platform_inj.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws2)
            # Public Market API excludes future-known factor at 2026-12-10
            fac_d = await platform_inj.call(
                "market.read_research",
                {
                    "data": "factors",
                    "symbols": [supor_iid],
                    "start": "2026-12-01",
                    "end": "2026-12-15",
                    "asOf": "2026-12-10T15:00:00+08:00",
                    "fill": "none",
                },
                workspace=ws2,
            )
            cols_d = [c["name"] for c in fac_d["columns"]]
            rows_d = [dict(zip(cols_d, row, strict=True)) for row in fac_d["rows"]]
            assert [r for r in rows_d if r["exDate"] == "2026-12-09"] == []

            # At 2026-12-11, the factor is visible with its original knownAt preserved (NOT exDate 2026-12-08T16:00:00Z)
            fac_d1 = await platform_inj.call(
                "market.read_research",
                {
                    "data": "factors",
                    "symbols": [supor_iid],
                    "start": "2026-12-01",
                    "end": "2026-12-15",
                    "asOf": "2026-12-11T15:00:00+08:00",
                    "fill": "none",
                },
                workspace=ws2,
            )
            cols_d1 = [c["name"] for c in fac_d1["columns"]]
            rows_d1 = [dict(zip(cols_d1, row, strict=True)) for row in fac_d1["rows"]]
            visible_d1 = [r for r in rows_d1 if r["exDate"] == "2026-12-09"]
            assert len(visible_d1) == 1
            assert visible_d1[0]["knownAt"] == "2026-12-10T16:00:00Z"
            assert visible_d1[0]["basis"] == "source"

            # Re-querying 2026-12-10 after 2026-12-11 still excludes it (no cache pollution)
            fac_d_again = await platform_inj.call(
                "market.read_research",
                {
                    "data": "factors",
                    "symbols": [supor_iid],
                    "start": "2026-12-01",
                    "end": "2026-12-15",
                    "asOf": "2026-12-10T15:00:00+08:00",
                    "fill": "none",
                },
                workspace=ws2,
            )
            cols_d2 = [c["name"] for c in fac_d_again["columns"]]
            rows_d2 = [dict(zip(cols_d2, row, strict=True)) for row in fac_d_again["rows"]]
            assert [r for r in rows_d2 if r["exDate"] == "2026-12-09"] == []

            r_inj = await platform_inj.call(
                "rec_m3a_driver.run_watch", {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws2,
            )
            supor_inj = next(r for r in r_inj["payload"]["ranking"] if r["symbol"] == "002032.SZ")
            assert r_inj["status"] == "published"
            assert r_inj["evidenceStatus"] == "verified"
            assert supor_inj["rank"] == 1
            assert r_inj["payload"]["targets"][0]["symbol"] == "002032.SZ"
            assert r_inj["payload"]["ranking"] == r_base["payload"]["ranking"]
            assert r_inj["payload"]["targets"] == r_base["payload"]["targets"]

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)
    assert _sha256_file(quota_path) == pre_quota_sha


def test_m3a4_p0_a_supor_missing_known_at_blocks_without_mutating_baseline(tmp_path):
    """Handover A exact reproduction on isolated CSI 500 copy (Supor 002032.SZ, 2026-12-10).

    1. Publish baseline on 2026-12-10 (002032.SZ rank #1) in an isolated workspace/binding/DB.
    2. Stop isolated process; mutate ONLY 002032.SZ's 2026-05-28 (`exDate=1779897600000000000`)
       cash_dividend and factor rows to `knownAt=None` (revision + 1).
    3. Restart isolated process reusing the SAME workspace, binding, and DB:
       - `market.read_research(data="factors", ...)` returns `rows=[]` and `meta[0].problem.code == "no_data"`.
       - Re-running 2026-12-10 returns `blocked`, `published=False`, `snapshotId=None`,
         `falseExitsReported=False`, and leaves baseline rev 1 snapshot untouched (no rev 2).
    4. Also verify same-day partial missing (only `factor.knownAt=None`) blocks identically.
    """
    replay_script = REPO / "output" / "recommendation-m3a" / "run_m3a_replay.py"
    prod_market = REPO / "data" / "store" / "modules" / "market"
    if not replay_script.is_file() or not (prod_market / "identity.sqlite").is_file():
        pytest.skip("local real CSI 500 Market store or replay helper not available")

    spec = importlib.util.spec_from_file_location("run_m3a_replay_m3a4_a", replay_script)
    assert spec is not None and spec.loader is not None
    replay_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay_mod)

    quota_path = prod_market / "baostock-quota.json"
    pre_quota_sha = _sha256_file(quota_path)
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        data_dir = tmp_path / "data"
        market_dir = data_dir / "modules" / "market"
        replay_mod._snapshot_bounded_csi500_market(market_dir, min_date="2026-06-01")

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="eee4c390-00c0-40c4-b8d1-bdebdadcb27f",
            baseline_run_id="run-33d4c144c9af46a9b674ed26229548e5",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-5165bcf4042e"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
        ).to_dict()

        async with running(tmp_path / "p1", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform1:
            ws = await platform1.workspace("m3a4-a-supor")
            await platform1.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)
            r_base = await platform1.call(
                "rec_m3a_driver.run_watch", {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws,
            )
            assert r_base["status"] == "published"
            assert r_base["evidenceStatus"] == "verified"
            assert r_base["revisionNo"] == 1
            supor_base = next(r for r in r_base["payload"]["ranking"] if r["symbol"] == "002032.SZ")
            supor_iid = supor_base["instrumentId"]
            assert supor_base["rank"] == 1
            base_snap_id = r_base["snapshotId"]
            base_digest = r_base["resultDigest"]

            fac_base = await platform1.call(
                "market.read_research",
                {
                    "data": "factors", "symbols": [supor_iid],
                    "start": "2025-10-24", "end": "2026-12-10",
                    "asOf": "2026-12-10T15:00:00+08:00", "fill": "none",
                },
                workspace=ws,
            )
            assert fac_base["meta"][0]["problem"] is None
            assert len(fac_base["rows"]) >= 1

        # Mutate ONLY Supor's 2026-05-28 rows to knownAt=None (all missing on that exDate)
        actions_doc_store = DocumentStore(market_dir, "actions")
        orig_doc = actions_doc_store.read(supor_iid)
        assert orig_doc is not None
        target_ex = "1779897600000000000"  # 2026-05-28 00:00+08:00
        mutated_rows = []
        touched = 0
        for row in orig_doc["rows"]:
            if str(row["exDate"]) == target_ex and row["kind"] in ("cash_dividend", "factor"):
                mutated_rows.append({**row, "knownAt": None})
                touched += 1
            else:
                mutated_rows.append(dict(row))
        assert touched == 2
        actions_doc_store.write(supor_iid, {**orig_doc, "rows": mutated_rows, "revision": int(orig_doc["revision"]) + 1})

        # Restart isolated process reusing SAME data_dir (same workspace, binding, recommendation DB)
        async with running(tmp_path / "p2", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform2:
            fac_missing = await platform2.call(
                "market.read_research",
                {
                    "data": "factors", "symbols": [supor_iid],
                    "start": "2025-10-24", "end": "2026-12-10",
                    "asOf": "2026-12-10T15:00:00+08:00", "fill": "none",
                },
                workspace=ws,
            )
            assert fac_missing["rows"] == []
            assert fac_missing["meta"][0]["problem"] is not None
            assert fac_missing["meta"][0]["problem"]["code"] == "no_data"

            r_blocked = await platform2.call(
                "rec_m3a_driver.run_watch", {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws,
            )
            assert r_blocked["status"] == "blocked"
            assert r_blocked["published"] is False
            assert r_blocked["snapshotId"] is None
            assert r_blocked["falseExitsReported"] is False
            supor_excl = [e for e in r_blocked["exclusions"] if e["instrumentId"] == supor_iid]
            assert len(supor_excl) == 1
            assert supor_excl[0]["exclusionCode"] == "factors_error"
            assert supor_excl[0]["evidence"]["problem"]["code"] == "no_data"

        # Same-day partial missing: only factor.knownAt=None, cash_dividend keeps valid knownAt
        partial_rows = []
        for row in orig_doc["rows"]:
            if str(row["exDate"]) == target_ex and row["kind"] == "factor":
                partial_rows.append({**row, "knownAt": None})
            else:
                partial_rows.append(dict(row))
        actions_doc_store.write(supor_iid, {**orig_doc, "rows": partial_rows, "revision": int(orig_doc["revision"]) + 2})

        async with running(tmp_path / "p3", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as platform3:
            r_partial = await platform3.call(
                "rec_m3a_driver.run_watch", {"bindingId": binding_id, "sessionDate": "2026-12-10"}, workspace=ws,
            )
            assert r_partial["status"] == "blocked"
            assert r_partial["published"] is False
            assert r_partial["snapshotId"] is None
            assert r_partial["falseExitsReported"] is False

        # Verify Recommendation DB still holds ONLY rev 1, byte-identical to baseline
        rec_store = Store(data_dir / "modules" / "rec_m3a_driver" / "recommendation.sqlite3")
        hist = rec_store.query_history(ws, binding_id=binding_id, date_from=date(2026, 12, 10),
                                       date_to=date(2026, 12, 10), channel="watch", mode="replay", limit=10)
        assert len(hist) == 1
        assert hist[0]["snapshotId"] == base_snap_id
        assert hist[0]["revisionNo"] == 1
        stored = rec_store.get_snapshot(ws, base_snap_id)
        assert stored["resultDigest"] == base_digest
        assert stored["payload"]["ranking"] == r_base["payload"]["ranking"]

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)
    assert _sha256_file(quota_path) == pre_quota_sha


def test_m3a4_p0_a_synthetic_four_control_groups_end_to_end(tmp_path):
    """Handover A self-contained multi-process platform test covering all 4 control groups end-to-end:
    1) collected & genuinely empty actions (rows=[]), 2) legitimate late-known, 3) same-day partial missing,
    4) all missing — through formal MarketClient + run_watch_day_async."""
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        data_dir = tmp_path / "data"
        market_dir = data_dir / "modules" / "market"
        seeded = _seed_synthetic_market(market_dir, n_stocks=25)
        target_iid = seeded["stocks"][0][2]
        empty_iid = seeded["stocks"][1][2]
        late_iid = seeded["stocks"][2][2]

        # Stock 1: collected & genuinely no corporate actions (empty rows, valid spans/source)
        act_store = DocumentStore(market_dir, "actions")
        d_empty = act_store.read(empty_iid)
        act_store.write(empty_iid, {**d_empty, "rows": [], "revision": int(d_empty["revision"]) + 1})

        # Stock 2: legitimate late-known event on 2026-05-28, known on 2026-06-02 (> D=2026-06-01)
        d_late = act_store.read(late_iid)
        act_store.write(late_iid, {
            **d_late,
            "rows": [
                *d_late["rows"],
                {"exDate": str(_day_ns("2026-05-28")), "knownAt": str(_day_ns("2026-06-02")),
                 "kind": "factor", "ratio": 2.0, "dividendFactor": 1.0, "sourceId": "baostock"},
            ],
            "revision": int(d_late["revision"]) + 1,
        })

        binding_id = str(uuid.uuid4())
        binding_cfg = BindingConfig(
            binding_id=binding_id,
            object_id="syn-m3a4-a-controls",
            baseline_run_id="run-syn-m3a4-a",
            source_digest="s", params_digest="p", settings_digest="st", engine_identity="py313",
            adapter_kind=AdapterKind.RANKED_TARGETS,
            signal_pins=(SignalPin("signal", "ver-syn"),),
            market="CN", timezone="Asia/Shanghai",
            channels=frozenset({Channel.WATCH}),
        ).to_dict()

        # Baseline with genuinely-empty stock + legitimate late-known stock -> MUST PUBLISH & VERIFY
        async with running(tmp_path / "p_base", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as p_base:
            ws = await p_base.workspace("m3a4-a-syn")
            await p_base.call("rec_m3a_driver.setup_binding", {"config": binding_cfg}, workspace=ws)
            r_base = await p_base.call(
                "rec_m3a_driver.run_watch",
                {"bindingId": binding_id, "sessionDate": "2026-06-01",
                 "recipeId": "lowvol-daily-syn25", "testExpectedConstituents": 25},
                workspace=ws,
            )
            assert r_base["status"] == "published"
            assert r_base["evidenceStatus"] == "verified"
            ranked_ids = {r["instrumentId"] for r in r_base["payload"]["ranking"]}
            assert empty_iid in ranked_ids and late_iid in ranked_ids
            base_snap_id = r_base["snapshotId"]

        # Same-day partial missing on target_iid (2025-07-15 has cash_dividend valid + factor knownAt=None)
        d_target = act_store.read(target_iid)
        act_store.write(target_iid, {
            **d_target,
            "rows": [
                {"exDate": str(_day_ns("2025-07-15")), "knownAt": str(_day_ns("2025-07-15")),
                 "kind": "cash_dividend", "amount": "0.5", "sourceId": "baostock"},
                {"exDate": str(_day_ns("2025-07-15")), "knownAt": None,
                 "kind": "factor", "ratio": 1.0, "dividendFactor": 0.985, "sourceId": "baostock"},
            ],
            "revision": int(d_target["revision"]) + 1,
        })
        async with running(tmp_path / "p_partial", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as p_partial:
            r_partial = await p_partial.call(
                "rec_m3a_driver.run_watch",
                {"bindingId": binding_id, "sessionDate": "2026-06-01",
                 "recipeId": "lowvol-daily-syn25", "testExpectedConstituents": 25},
                workspace=ws,
            )
            assert r_partial["status"] == "blocked"
            assert r_partial["published"] is False and r_partial["snapshotId"] is None
            assert r_partial["falseExitsReported"] is False

        # All missing on target_iid (both rows have knownAt=None)
        act_store.write(target_iid, {
            **d_target,
            "rows": [
                {"exDate": str(_day_ns("2025-07-15")), "knownAt": None,
                 "kind": "cash_dividend", "amount": "0.5", "sourceId": "baostock"},
                {"exDate": str(_day_ns("2025-07-15")), "knownAt": None,
                 "kind": "factor", "ratio": 1.0, "dividendFactor": 0.985, "sourceId": "baostock"},
            ],
            "revision": int(d_target["revision"]) + 2,
        })
        async with running(tmp_path / "p_all", official_root=mod_root,
                           wait=("market", "quant", "recommendation", "rec_m3a_driver"),
                           data_dir=data_dir) as p_all:
            r_all = await p_all.call(
                "rec_m3a_driver.run_watch",
                {"bindingId": binding_id, "sessionDate": "2026-06-01",
                 "recipeId": "lowvol-daily-syn25", "testExpectedConstituents": 25},
                workspace=ws,
            )
            assert r_all["status"] == "blocked"
            assert r_all["published"] is False and r_all["snapshotId"] is None
            assert r_all["falseExitsReported"] is False

        # Baseline rev 1 remains the sole snapshot in the recommendation DB
        rec_store = Store(data_dir / "modules" / "rec_m3a_driver" / "recommendation.sqlite3")
        hist = rec_store.query_history(ws, binding_id=binding_id, date_from=date(2026, 6, 1),
                                       date_to=date(2026, 6, 1), channel="watch", mode="replay", limit=10)
        assert len(hist) == 1 and hist[0]["snapshotId"] == base_snap_id

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)


def test_m3a4_p0_b_preannounced_dividend_future_close_invariance_multiprocess(tmp_path):
    """Handover B exact reproduction via real multi-process `market.read_research` (`fill="none"`).

    Pre-announced cash dividend (amount=1.0, knownAt=2026-06-01 00:00+08:00, exDate=2026-06-03 00:00+08:00):
    - When 2026-06-02 close is 10, 20, or missing, querying `data="factors"` at `asOf=2026-06-01T15:00:00+08:00`
      (with wide `end="2026-06-05"` AND without `end`) returns identical empty rows and `problem=None`.
    - At `D+2` (`asOf=2026-06-03T15:00:00+08:00`), variants return 0.9, 0.95, and `problem.code="no_data"`.
    - Re-querying `D` after `D+2` (`D -> D+2 -> D`) stays empty with `problem=None`.
    - Raw `data="actions"` at `D` still surfaces the pre-announced dividend.
    """
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        mod_root = tmp_path / "modules"
        mod_root.mkdir(parents=True, exist_ok=True)
        for name in ("market", "quant", "recommendation"):
            (mod_root / name).symlink_to(REPO / "modules" / name, target_is_directory=True)
        _install_driver(mod_root)

        async def run_one(tag: str, close_0602: float | None):
            data_dir = tmp_path / f"data_{tag}"
            market_dir = data_dir / "modules" / "market"
            drop = (0, "2026-06-02") if close_0602 is None else None
            seeded = _seed_synthetic_market(market_dir, n_stocks=3, drop_stock_on=drop)
            iid = seeded["stocks"][0][2]
            series_store = SeriesStore(market_dir)
            key = SeriesKey(iid, "ohlcv", "last", "regular", "1d")
            raw = series_store.read(key)
            day_0602 = _day_ns("2026-06-02")
            if close_0602 is None:
                # Truncate stored bars and spans at 2026-06-01 so 06-02 reference price is genuinely uncollected
                before_mask = raw["time"] < day_0602
                trimmed = {k: v[before_mask] for k, v in raw.items()}
                shutil.rmtree(series_store.directory(key))
                SeriesStore(market_dir).write(
                    key, trimmed, source="baostock",
                    fetched=[(int(trimmed["time"][0]), int(trimmed["close_time"][-1]))],
                )
            else:
                idx = int(np.where(raw["time"] == day_0602)[0][0])
                updated = {k: v.copy() for k, v in raw.items()}
                for col in ("open", "high", "low", "close"):
                    updated[col][idx] = close_0602
                series_store.write(key, updated, source="baostock",
                                   fetched=[(int(updated["time"][0]), int(updated["time"][-1]) + 1)])

            # Replace stock 0's actions with ONLY the pre-announced cash dividend (1.0, known 06-01, ex 06-03)
            act_docs = DocumentStore(market_dir, "actions")
            act_docs.write(iid, {
                "revision": 2,
                "spans": [[_day_ns("2024-01-01"), _day_ns("2026-06-20"), "have"]],
                "source": "yahoo",
                "rows": [{
                    "exDate": str(_day_ns("2026-06-03")),
                    "knownAt": str(_day_ns("2026-06-01")),
                    "kind": "cash_dividend",
                    "amount": "1.0",
                    "sourceId": "yahoo",
                }],
            })

            async with running(tmp_path / f"p_{tag}", official_root=mod_root,
                               wait=("market",), data_dir=data_dir) as platform:
                ws = await platform.workspace(f"m3a4-b-{tag}")
                # D (wide end)
                d_wide = await platform.call(
                    "market.read_research",
                    {
                        "data": "factors", "symbols": [iid],
                        "start": "2026-05-29", "end": "2026-06-05",
                        "asOf": "2026-06-01T15:00:00+08:00", "fill": "none",
                    },
                    workspace=ws,
                )
                assert d_wide["rows"] == [] and d_wide["meta"][0]["problem"] is None

                # D (no end)
                d_no_end = await platform.call(
                    "market.read_research",
                    {
                        "data": "factors", "symbols": [iid],
                        "start": "2026-05-29",
                        "asOf": "2026-06-01T15:00:00+08:00", "fill": "none",
                    },
                    workspace=ws,
                )
                assert d_no_end["rows"] == [] and d_no_end["meta"][0]["problem"] is None

                # Raw actions query at D still returns the pre-announced dividend
                raw_act = await platform.call(
                    "market.read_research",
                    {
                        "data": "actions", "symbols": [iid],
                        "start": "2026-05-29", "end": "2026-06-05",
                        "asOf": "2026-06-01T15:00:00+08:00", "fill": "none",
                    },
                    workspace=ws,
                )
                assert len(raw_act["rows"]) == 1

                # D+2 (06-03)
                d2 = await platform.call(
                    "market.read_research",
                    {
                        "data": "factors", "symbols": [iid],
                        "start": "2026-05-29", "end": "2026-06-05",
                        "asOf": "2026-06-03T15:00:00+08:00", "fill": "none",
                    },
                    workspace=ws,
                )
                if close_0602 is None:
                    assert d2["rows"] == []
                    assert d2["meta"][0]["problem"] is not None
                    assert d2["meta"][0]["problem"]["code"] == "no_data"
                else:
                    assert d2["meta"][0]["problem"] is None
                    cols = [c["name"] for c in d2["columns"]]
                    rows = [dict(zip(cols, r, strict=True)) for r in d2["rows"]]
                    assert len(rows) == 1
                    assert rows[0]["exDate"] == "2026-06-03"
                    assert rows[0]["basis"] == "computed"
                    assert pytest.approx(float(rows[0]["dividendFactor"])) == 1.0 - 1.0 / close_0602
                    assert rows[0]["knownAt"] == "2026-06-02T07:00:00Z"

                # D -> D+2 -> D (re-query D after D+2)
                d_again = await platform.call(
                    "market.read_research",
                    {
                        "data": "factors", "symbols": [iid],
                        "start": "2026-05-29", "end": "2026-06-05",
                        "asOf": "2026-06-01T15:00:00+08:00", "fill": "none",
                    },
                    workspace=ws,
                )
                assert d_again["rows"] == [] and d_again["meta"][0]["problem"] is None
                return d_wide["rows"], d_no_end["rows"]

        r10 = await run_one("p10", 10.0)
        r20 = await run_one("p20", 20.0)
        rmiss = await run_one("pmiss", None)
        assert r10 == r20 == rmiss == ([], [])

    try:
        run(scenario())
    finally:
        restore_proxy_env(saved_proxy)
