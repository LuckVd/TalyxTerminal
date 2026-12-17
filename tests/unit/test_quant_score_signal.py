"""quant.score_signal: lightweight read-only scoring over the unified signal engine.

Covers formula + code modes, forced fill="none" Market reads, future perturbation bit-exactness,
frozenSpec locking and missing-input reporting with an in-process Market (no network, no Host).
"""
from __future__ import annotations

import asyncio
import copy
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from modules.market.backend import calendars
from modules.market.backend.store import SeriesKey
from modules.quant.backend import edit_files
from modules.quant.backend.object_routes import Services, handle_actions
from modules.quant.backend.work_records import WorkRecords
from tests.unit.test_quant_b3_ui_projections import _LocalCtx
from tests.unit.test_quant_freeze_repair import LocalMarket
from vocabulary.instruments import ohlcv_series


class _MarketCtx(_LocalCtx):
    def __init__(self, root: Path, market: LocalMarket, workspace: str = "ws-quant-score"):
        super().__init__(root, workspace_id=workspace)
        self.market = market
        self.calls: list[tuple[str, dict]] = []

    async def call(self, name, args, **kwargs):
        assert name != "market.fetch", "score_signal must never start a market download"
        if name.startswith("market."):
            self.calls.append((name, copy.deepcopy(args)))
            return await self.market.call(name, args)
        raise AssertionError(name)

    async def hand_over(self, path, name, *, move=False):
        return await self.market.hand_over(path, name, move=move)


def _seed_series(market: LocalMarket, inst, times: np.ndarray, closes: np.ndarray) -> None:
    series = ohlcv_series(inst, "1d", adjustment="raw")
    key = SeriesKey(inst.instrumentId, "ohlcv", "last", series.sessionScope, "1d")
    close_time = calendars.session_closes("XSHG", calendars.trading_day("XSHG", times))
    values = {field: np.asarray(closes, dtype=float) for field in ("open", "high", "low", "close")}
    market.market.store.write(
        key,
        {"time": np.asarray(times, dtype=np.int64), "close_time": close_time,
         **values, "volume": np.full(len(times), 1000.0)},
        fetched=[(int(times[0]), int(close_time[-1]))],
    )


def _setup(tmp_path: Path):
    market = LocalMarket(tmp_path / "market")
    ctx = _MarketCtx(tmp_path / "ctx", market)
    records = WorkRecords(ctx.data_dir)
    services = Services(ctx, records)
    handle_actions(ctx, services)
    sessions = calendars.sessions("XSHG", date(2024, 1, 2), date(2025, 4, 30))["sessions"]
    day_list = sorted(row["date"] for row in sessions)
    days = np.array(day_list, dtype="datetime64[D]")
    times = calendars.local_midnight("XSHG", days)
    instruments = []
    for i in range(4):
        inst = market.listing(
            10 + i, venueId="CN", symbol=f"60000{i}.SH", displaySymbol=f"60000{i}.SH",
            calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
        )
        drift = 1.0 + 0.0004 * (i + 1)
        closes = 10.0 + i * 5.0 + np.arange(len(times), dtype=float) * 0.1 * drift
        _seed_series(market, inst, times, closes)
        instruments.append((inst, closes))
    session_iso = day_list[-5]
    return market, ctx, records, services, instruments, times, session_iso, day_list


def _teardown(market, records, services):
    asyncio.run(services.close())
    records.close()
    asyncio.run(market.market.close())


def _symbols():
    return ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]


