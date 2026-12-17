"""Quant Signal reuse for daily watch: read-only Quant public client calls and recipe evaluation.

The provider talks to Quant only through the generated ``QuantClient`` public actions
(``list_objects`` / ``read_object`` / ``score_signal``). Scoring is strictly read-only on Quant's side
(``fill="none"``); this module turns the returned cross-section into the same ``WatchComputation``,
``ReadinessVerdict`` structures used by the built-in factor recipes so ranking, match scores, tentative
thresholds, snapshots, diffs, resonance and backfill reuse one pipeline.
"""
from __future__ import annotations

import copy
import math
from dataclasses import replace as dataclass_replace
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from modules.quant.public.python.client import QuantClient

from ..domain import (
    SUSPENSION_EVIDENCE_SOURCES,
    CoverageClass,
    DomainError,
    Outcome,
    ReasonCode,
    content_digest,
)
from ..recipes import DailyWatchRecipe, new_quant_recipe_id, next_custom_version
from ..watch_engine import (
    InstrumentGateRecord,
    ReadinessVerdict,
    WatchComputation,
    WatchInputBundle,
    _is_trusted_suspension,
    _suspension_covers_day,
)

_QUANT_MODES = frozenset({"formula", "code", "multi_factor", "tabular_ml"})
_CALENDAR_DEFAULTS = {
    "CN": ("XSHG", "Asia/Shanghai"),
    "HK": ("XHKG", "Asia/Hong_Kong"),
    "US": ("XNYS", "America/New_York"),
}


def _suffix_market(symbol: str | None) -> str:
    text = str(symbol or "").upper()
    if text.endswith(".HK"):
        return "HK"
    if text.startswith(("US:", "NASDAQ:", "NYSE:")) or text.endswith(".US"):
        return "US"
    return "CN"


def _market_profile(data: dict[str, Any]) -> dict[str, str]:
    index = data.get("index")
    index_symbol = index.get("symbol") if isinstance(index, dict) else (index if isinstance(index, str) else None)
    first_symbol = index_symbol
    if not first_symbol and isinstance(data.get("symbols"), (list, tuple)):
        first_symbol = next((item if isinstance(item, str) else (item or {}).get("symbol")
                             for item in data["symbols"]), None)
    market = str(data.get("market") or _suffix_market(first_symbol))
    calendar_default, timezone_default = _CALENDAR_DEFAULTS.get(market, _CALENDAR_DEFAULTS["CN"])
    return {
        "market": market,
        "calendarId": str(data.get("calendarId") or calendar_default),
        "timezone": str(data.get("timezone") or timezone_default),
    }


def _universe_public(data: dict[str, Any]) -> tuple[str, str | None, tuple[str, ...]]:
    index = data.get("index")
    index_symbol = None
    if isinstance(index, dict):
        value = index.get("symbol")
        index_symbol = str(value) if value else None
    elif isinstance(index, str):
        index_symbol = index
    if index_symbol:
        return "index", index_symbol, ()
    symbols: list[str] = []
    for item in data.get("symbols") or []:
        if isinstance(item, str) and item.strip():
            symbols.append(item.strip())
        elif isinstance(item, dict):
            inst = item.get("instrument") if isinstance(item.get("instrument"), dict) else item
            for key in ("symbol", "displaySymbol", "instrumentId"):
                value = inst.get(key)
                if isinstance(value, str) and value.strip():
                    symbols.append(value.strip())
                    break
    return "symbols", None, tuple(dict.fromkeys(symbols))


def quant_mode_label(mode: str | None) -> str:
    return {"formula": "formula", "code": "code", "multi_factor": "multi_factor",
            "tabular_ml": "tabular_ml"}.get(str(mode or ""), str(mode or ""))


def _as_domain_error(error: ContractError) -> DomainError:
    code = getattr(error, "code", None) or "quant_signal_unavailable"
    message = getattr(error, "message", None) or str(error)
    return DomainError(code=str(code), message=str(message))


