"""Lightweight read-only daily scoring for each Quant Signal mode.

``quant.score_signal`` reuses the exact same ``native.signal_engine`` pipeline (formula, code,
multi_factor, tabular_ml) as a research run, but only materializes the cross-section on one requested
session date. Every Market read is forced to ``fill="none"`` so scoring can never trigger an implicit
download, and the input window is truncated to the session close so future data cannot affect D.
"""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from ..native.signal_engine import (
    execute_signal_code,
    generate_formula,
    generate_multi_factor,
    preprocess_cross_section,
)
from . import edit_files, research_calendar
from .data_freeze import normalize_index_spec, universe_request
from .freeze_store import digest, encoded
from .public_settings import milliseconds
from .signal_runs import _load_freeze_panel, _model, _upstream
from .signal_settings import resolve

_CALENDAR_DEFAULTS = {
    "CN": ("XSHG", "Asia/Shanghai"),
    "HK": ("XHKG", "Asia/Hong_Kong"),
    "US": ("XNYS", "America/New_York"),
}
_REASON_CODES = {
    0: "no_usable_score",
    1: "not_member",
    2: "suspended",
    3: "new_listing",
    4: "illiquid",
}
_REASON_TEXT = {
    0: "No usable score on the session date.",
    1: "Not a member of the point-in-time universe on the session date.",
    2: "No finite close or zero volume on the session date (suspended).",
    3: "Newly listed, below the configured listing-day filter.",
    4: "Below the configured liquidity floor.",
}


def _suffix_market(symbol: str | None) -> str:
    text = str(symbol or "").upper()
    if text.endswith(".HK"):
        return "HK"
    if text.endswith(".SH") or text.endswith(".SZ") or text.endswith(".BJ"):
        return "CN"
    if text.startswith(("US:", "NASDAQ:", "NYSE:")):
        return "US"
    return "CN"


def _market_profile(data: dict[str, Any]) -> dict[str, str]:
    index = data.get("index")
    index_symbol = None
    if isinstance(index, dict):
        index_symbol = index.get("symbol")
    elif isinstance(index, str):
        index_symbol = index
    symbols = data.get("symbols")
    first_symbol = index_symbol
    if not first_symbol and isinstance(symbols, (list, tuple)):
        first_symbol = next((item if isinstance(item, str) else (item or {}).get("symbol") for item in symbols), None)
    market = str(data.get("market") or _suffix_market(first_symbol))
    calendar_default, timezone_default = _CALENDAR_DEFAULTS.get(market, _CALENDAR_DEFAULTS["CN"])
    return {
        "market": market,
        "calendarId": str(data.get("calendarId") or calendar_default),
        "timezone": str(data.get("timezone") or timezone_default),
    }


async def _close_for_session(ctx, calendar_id: str, session: date) -> int:
    day_iso = session.isoformat()
    try:
        clock = await research_calendar.trading_sessions(ctx, calendar_id, day_iso, day_iso)
    except ContractError as error:
        if error.code == "unavailable":
            raise ContractError("calendar_unknown", error.message) from error
        raise
    session_row = (clock.get("sessions") or {}).get(day_iso)
    if not session_row:
        raise ContractError("invalid_input", t("sessionDate {day} is not a trading session in {calendar}.",
                                               day=day_iso, calendar=calendar_id))
    return int(session_row[1])