def test_score_signal_formula_and_code_modes_force_fill_none(tmp_path):
    market, ctx, records, services, _instruments, _times, session_iso, _days = _setup(tmp_path)
    try:
        async def scenario():
            formula_obj = services.store.create({
                "kind": "signal", "name": "Momentum 20", "mode": "formula",
                "formula": "CSRank($close / Ref($close, 20) - 1)",
                "data": {"symbols": _symbols()},
            }, workspace_id=ctx.workspace())
            result = await ctx.handlers["score_signal"](
                {"objectId": formula_obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            assert result["mode"] == "formula"
            assert result["sessionDate"] == session_iso
            assert result["universeCount"] == 4 and result["scoredCount"] == 4
            assert len(result["rows"]) == 4
            assert all(row["eligible"] and row["score"] is not None for row in result["rows"])
            assert all(row["rawScore"] is not None for row in result["rows"])
            assert result["inputDigest"] and result["settingsDigest"] and result["projectDigest"]
            # Every Market read in this scoring path must be read-only.
            reads = [(name, args) for name, args in ctx.calls
                     if name in {"market.read_series", "market.read_research"}]
            assert reads, "scoring should have read local Market data"
            assert all(args.get("fill") == "none" for _name, args in reads), reads
            assert all(name != "market.fetch" for name, _args in ctx.calls)

            code = (
                "def compute(data):\n"
                "    return data.close / data.close.shift(5) - 1\n"
            )
            code_obj = services.store.create({
                "kind": "signal", "name": "Code momentum", "mode": "code", "code": code,
                "data": {"symbols": _symbols()},
            }, workspace_id=ctx.workspace())
            code_result = await ctx.handlers["score_signal"](
                {"objectId": code_obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            assert code_result["mode"] == "code"
            assert code_result["scoredCount"] == 4
            assert all(row["eligible"] and row["score"] is not None for row in code_result["rows"])
            assert code_result["inputDigest"] != result["inputDigest"]

        asyncio.run(scenario())
    finally:
        _teardown(market, records, services)


def test_score_signal_future_perturbation_is_bit_exact(tmp_path):
    market, ctx, records, services, instruments, times, session_iso, day_list = _setup(tmp_path)
    try:
        async def scenario():
            obj = services.store.create({
                "kind": "signal", "name": "Momentum 20", "mode": "formula",
                "formula": "CSRank($close / Ref($close, 20) - 1)",
                "data": {"symbols": _symbols()},
            }, workspace_id=ctx.workspace())
            first = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            # Perturb every bar strictly after session_iso in the local Market store.
            cutoff = day_list.index(session_iso)
            for inst, closes in instruments:
                changed = np.asarray(closes, dtype=float).copy()
                changed[cutoff + 1:] *= 3.7
                changed[cutoff + 1:] += 50.0
                _seed_series(market, inst, times, changed)
            second = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            assert second["inputDigest"] == first["inputDigest"]
            assert [(r["instrumentId"], r["rawScore"], r["score"]) for r in second["rows"]] == \
                   [(r["instrumentId"], r["rawScore"], r["score"]) for r in first["rows"]]

        asyncio.run(scenario())
    finally:
        _teardown(market, records, services)


def test_score_signal_frozen_spec_ignores_quant_draft_changes(tmp_path):
    market, ctx, records, services, _instruments, _times, session_iso, _days = _setup(tmp_path)
    try:
        async def scenario():
            obj = services.store.create({
                "kind": "signal", "name": "Frozen momentum", "mode": "formula",
                "formula": "CSRank($close / Ref($close, 20) - 1)",
                "data": {"symbols": _symbols()},
            }, workspace_id=ctx.workspace())
            frozen = {
                "mode": obj["mode"],
                "formula": obj["settings"]["formula"],
                "codeSource": None,
                "settings": copy.deepcopy(obj["settings"]),
                "version": obj["version"],
                "projectDigest": edit_files.project_digest(obj),
            }
            original = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80,
                 "frozenSpec": frozen}, None,
            )
            # Editing the Quant draft must not move the frozen snapshot's result.
            updated = services.store.update(obj["id"], {"formula": "CSRank($volume)"})
            assert updated["version"] == obj["version"] + 1
            locked = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80,
                 "frozenSpec": frozen}, None,
            )
            assert locked["inputDigest"] == original["inputDigest"]
            assert [(r["rawScore"], r["score"]) for r in locked["rows"]] == \
                   [(r["rawScore"], r["score"]) for r in original["rows"]]
            assert locked["version"] == frozen["version"]
            assert locked["projectDigest"] == frozen["projectDigest"]
            draft = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            assert draft["inputDigest"] != original["inputDigest"]
            # expectedProjectDigest mismatch is refused instead of silently scoring a changed draft.
            with pytest.raises(Exception) as mismatch:
                await ctx.handlers["score_signal"](
                    {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80,
                     "expectedProjectDigest": "0" * 64}, None,
                )
            assert getattr(mismatch.value, "code", None) == "conflict"

        asyncio.run(scenario())
    finally:
        _teardown(market, records, services)


def test_score_signal_reports_missing_bar_on_session(tmp_path):
    market, ctx, records, services, _instruments, times, session_iso, day_list = _setup(tmp_path)
    try:
        # A stock that has history but no bar on the target session date.
        cutoff = day_list.index(session_iso)
        late_inst = market.listing(
            99, venueId="CN", symbol="600099.SH", displaySymbol="600099.SH",
            calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
        )
        _seed_series(market, late_inst, times[:cutoff], np.linspace(20.0, 30.0, cutoff))

        async def scenario():
            obj = services.store.create({
                "kind": "signal", "name": "Missing bar", "mode": "formula",
                "formula": "CSRank($close / Ref($close, 20) - 1)",
                "data": {"symbols": [*_symbols(), "600099.SH"]},
            }, workspace_id=ctx.workspace())
            result = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            missing = {item["symbol"]: item for item in result["missingStocks"]}
            assert "600099.SH" in missing
            assert "bars" in missing["600099.SH"]["fields"]
            row = next(r for r in result["rows"] if r["symbol"] == "600099.SH")
            assert row["eligible"] is False and row["score"] is None
            assert row["exclusionCode"] == "missing_bar_on_session"
            assert result["scoredCount"] == 4

        asyncio.run(scenario())
    finally:
        _teardown(market, records, services)