class QuantSignalProvider:
    """Workspace-scoped read-only Quant Signal client."""

    def __init__(self, ctx, workspace: str):
        self.ctx = ctx
        self.workspace = workspace
        self.client = QuantClient(ctx)

    async def _call(self, method: str, payload: dict[str, Any]):
        try:
            return await getattr(self.client, method)(payload, workspace=self.workspace)
        except DomainError:
            raise
        except ContractError as error:
            raise _as_domain_error(error) from error

    async def _read_code(self, object_id: str, entry: str) -> str | None:
        cursor: str | None = None
        chunks: dict[str, list[tuple[int, str]]] = {}
        for _ in range(200):
            args: dict[str, Any] = {"objectId": object_id, "part": "code"}
            if cursor is not None:
                args["cursor"] = cursor
            page = await self._call("read_object", args)
            if not isinstance(page, dict):
                break
            for item in page.get("files") or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("file") or "")
                chunks.setdefault(name, []).append((int(item.get("from") or 0), str(item.get("text") or "")))
            nxt = page.get("nextOffset")
            if nxt is None:
                break
            cursor = str(nxt)
        if not chunks:
            return None
        chosen = entry if entry in chunks else next((name for name in sorted(chunks) if name.endswith(".py")), None)
        if chosen is None:
            return None
        return "".join(text for _, text in sorted(chunks[chosen]))

    async def read_signal(self, object_id: str) -> dict[str, Any]:
        summary = await self._call("read_object", {"objectId": object_id, "part": "summary"})
        if not isinstance(summary, dict):
            raise DomainError(code="not_found", message=t("Quant signal was not found."))
        if summary.get("kind") != "signal":
            raise DomainError(code="invalid_input",
                              message=t("The selected Quant object is not a signal."))
        settings = copy.deepcopy(summary.get("settings") or {})
        mode = str(summary.get("mode") or settings.get("mode") or "formula")
        if mode not in _QUANT_MODES:
            raise DomainError(code="invalid_input", message=t("Unsupported Quant signal mode: {mode}", mode=mode))
        settings["mode"] = mode
        entry = str(summary.get("entry") or "signal.py")
        code_source = None
        if mode == "code":
            code_source = await self._read_code(object_id, entry)
        version = int(summary.get("version") or 1)
        project_digest = str(summary.get("projectDigest") or "")
        if not project_digest:
            raise DomainError(code="invalid_input", message=t("Quant signal has no project digest."))
        data = settings.get("data") or {}
        profile = _market_profile(data)
        universe_kind, index_symbol, symbols = _universe_public(data)
        universe: Any = index_symbol if index_symbol else list(symbols)
        return {
            "objectId": object_id,
            "name": str(summary.get("name") or object_id),
            "kind": "signal",
            "mode": mode,
            "version": version,
            "projectDigest": project_digest,
            "settings": settings,
            "formula": settings.get("formula") or "",
            "codeSource": code_source,
            "entry": entry,
            "settingsDigest": content_digest(settings),
            "universeKind": universe_kind,
            "indexSymbol": index_symbol,
            "symbols": list(symbols),
            "universe": universe,
            "market": profile["market"],
            "calendarId": profile["calendarId"],
            "timezone": profile["timezone"],
        }

    async def list_signals(self, bound_recipes: list[DailyWatchRecipe] | None = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):
            args: dict[str, Any] = {"kind": "signal", "scope": "workspace", "limit": 200}
            if cursor is not None:
                args["cursor"] = cursor
            page = await self._call("list_objects", args)
            rows = page.get("items") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                break
            items.extend(rows)
            cursor = page.get("nextCursor") if isinstance(page, dict) else None
            if not cursor:
                break
        bound_by_object: dict[str, list[DailyWatchRecipe]] = {}
        for recipe in bound_recipes or []:
            if recipe.source_kind == "quant_signal" and recipe.quant_object_id:
                bound_by_object.setdefault(recipe.quant_object_id, []).append(recipe)
        out: list[dict[str, Any]] = []
        for row in items:
            if not isinstance(row, dict) or row.get("kind", "signal") != "signal":
                continue
            object_id = str(row.get("objectId") or "")
            if not object_id:
                continue
            try:
                detail = await self._call("read_object", {"objectId": object_id, "part": "summary"})
            except DomainError:
                continue
            if not isinstance(detail, dict) or detail.get("kind") != "signal":
                continue
            settings = detail.get("settings") or {}
            data = settings.get("data") or {}
            profile = _market_profile(data)
            universe_kind, index_symbol, symbols = _universe_public(data)
            mode = str(detail.get("mode") or settings.get("mode") or "formula")
            version = int(detail.get("version") or 1)
            project_digest = str(detail.get("projectDigest") or "")
            bounds = bound_by_object.get(object_id) or []
            has_update = any(
                bound.quant_version != version or bound.quant_project_digest != project_digest
                for bound in bounds
            )
            out.append({
                "objectId": object_id,
                "name": str(detail.get("name") or object_id),
                "mode": mode,
                "version": version,
                "projectDigest": project_digest,
                "universe": index_symbol if index_symbol else list(symbols),
                "universeKind": universe_kind,
                "indexSymbol": index_symbol,
                "symbols": list(symbols),
                "calendarId": profile["calendarId"],
                "timezone": profile["timezone"],
                "market": profile["market"],
                "boundRecipeId": bounds[-1].recipe_id if bounds else None,
                "boundRecipeIds": [bound.recipe_id for bound in bounds],
                "hasUpdate": has_update,
            })
        return out

    async def score(self, recipe: DailyWatchRecipe, session_date: date) -> dict[str, Any]:
        if recipe.source_kind != "quant_signal" or not recipe.quant_object_id:
            raise DomainError(code="invalid_recipe", message=t("Recipe is not a Quant signal strategy."))
        payload: dict[str, Any] = {
            "objectId": recipe.quant_object_id,
            "sessionDate": session_date.isoformat(),
            "lookbackDays": recipe.quant_lookback_days,
        }
        if recipe.frozen_spec:
            payload["frozenSpec"] = recipe.frozen_spec
        result = await self._call("score_signal", payload)
        if not isinstance(result, dict) or not isinstance(result.get("rows"), list):
            raise DomainError(code="quant_signal_invalid",
                              message=t("Quant score_signal returned an invalid result."))
        return result