def _score_panel(panel, *, mode: str, settings: dict[str, Any], code_source: str | None,
                 upstream_factors: dict[str, np.ndarray], cutoff_ms: int) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    """Run only the signal generator (no backtest evaluation) on the truncated panel."""
    run_cfg, params_cfg = settings["run"], settings["params"]
    return_clock, holding, delay = run_cfg["returnClock"], run_cfg["holding"], run_cfg["delay"]
    eligible, reasons = panel.filter_mask(
        filter_halted=run_cfg["filters"]["halted"],
        new_listing_days=run_cfg["filters"]["newListingDays"],
        illiquid_percentile=run_cfg["filters"]["illiquidPercentile"],
    )
    panel.eligible = eligible
    fwd_returns, decision_times, settlement_times = panel.forward_returns(
        holding=holding, delay=delay, return_clock=return_clock,
    )
    # Strict history cutoff: labels that settle after the requested session close are unusable.
    max_stamp = np.iinfo(np.int64).max
    settlement_times = np.where(settlement_times > int(cutoff_ms), max_stamp, settlement_times)
    extremes, scale, neutralize_mode = run_cfg["extremes"], run_cfg["scale"], run_cfg["neutralize"]
    if mode == "formula":
        gen = generate_formula(panel, settings.get("formula") or "", eligible, extremes=extremes, scale=scale,
                               neutralize_mode=neutralize_mode)
    elif mode == "multi_factor":
        gen = generate_multi_factor(
            panel, upstream_factors, fwd_returns, eligible, delay=delay, holding=holding,
            return_clock=return_clock, settlement_times=settlement_times,
            weighting=params_cfg["weighting"], window=params_cfg["window"],
            min_valid_days=params_cfg["minValidDays"], negative_ic=params_cfg["negativeIc"],
            min_coverage=params_cfg["minCoverage"], pre_extremes=extremes, pre_scale=scale,
            pre_neutralize=neutralize_mode, post_scale=params_cfg["postScale"],
        )
    elif mode == "tabular_ml":
        gen = _model(panel, params_cfg, upstream_factors, fwd_returns, decision_times, settlement_times)
    elif mode == "code":
        if not code_source:
            raise ValueError("Signal code mode requires a source file defining compute(data).")
        raw_sig = execute_signal_code(code_source, panel, params=params_cfg)
        sig = preprocess_cross_section(raw_sig, eligible, extremes=extremes, scale=scale,
                                       neutralize_mode=neutralize_mode, panel=panel)
        gen = {"mode": "code", "raw": raw_sig, "signal": sig}
    else:
        raise ValueError(f"Unsupported signal mode: {mode!r}")
    if not np.isfinite(gen["signal"]).any():
        raise ValueError(t("No usable scores. Check the data, filters and lookback."))
    return gen, eligible, reasons


def _finite_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _active_member_keys(info: dict[str, Any], session_iso: str, close_ms: int):
    """Point-in-time constituent identities active on the session date (same rule as ``_membership``)."""
    members = info.get("members")
    rows = members.get("rows") if isinstance(members, dict) else members
    if not isinstance(rows, list):
        return None
    active_ids: set[str] = set()
    active_symbols: set[str] = set()
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        start = row.get("start")
        end = row.get("end")
        if start is not None and session_iso < str(start)[:10]:
            continue
        if end is not None and session_iso > str(end)[:10]:
            continue
        known = row.get("knownAt")
        if known is not None:
            try:
                if milliseconds(known) > close_ms:
                    continue
            except (TypeError, ValueError):
                continue
        iid = row.get("instrumentId")
        if isinstance(iid, str) and iid:
            active_ids.add(iid)
            by_id.setdefault(iid, row)
        for key in ("symbol", "code"):
            value = row.get(key)
            if isinstance(value, str) and value:
                active_symbols.add(value)
    return active_ids, active_symbols, by_id