def test_score_signal_index_pool_filters_historical_members_and_keeps_all_dropped(tmp_path):
    market, ctx, records, services, _instruments, times, session_iso, day_list = _setup(tmp_path)
    try:
        cutoff = day_list.index(session_iso)
        index = market.listing(
            150, venueId="CN", symbol="000905.SH", displaySymbol="000905.SH",
            assetClass="index", calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
            adjustmentEligible=False,
        )
        # Two current constituents with full history.
        current = []
        for i in range(2):
            inst = market.listing(
                160 + i, venueId="CN", symbol=f"60100{i}.SH", displaySymbol=f"60100{i}.SH",
                calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
            )
            _seed_series(market, inst, times, 20.0 + i * 5 + np.arange(len(times)) * 0.05)
            current.append(inst)
        # A historical constituent with history inside the lookback window but removed before session date.
        old_with_bars = market.listing(
            170, venueId="CN", symbol="601070.SH", displaySymbol="601070.SH",
            calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
        )
        _seed_series(market, old_with_bars, times[:cutoff - 1], np.linspace(10.0, 12.0, cutoff - 1))
        # A historical constituent with no bars at all in the window (dropped by the freeze).
        old_dropped = market.listing(
            171, venueId="CN", symbol="601071.SH", displaySymbol="601071.SH",
            calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
        )
        # 25 current constituents without any local bars: all must be reported (not truncated at droppedSample=20).
        missing_current = []
        for i in range(25):
            inst = market.listing(
                200 + i, venueId="CN", symbol=f"602{i:03d}.SH", displaySymbol=f"602{i:03d}.SH",
                calendarId="XSHG", currency="CNY", listedFrom=str(times[0]),
            )
            missing_current.append(inst)

        def member(code: str, instrument_id: str, until: int | None = None) -> dict:
            return {
                "code": code, "knownAt": str(int(times[0])), "from": str(int(times[0])),
                "until": str(int(until)) if until is not None else None,
            }

        rows = [
            member("601000.SH", current[0].instrumentId),
            member("601001.SH", current[1].instrumentId),
            member("601070.SH", old_with_bars.instrumentId, until=int(times[cutoff - 1])),
            member("601071.SH", old_dropped.instrumentId, until=int(times[cutoff - 1])),
            *[member(f"602{i:03d}.SH", inst.instrumentId) for i, inst in enumerate(missing_current)],
        ]
        market.market.research.documents["members"].write(
            index.instrumentId, {"source": "local", "revision": 1, "rows": rows},
        )

        async def scenario():
            obj = services.store.create({
                "kind": "signal", "name": "Index momentum", "mode": "formula",
                "formula": "CSRank($close / Ref($close, 20) - 1)",
                "data": {"index": {"symbol": "000905.SH"}},
            }, workspace_id=ctx.workspace())
            result = await ctx.handlers["score_signal"](
                {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80}, None,
            )
            symbols = {row["symbol"] for row in result["rows"]}
            missing_symbols = {item["symbol"] for item in result["missingStocks"]}
            assert "601070.SH" not in symbols and "601070.SH" not in missing_symbols
            assert "601071.SH" not in symbols and "601071.SH" not in missing_symbols
            expected_missing = {f"602{i:03d}.SH" for i in range(25)}
            assert expected_missing <= missing_symbols and len(missing_symbols) == 25
            assert result["universeCount"] == 27  # 2 current with bars + 25 current missing
            assert result["scoredCount"] == 2
            assert result["excludedCount"] == 25
            assert len(result["rows"]) == 27

        asyncio.run(scenario())
    finally:
        _teardown(market, records, services)


def test_score_signal_frozen_code_without_code_source_is_rejected(tmp_path):
    market, ctx, records, services, _instruments, _times, session_iso, _days = _setup(tmp_path)
    try:
        async def scenario():
            code = "def compute(data):\n    return data.close / data.close.shift(5) - 1\n"
            obj = services.store.create({
                "kind": "signal", "name": "Frozen code", "mode": "code", "code": code,
                "data": {"symbols": _symbols()},
            }, workspace_id=ctx.workspace())
            frozen = {
                "mode": "code", "formula": "", "codeSource": None,
                "settings": copy.deepcopy(obj["settings"]),
                "version": obj["version"], "projectDigest": edit_files.project_digest(obj),
            }
            # Draft file must never be read when the caller supplied a frozen code snapshot lacking codeSource.
            with pytest.raises(Exception) as refused:
                await ctx.handlers["score_signal"](
                    {"objectId": obj["id"], "sessionDate": session_iso, "lookbackDays": 80,
                     "frozenSpec": frozen}, None,
                )
            assert getattr(refused.value, "code", None) == "invalid_input"

        asyncio.run(scenario())
    finally:
        _teardown(market, records, services)