def _frozen_spec(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "mode": info.get("mode"),
        "formula": info.get("formula") or "",
        "codeSource": info.get("codeSource"),
        "settings": copy.deepcopy(info.get("settings") or {}),
        "version": int(info.get("version") or 1),
        "projectDigest": info.get("projectDigest"),
    }


def build_quant_recipe(
    info: dict[str, Any],
    *,
    name: str | None = None,
    top_n: int | None = None,
    direction: str | None = None,
    recipe_id: str | None = None,
    recipe_version: str = "1.0.0",
    previous: DailyWatchRecipe | None = None,
) -> DailyWatchRecipe:
    """Build a versioned daily watch recipe that freezes one Quant signal's current code/settings."""
    mode = str(info.get("mode") or "")
    if mode not in _QUANT_MODES:
        raise DomainError(code="invalid_input", message=t("Unsupported Quant signal mode: {mode}", mode=mode))
    settings = copy.deepcopy(info.get("settings") or {})
    settings["mode"] = mode
    clean_name = str(name if name is not None else (previous.strategy_name if previous else info.get("name")) or "").strip()
    if not clean_name or len(clean_name) > 80:
        raise DomainError(code="invalid_input", message=t("Strategy name must be 1-80 characters."))
    raw_top_n = top_n if top_n is not None else (previous.top_n if previous else 20)
    if isinstance(raw_top_n, bool) or not isinstance(raw_top_n, int) or not 1 <= raw_top_n <= 100:
        raise DomainError(code="invalid_input", message=t("topN must be an integer between 1 and 100."))
    chosen_direction = direction if direction is not None else (previous.rank_direction if previous else "desc")
    if chosen_direction not in {"asc", "desc"}:
        raise DomainError(code="invalid_input", message=t("direction must be desc or asc."))
    data = settings.get("data") or {}
    profile = _market_profile(data)
    universe_kind, index_symbol, symbols = _universe_public(data)
    rid = recipe_id or (previous.recipe_id if previous else new_quant_recipe_id())
    version = int(info.get("version") or 1)
    project_digest = str(info.get("projectDigest") or "")
    settings_digest = str(info.get("settingsDigest") or content_digest(settings))
    frozen = _frozen_spec(info)
    run_cfg = settings.get("run") or {}
    filters = run_cfg.get("filters") or {}
    # These descriptive knobs live in the daily recipe metadata; Quant executes its own frozen settings.
    recipe_extremes = str(run_cfg.get("extremes") or "mad3")
    if recipe_extremes not in {"none", "mad3", "pct1"}:
        recipe_extremes = "mad3"
    recipe_scale = str(run_cfg.get("scale") or "zscore")
    if recipe_scale not in {"none", "zscore"}:
        recipe_scale = "none"
    recipe_neutralize = str(run_cfg.get("neutralize") or "none")
    if recipe_neutralize == "size":
        recipe_neutralize = "industry+size"
    if recipe_neutralize not in {"none", "industry", "industry+size"}:
        recipe_neutralize = "none"
    new_listing_days = filters.get("newListingDays", 60)
    if isinstance(new_listing_days, bool) or not isinstance(new_listing_days, int) or new_listing_days < 0:
        new_listing_days = 60
    derived_from = {
        "strategyObjectId": str(info.get("objectId") or ""),
        "baselineRunId": f"quant:{info.get('objectId')}:v{version}:{project_digest[:12]}",
        "originalFormula": str(info.get("formula") or settings.get("formula") or ""),
        "originalCadence": "daily",
        "derivedCadence": "daily",
        "quantObjectId": str(info.get("objectId") or ""),
        "quantObjectName": str(info.get("name") or clean_name),
        "quantMode": mode,
        "quantVersion": version,
        "quantProjectDigest": project_digest,
        "quantSettingsDigest": settings_digest,
    }
    return DailyWatchRecipe(
        recipe_id=rid,
        recipe_version=recipe_version,
        strategy_name=clean_name,
        display_name=f"{clean_name} · Quant 信号 ({rid})",
        derived_from=derived_from,
        market=profile["market"],
        timezone=profile["timezone"],
        calendar_id=profile["calendarId"],
        universe_kind=universe_kind,
        index_symbol=index_symbol,
        factor_kind="quant_signal",
        formula=str(info.get("formula") or settings.get("formula") or ""),
        lookback_window=int(info.get("lookbackDays") or 420),
        warmup_bars=1,
        adjustment=str(data.get("adjustment") or "split_dividend"),
        adjustment_anchor="session_date",
        leave_out_halted=bool(filters.get("halted", True)),
        leave_out_new_listings=bool(new_listing_days),
        leave_out_illiquid=False,
        new_listing_days=new_listing_days,
        extremes=recipe_extremes,
        scale=recipe_scale,
        mad_scale=1.4826,
        mad_k=3.0,
        zscore_ddof=1,
        neutralize=recipe_neutralize,
        size_basis="raw_close_x_outstanding_shares",
        rank_direction=chosen_direction,
        top_n=raw_top_n,
        tie_break=("symbol", "instrumentId"),
        signal_edge="close",
        reused_from_original=(),
        derived_changes=(
            {"item": "quantSignalReuse", "detail": "直接调用 Quant quant.score_signal 复算同一信号代码与参数"},  # i18n: ignore
        ),
        original_only_omitted=(),
        expected_constituent_count=None,
        factor_skip_bars=0,
        turnover_window=None,
        turnover_min_periods=None,
        turnover_log=False,
        shares_kind="outstanding",
        split_adjust_shares=False,
        source_kind="quant_signal",
        quant_object_id=str(info.get("objectId") or ""),
        quant_object_name=str(info.get("name") or clean_name),
        quant_mode=mode,
        quant_version=version,
        quant_project_digest=project_digest,
        quant_settings_digest=settings_digest,
        quant_lookback_days=int(info.get("lookbackDays") or 420),
        quant_symbols=tuple(symbols),
        frozen_spec=frozen,
    )