async def score_signal(args: dict[str, Any], services, ctx) -> dict[str, Any]:
    """Public ``quant.score_signal`` handler: pure read-only daily cross-sectional scores."""
    object_id = str(args.get("objectId") or "")
    session_text = str(args.get("sessionDate") or "")
    try:
        session = date.fromisoformat(session_text)
    except ValueError:
        raise ContractError("invalid_input", t("sessionDate must be YYYY-MM-DD.")) from None
    if session.isoformat() != session_text:
        raise ContractError("invalid_input", t("sessionDate must be YYYY-MM-DD."))

    obj = services.store.get(object_id)
    if obj.get("kind") != "signal":
        raise ContractError("invalid_input", t("quant.score_signal requires a signal object."))
    if obj.get("workspaceId") != ctx.workspace():
        raise ContractError("not_found", t("Signal object was not found."))

    frozen = args.get("frozenSpec")
    frozen = frozen if isinstance(frozen, dict) else None
    current_digest = edit_files.project_digest(obj)
    if frozen is not None:
        mode = str(frozen.get("mode") or obj.get("mode") or "formula")
        settings = dict(frozen.get("settings") or obj.get("settings") or {})
        if frozen.get("formula") is not None:
            settings["formula"] = frozen.get("formula")
        code_source = frozen.get("codeSource")
        version = int(frozen.get("version") or obj.get("version") or 1)
        project_digest = str(frozen.get("projectDigest") or current_digest)
    else:
        expected = args.get("expectedProjectDigest")
        if expected is not None and expected != current_digest:
            raise ContractError("conflict", t("The Quant object changed since it was read."),
                                {"projectDigest": current_digest})
        mode = str(obj.get("mode") or (obj.get("settings") or {}).get("mode") or "formula")
        settings = dict(obj.get("settings") or {})
        code_source = None
        version = int(obj.get("version") or 1)
        project_digest = current_digest
    if mode not in ("formula", "code", "multi_factor", "tabular_ml"):
        raise ContractError("invalid_input", t("Unsupported signal mode: {mode}", mode=mode))
    settings["mode"] = mode
    if mode == "code" and not code_source:
        if frozen is not None:
            raise ContractError("invalid_input", t("Frozen code signal requires a stored codeSource snapshot."))
        entry = obj.get("entry") or "signal.py"
        path = Path(obj["directory"]) / entry
        if not path.is_file():
            raise ContractError("invalid_input", t("Signal code mode requires a source file defining compute(data)."))
        code_source = path.read_text(encoding="utf-8-sig")
    if mode == "formula" and not settings.get("formula"):
        raise ContractError("invalid_input", t("Formula cannot be empty."))
    resolved = resolve(settings, mode)
    data_cfg = resolved["data"]
    profile = _market_profile(data_cfg)
    calendar_id = profile["calendarId"]
    close_ms = await _close_for_session(services.ctx, calendar_id, session)
    as_of = datetime.fromtimestamp(close_ms / 1000, tz=UTC).isoformat()

    lookback = args.get("lookbackDays")
    if lookback is None:
        lookback = 420
    if isinstance(lookback, bool) or not isinstance(lookback, int) or lookback < 2:
        raise ContractError("invalid_input", t("lookbackDays must be an integer of at least 2."))
    start_day = session - timedelta(days=int(lookback * 1.65) + 40)
    extras = set(data_cfg.get("extras") or [])
    extras.update(("industry", "shares"))
    probe_cfg = {
        "mode": mode,
        "formula": settings.get("formula") or "",
        "neutralize": resolved["run"].get("neutralize") or "none",
    }
    extras.update(CAP.required_signal_extras(probe_cfg, code_text=code_source if mode == "code" else None))
    universe_args = universe_request(data_cfg)
    freeze = await services.freeze.freeze_bars(
        **universe_args,
        timeframe=data_cfg.get("timeframe", "1d"),
        start=start_day.isoformat(),
        end=session.isoformat(),
        signal=resolved["run"],
        extras=sorted(extras),
        export=False,
        call=None,
        fill="none",
        as_of=as_of,
    )
    freeze_id = str(freeze["freezeId"])
    panel = await asyncio.to_thread(
        _load_freeze_panel, services, freeze_id, adjustment=data_cfg.get("adjustment", "split_dividend"),
    )
    dates_iso = [ts.strftime("%Y-%m-%d") for ts in panel.dates]
    if session.isoformat() not in dates_iso:
        raise ContractError("no_data", t("Market has no local bars on {day} for this signal universe.",
                                         day=session.isoformat()))
    row_index = max(idx for idx, value in enumerate(dates_iso) if value == session.isoformat())
    upstream = await asyncio.to_thread(_upstream, services, resolved, panel)
    try:
        gen, eligible, reasons = await asyncio.to_thread(
            _score_panel, panel, mode=mode, settings=resolved, code_source=code_source,
            upstream_factors=upstream, cutoff_ms=close_ms,
        )
    except ContractError:
        raise
    except (ValueError, SyntaxError) as error:
        raise ContractError("invalid_input", str(error)) from error

    signal_scores = np.asarray(gen["signal"], dtype=np.float64)
    raw = gen.get("raw")
    raw_scores = np.asarray(raw, dtype=np.float64) if raw is not None else None
    industry_grid = panel.industry
    shares_grid = panel.shares
    neutralize = resolved["run"]["neutralize"]
    needs_industry = "industry" in neutralize
    needs_shares = "size" in neutralize
    index_spec = normalize_index_spec(data_cfg.get("index")) if data_cfg.get("index") else None
    point_in_time_index = bool(data_cfg.get("index")) and not (index_spec and index_spec.get("at"))
    active_keys = _active_member_keys(panel.info, session.isoformat(), close_ms) if point_in_time_index else None
    instruments = panel.info.get("instruments") or []
    rows: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    seen_missing: set[str] = set()
    scored = 0
    for j, inst in enumerate(instruments):
        iid = str(inst.get("instrumentId") or panel.columns[j])
        symbol = str(inst.get("displaySymbol") or inst.get("symbol") or panel.columns[j])
        name = inst.get("name")
        if point_in_time_index:
            if active_keys is not None:
                active_ids, active_symbols, _active_map = active_keys
                inst_symbols = {str(inst.get("symbol") or ""), str(inst.get("displaySymbol") or ""), symbol}
                if iid not in active_ids and not (inst_symbols & active_symbols):
                    continue
                # An active constituent with no bar on the session date has panel.member False because the
                # frozen membership grid only covers existing bar rows; keep it so it is reported as missing
                # (and later reclassified as confirmed_suspended when trusted suspension evidence exists).
            if active_keys is None and not bool(panel.member[row_index, j]):
                continue
        close_value = _finite_or_none(panel.fields["raw_close"][row_index, j])
        score = _finite_or_none(signal_scores[row_index, j])
        raw_score = _finite_or_none(raw_scores[row_index, j]) if raw_scores is not None else score
        is_eligible = bool(eligible[row_index, j]) and score is not None
        exclusion_code = None
        exclusion_reason = None
        missing_fields: list[str] = []
        if close_value is None:
            missing_fields.append("bars")
        if needs_industry:
            ind_value = None
            if industry_grid is not None:
                try:
                    ind_value = industry_grid.iloc[row_index, j]
                except Exception:  # noqa: BLE001
                    ind_value = None
            if ind_value is None or (isinstance(ind_value, float) and not math.isfinite(ind_value)) \
                    or str(ind_value).strip() == "":
                missing_fields.append("industry")
        if needs_shares:
            share_value = None
            if shares_grid is not None:
                try:
                    share_value = shares_grid[row_index, j]
                except Exception:  # noqa: BLE001
                    share_value = None
            if share_value is None or not math.isfinite(float(share_value)) or float(share_value) <= 0:
                missing_fields.append("shares")
        if not is_eligible:
            code = _REASON_CODES.get(int(reasons[row_index, j]), "no_usable_score")
            if missing_fields:
                code = "missing_bar_on_session" if "bars" in missing_fields else f"missing_{missing_fields[0]}"
            exclusion_code = code
            exclusion_reason = _REASON_TEXT.get(int(reasons[row_index, j]),
                                                "No usable score on the session date.")
        else:
            scored += 1
        rows.append({
            "instrumentId": iid,
            "symbol": symbol,
            "name": name,
            "rawScore": raw_score,
            "score": score,
            "eligible": is_eligible,
            "exclusionCode": exclusion_code,
            "exclusionReason": exclusion_reason,
        })
        if missing_fields:
            seen_missing.add(iid)
            missing.append({
                "instrumentId": iid,
                "symbol": symbol,
                "name": name,
                "fields": sorted(set(missing_fields)),
                "reasons": [{"code": exclusion_code or f"missing_{missing_fields[0]}",
                             "field": missing_fields[0],
                             "message": exclusion_reason or "Missing local Market input on the session date."}],
                "coverageClass": "unknown_missing",
            })

    # Instruments dropped by the freeze (no usable local series at all) count only when they are part of the
    # session's universe; historical ex-members never become missing stocks.
    for item in panel.info.get("dropped") or []:
        if not isinstance(item, dict):
            continue
        iid = str(item.get("instrumentId") or item.get("symbol") or "")
        symbol = str(item.get("symbol") or iid)
        active_map: dict[str, dict[str, Any]] = {}
        if point_in_time_index and active_keys is not None:
            active_ids, active_symbols, active_map = active_keys
            if iid not in active_ids and symbol not in active_symbols:
                continue
            member_row = active_map.get(iid) or {}
            symbol = str(member_row.get("symbol") or member_row.get("code") or symbol)
        if not iid or iid in seen_missing or any(row["instrumentId"] == iid for row in rows):
            continue
        member_name = (active_map.get(iid) or {}).get("name") if active_map else None
        rows.append({
            "instrumentId": iid, "symbol": symbol, "name": member_name, "rawScore": None, "score": None,
            "eligible": False, "exclusionCode": "missing_bar_series",
            "exclusionReason": t("No local daily bars are available for this universe member."),
        })
        missing.append({
            "instrumentId": iid, "symbol": symbol, "name": member_name, "fields": ["bars"],
            "reasons": [{"code": "missing_bar_series", "field": "bars",
                         "message": t("No local daily bars are available for this universe member.")}],
            "coverageClass": "unknown_missing",
        })

    rows.sort(key=lambda row: row["symbol"])
    universe_count = len(rows)
    excluded_count = max(0, universe_count - scored)
    settings_digest = digest(encoded(resolved))
    input_digest = digest(encoded({
        "objectId": object_id,
        "sessionDate": session.isoformat(),
        "mode": mode,
        "version": version,
        "projectDigest": project_digest,
        "settingsDigest": settings_digest,
        "timeframe": panel.info.get("timeframe", "1d"),
        "dates": dates_iso,
        "targetRow": row_index,
        "closeTimes": [int(v) for v in panel.close_times],
        "symbols": [str(inst.get("displaySymbol") or inst.get("symbol") or col)
                    for inst, col in zip(instruments, panel.columns, strict=True)],
        "rawCloses": [_finite_or_none(v) for v in panel.fields["raw_close"][row_index]],
        "scores": [_finite_or_none(v) for v in signal_scores[row_index]],
        "rawScores": ([_finite_or_none(v) for v in raw_scores[row_index]] if raw_scores is not None else None),
    }))
    universe: Any
    if data_cfg.get("index"):
        index = data_cfg.get("index")
        universe = index.get("symbol") if isinstance(index, dict) else str(index)
    elif data_cfg.get("symbols"):
        universe = [row["symbol"] for row in rows]
    elif data_cfg.get("list") or data_cfg.get("listId"):
        universe = [row["symbol"] for row in rows]
    else:
        universe = [row["symbol"] for row in rows]
    return {
        "objectId": object_id,
        "name": obj.get("name") or object_id,
        "mode": mode,
        "version": version,
        "projectDigest": project_digest,
        "settingsDigest": settings_digest,
        "sessionDate": session.isoformat(),
        "dataCutoffAt": as_of,
        "calendarId": calendar_id,
        "timezone": profile["timezone"],
        "universe": universe,
        "universeCount": universe_count,
        "scoredCount": scored,
        "excludedCount": excluded_count,
        "rows": rows,
        "missingStocks": sorted(missing, key=lambda item: (str(item.get("symbol") or ""), str(item.get("instrumentId") or ""))),
        "inputDigest": input_digest,
    }