def sync_quant_recipe(previous: DailyWatchRecipe, info: dict[str, Any]) -> DailyWatchRecipe:
    """Create a new immutable recipe version from the same Quant object while keeping the user's knobs."""
    return build_quant_recipe(
        info,
        name=previous.strategy_name,
        top_n=previous.top_n,
        direction=previous.rank_direction,
        recipe_id=previous.recipe_id,
        recipe_version=next_custom_version(previous.recipe_version),
        previous=previous,
    )


def reconfigure_quant_recipe(
    previous: DailyWatchRecipe,
    *,
    name: str | None = None,
    top_n: int | None = None,
    direction: str | None = None,
    recipe_id: str | None = None,
    recipe_version: str | None = None,
) -> DailyWatchRecipe:
    """Copy or edit a Quant signal strategy without touching its frozen Quant snapshot."""
    clean_name = str(previous.strategy_name if name is None else name).strip()
    if not clean_name or len(clean_name) > 80:
        raise DomainError(code="invalid_input", message=t("Strategy name must be 1-80 characters."))
    chosen_top_n = previous.top_n if top_n is None else top_n
    if isinstance(chosen_top_n, bool) or not isinstance(chosen_top_n, int) or not 1 <= chosen_top_n <= 100:
        raise DomainError(code="invalid_input", message=t("topN must be an integer between 1 and 100."))
    chosen_direction = previous.rank_direction if direction is None else direction
    if chosen_direction not in {"asc", "desc"}:
        raise DomainError(code="invalid_input", message=t("direction must be desc or asc."))
    rid = recipe_id or previous.recipe_id
    version = recipe_version or previous.recipe_version
    return dataclass_replace(
        previous,
        recipe_id=rid,
        recipe_version=version,
        strategy_name=clean_name,
        display_name=f"{clean_name} · Quant 信号 ({rid})",
        top_n=chosen_top_n,
        rank_direction=chosen_direction,
    )


def quant_suspension_candidates(score: dict[str, Any]) -> list[str]:
    """Instrument ids in ``missingStocks`` whose missing field includes daily bars."""
    out: list[str] = []
    for item in score.get("missingStocks") or []:
        if not isinstance(item, dict):
            continue
        fields = [str(field) for field in (item.get("fields") or [])]
        if "bars" not in fields:
            continue
        iid = str(item.get("instrumentId") or item.get("symbol") or "")
        if iid and iid not in out:
            out.append(iid)
    return out


async def collect_quant_suspension_evidence(source: Any, recipe: DailyWatchRecipe,
                                             score: dict[str, Any], session_date: date) -> dict[str, dict[str, Any]]:
    """Look up read-only trusted suspension evidence for missing-bar Quant score rows.

    Absence of the capability or any read failure yields ``{}`` so the missing stock stays ``unknown_missing``;
    never infer a suspension from missing data.
    """
    candidates = quant_suspension_candidates(score)
    if not candidates:
        return {}
    collector = getattr(source, "collect_suspensions", None)
    if not callable(collector):
        return {}
    cutoff = str(score.get("dataCutoffAt") or _default_cutoff(session_date, recipe.timezone))
    try:
        evidence = await collector(candidates, session_date.isoformat(), cutoff)
    except Exception:  # noqa: BLE001 - absence/failure of evidence leaves unknown_missing untouched
        return {}
    return evidence if isinstance(evidence, dict) else {}


def quant_evaluate(recipe: DailyWatchRecipe, score: dict[str, Any], *, allow_tentative: bool,
                   suspension_evidence: dict[str, dict[str, Any]] | None = None,
                   trusted_suspension_sources: frozenset[str] = SUSPENSION_EVIDENCE_SOURCES):
    """Turn one ``quant.score_signal`` result into (bundle, verdict, computation-or-None)."""
    session_iso = str(score.get("sessionDate") or "")
    try:
        session = date.fromisoformat(session_iso)
    except ValueError:
        raise DomainError(code="quant_signal_invalid",
                          message=t("Quant score_signal returned no valid session date.")) from None
    rows = [row for row in score.get("rows") or [] if isinstance(row, dict)]
    missing_all = [item for item in score.get("missingStocks") or [] if isinstance(item, dict)]
    claims = suspension_evidence if isinstance(suspension_evidence, dict) else {}
    suspended_missing: dict[str, dict[str, Any]] = {}
    for item in missing_all:
        fields = [str(field) for field in (item.get("fields") or [])]
        iid = str(item.get("instrumentId") or item.get("symbol") or "")
        if "bars" not in fields or not iid:
            continue
        evidence = claims.get(iid)
        if not isinstance(evidence, dict):
            continue
        try:
            trusted = bool(_is_trusted_suspension(evidence, trusted_suspension_sources)
                           and _suspension_covers_day(evidence, session_iso, recipe.timezone))
        except (DomainError, KeyError, TypeError, ValueError):
            trusted = False
        if trusted:
            suspended_missing[iid] = evidence
    suspended_ids = set(suspended_missing)
    missing = [item for item in missing_all
               if str(item.get("instrumentId") or item.get("symbol") or "") not in suspended_ids]
    missing_ids = {str(item.get("instrumentId") or item.get("symbol") or "") for item in missing}
    universe_count = int(score.get("universeCount") or len(rows))
    cutoff = str(score.get("dataCutoffAt") or _default_cutoff(session, recipe.timezone))
    bundle = WatchInputBundle(
        session_date=session,
        data_cutoff_at=cutoff,
        calendar_id=str(score.get("calendarId") or recipe.calendar_id),
        calendar_evidence="verified",
        calendar_covered_until=session_iso,
        calendar_sessions=(),
        members_meta={"revision": 1, "total": universe_count, "expectedCount": universe_count},
        members=(),
        instruments={},
        bars={},
        factors={},
        classifications={},
        shares={},
        data_through=session_iso,
        input_revisions={
            "quantInputDigest": score.get("inputDigest"),
            "quantProjectDigest": score.get("projectDigest") or recipe.quant_project_digest,
            "quantVersion": score.get("version") or recipe.quant_version,
            "quantSettingsDigest": score.get("settingsDigest") or recipe.quant_settings_digest,
            "quantObjectId": score.get("objectId") or recipe.quant_object_id,
            "quantMode": score.get("mode") or recipe.quant_mode,
        },
    )

    def _score_of(row: dict[str, Any]) -> float | None:
        value = row.get("score")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return None
        return float(value)

    scored_rows = [row for row in rows if row.get("eligible", True) and _score_of(row) is not None]
    scored_count = len(scored_rows)
    missing_count = len(missing)
    missing_limit = min(5, (universe_count * 1) // 100)
    blocking: list[dict[str, Any]] = []
    structural_ok = universe_count > 0 and scored_count > 0
    if universe_count <= 0:
        blocking.append({"code": ReasonCode.COVERAGE_UNEXPLAINED.value,
                         "message": t("Quant signal returned an empty universe."),
                         "evidence": {"universeCount": universe_count}})
    elif scored_count <= 0:
        blocking.append({"code": ReasonCode.COVERAGE_UNEXPLAINED.value,
                         "message": t("Quant signal produced no usable scores on this session date."),
                         "evidence": {"universeCount": universe_count, "missingStockCount": missing_count}})
    tentative = bool(allow_tentative and structural_ok and 0 < missing_count <= missing_limit)
    if missing_count > 0 and not tentative:
        blocking.append({
            "code": ReasonCode.COVERAGE_UNEXPLAINED.value,
            "message": t("Quant signal has unexplained missing inputs ({count} > limit {limit}).",
                         count=missing_count, limit=missing_limit),
            "evidence": {"missingStockCount": missing_count, "missingLimit": missing_limit,
                         "missingStocks": missing[:50]},
        })
    records: list[InstrumentGateRecord] = []
    for row in rows:
        iid = str(row.get("instrumentId") or row.get("symbol") or "")
        symbol = str(row.get("symbol") or iid)
        name = row.get("name")
        score_value = _score_of(row)
        eligible = bool(row.get("eligible", True)) and score_value is not None
        code = row.get("exclusionCode")
        reason = row.get("exclusionReason")
        if eligible:
            records.append(InstrumentGateRecord(instrument_id=iid, symbol=symbol, name=name,
                                                coverage_class=CoverageClass.VALID,
                                                exclusion_code=None, reason=None, evidence={}))
        elif iid in suspended_ids:
            records.append(InstrumentGateRecord(
                instrument_id=iid, symbol=symbol, name=name,
                coverage_class=CoverageClass.CONFIRMED_SUSPENDED,
                exclusion_code="confirmed_suspended",
                reason=t("Confirmed suspended"),
                evidence={"suspension": suspended_missing[iid]["evidence"], "rawScore": row.get("rawScore")},
            ))
        elif iid in missing_ids or (code and str(code).startswith("missing")):
            records.append(InstrumentGateRecord(instrument_id=iid, symbol=symbol, name=name,
                                                coverage_class=CoverageClass.UNKNOWN_MISSING,
                                                exclusion_code=str(code or "missing_bar_on_session"),
                                                reason=reason, evidence={"rawScore": row.get("rawScore")}))
        else:
            cls = (CoverageClass.INSUFFICIENT_HISTORY
                   if str(code or "") in {"new_listing", "insufficient_history"} else CoverageClass.NOT_APPLICABLE)
            records.append(InstrumentGateRecord(instrument_id=iid, symbol=symbol, name=name,
                                                coverage_class=cls,
                                                exclusion_code=str(code or "excluded"),
                                                reason=reason, evidence={"rawScore": row.get("rawScore")}))
    for item in missing_all:
        iid = str(item.get("instrumentId") or item.get("symbol") or "")
        if any(rec.instrument_id == iid for rec in records):
            continue
        symbol = str(item.get("symbol") or iid)
        if iid in suspended_ids:
            records.append(InstrumentGateRecord(
                instrument_id=iid or None, symbol=symbol, name=item.get("name"),
                coverage_class=CoverageClass.CONFIRMED_SUSPENDED,
                exclusion_code="confirmed_suspended",
                reason=t("Confirmed suspended"),
                evidence={"suspension": suspended_missing[iid]["evidence"],
                          "fields": item.get("fields") or []},
            ))
            continue
        records.append(InstrumentGateRecord(instrument_id=iid or None, symbol=symbol, name=item.get("name"),
                                            coverage_class=CoverageClass.UNKNOWN_MISSING,
                                            exclusion_code="missing_bar_on_session",
                                            reason=t("Missing local Market input on the session date."),
                                            evidence={"fields": item.get("fields") or []}))

    explainable = sum(1 for rec in records if rec.coverage_class in {
        CoverageClass.CONFIRMED_SUSPENDED, CoverageClass.INSUFFICIENT_HISTORY,
        CoverageClass.NOT_APPLICABLE,
    })
    unknown_count = sum(1 for rec in records if rec.coverage_class is CoverageClass.UNKNOWN_MISSING)
    blocking_codes = tuple(dict.fromkeys(str(item["code"]) for item in blocking))
    ready = not blocking
    evidence_status = "tentative" if tentative else ("verified" if ready else "blocked")
    status = "tentative" if tentative else ("passed" if ready else "blocked")
    complete_count = max(0, universe_count - missing_count)
    coverage_summary = {
        "valid": scored_count, "confirmed_suspended": len(suspended_ids),
        "insufficient_history": sum(1 for r in records if r.coverage_class is CoverageClass.INSUFFICIENT_HISTORY),
        "not_applicable": sum(1 for r in records if r.coverage_class is CoverageClass.NOT_APPLICABLE),
        "unknown_missing": unknown_count, "invalid": 0,
    }
    data_quality = {
        "status": status,
        "tentative": tentative,
        "universeCount": universe_count,
        "validInputCount": scored_count,
        "completeCount": complete_count,
        "missingStockCount": missing_count,
        "missingLimit": missing_limit,
        "missingStocks": missing,
        "explainableExcludedCount": explainable,
        "unknownMissingCount": unknown_count,
        "coverageByClass": coverage_summary,
        "invalidCount": 0,
        "calendarId": bundle.calendar_id,
        "calendarEvidence": "verified",
        "windowStart": session_iso,
        "windowEnd": session_iso,
        "windowTradingDays": 1,
        "blockingCodes": list(blocking_codes),
        "quantMode": score.get("mode") or recipe.quant_mode,
        "quantObjectId": score.get("objectId") or recipe.quant_object_id,
        "quantVersion": score.get("version") or recipe.quant_version,
        "quantInputDigest": score.get("inputDigest"),
    }
    verdict = ReadinessVerdict(
        ready=ready,
        session_date=session,
        data_cutoff_at=cutoff,
        data_through=session_iso,
        universe_count=universe_count,
        eligible_count=scored_count,
        excluded_explainable_count=explainable,
        unknown_missing_count=unknown_count,
        invalid_count=0,
        blocking_reasons=tuple(blocking),
        blocking_codes=blocking_codes,
        records=tuple(records),
        coverage_summary=coverage_summary,
        evidence_status=evidence_status,
        data_quality=data_quality,
        window_dates=(session_iso,),
        tentative=tentative,
        missing_stocks=tuple(missing),
        missing_limit=missing_limit,
        complete_count=complete_count,
    )
    if not ready:
        return bundle, verdict, None

    reverse = recipe.rank_direction == "desc"
    ordered = sorted(
        scored_rows,
        key=lambda row: ((-_score_of(row), str(row.get("symbol") or ""), str(row.get("instrumentId") or ""))
                         if reverse else
                         (_score_of(row), str(row.get("symbol") or ""), str(row.get("instrumentId") or ""))),
    )
    ranking: list[dict[str, Any]] = []
    tie_pairs = 0
    for pos, row in enumerate(ordered, start=1):
        value = _score_of(row)
        if pos > 1 and value == _score_of(ordered[pos - 2]):
            tie_pairs += 1
        raw_score = row.get("rawScore")
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)) or not math.isfinite(float(raw_score)):
            raw_score = value
        ranking.append({
            "rank": pos,
            "instrumentId": str(row.get("instrumentId") or row.get("symbol")),
            "symbol": str(row.get("symbol") or row.get("instrumentId")),
            "name": row.get("name"),
            "score": value,
            "rawValue": float(raw_score),
            "rawVolatility": None,
            "industry": None,
            "rawClose": None,
            "adjustedClose": None,
            "marketCap": None,
            "selected": pos <= recipe.top_n,
            "weight": None,
            "direction": None,
            "reasonCodes": [],
        })
    top_list = ranking[:recipe.top_n]
    exclusions: list[dict[str, Any]] = []
    seen_excluded: set[str] = set()
    for row in rows:
        if row.get("eligible", True) and _score_of(row) is not None:
            continue
        iid = str(row.get("instrumentId") or row.get("symbol") or "")
        seen_excluded.add(iid)
        if iid in suspended_ids:
            exclusions.append({
                "instrumentId": iid,
                "symbol": str(row.get("symbol") or iid),
                "name": row.get("name"),
                "coverageClass": CoverageClass.CONFIRMED_SUSPENDED.value,
                "exclusionCode": "confirmed_suspended",
                "reason": t("Confirmed suspended"),
                "evidence": {"suspension": suspended_missing[iid]["evidence"],
                             "rawScore": row.get("rawScore")},
            })
        else:
            exclusions.append({
                "instrumentId": iid,
                "symbol": str(row.get("symbol") or iid),
                "name": row.get("name"),
                "coverageClass": CoverageClass.NOT_APPLICABLE.value
                if str(row.get("exclusionCode") or "") not in {"new_listing", "insufficient_history"}
                else CoverageClass.INSUFFICIENT_HISTORY.value,
                "exclusionCode": row.get("exclusionCode") or "excluded",
                "reason": row.get("exclusionReason"),
                "evidence": {"rawScore": row.get("rawScore")},
            })
    for iid, evidence in suspended_missing.items():
        if iid in seen_excluded:
            continue
        item = next((entry for entry in missing_all
                     if str(entry.get("instrumentId") or entry.get("symbol") or "") == iid), {})
        exclusions.append({
            "instrumentId": iid,
            "symbol": str(item.get("symbol") or iid),
            "name": item.get("name"),
            "coverageClass": CoverageClass.CONFIRMED_SUSPENDED.value,
            "exclusionCode": "confirmed_suspended",
            "reason": t("Confirmed suspended"),
            "evidence": {"suspension": evidence["evidence"]},
        })
    exclusions.sort(key=lambda item: (str(item.get("symbol") or ""), str(item.get("instrumentId") or "")))
    outcome = Outcome.SELECTED if ranking else Outcome.EMPTY
    computation = WatchComputation(
        readiness=verdict,
        outcome=outcome,
        universe_count=universe_count,
        ranked_count=len(ranking),
        selected_count=len(top_list),
        excluded_count=len(exclusions),
        ranking=tuple(ranking),
        top_list=tuple(top_list),
        exclusions=tuple(exclusions),
        preprocessing_stats={
            "quantMode": score.get("mode") or recipe.quant_mode,
            "quantVersion": score.get("version") or recipe.quant_version,
            "candidatesBeforePreprocess": scored_count,
            "validAfterPreprocess": len(ranking),
            "tiePairs": tie_pairs,
        },
    )
    return bundle, verdict, computation


def _default_cutoff(session: date, timezone: str) -> str:
    zone = ZoneInfo(timezone)
    moment = datetime(session.year, session.month, session.day, 15, 0, 0, tzinfo=zone)
    return moment.isoformat()
