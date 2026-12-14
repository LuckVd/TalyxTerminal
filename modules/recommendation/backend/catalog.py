"""Completed Quant backtest catalog, read-only preflight, and verified history import.

Every read from Quant goes through the module's own ``ctx`` over the generated public
:class:`QuantClient` and :class:`QuantEvidenceSource` (``quant.list_objects``,
``quant.list_runs(scope="workspace", state="completed")``, ``quant.read_run(part="materials")``,
and optionally ``quant.read_run(part="code")``). No backtest is ever started, no file
outside returned material references is opened, and no OS/machine path is ever leaked in
answers or errors.

Two history capabilities are supported:
- ``ranked_history``: completed strategy backtests carrying frozen decision, full ranking,
  signal, constituent and rebalance ledger evidence. Verified with
  :func:`consume_materials(..., extract=True)` and recorded via
  :func:`record_run_history_async` (``decision`` + ``simulation`` channels).
- ``execution_only``: completed strategy backtests without decision/ranking evidence that
  carry verified simulated order/fill artifacts. Recorded directly through
  :meth:`Store.publish_history_batch` (``simulation`` channel only, ``mode=replay``,
  ``validity=historical``, ``notify=False``).

Every imported binding is history-only (no ``watch`` channel, ``AdapterKind.RANKED_TARGETS``),
records a ``parity="passed"`` validation receipt, remains ``disabled``, and is never
activated for live forward runs.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import posixpath
import re
import uuid
from collections import Counter
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any

from talyx_sdk import ContractError

from modules.quant.public.python.client import QuantClient

from .adapters.ranked import RankedHistoryAdapter, datetime_of_ms, identity_of
from .domain import (
    SCHEMA_VERSION,
    AdapterKind,
    BindingConfig,
    Channel,
    DomainError,
    LongOnlyEqualBudget,
    Mode,
    Outcome,
    Publication,
    SignalPin,
    Validity,
    content_digest,
    request_key,
    slot_identity,
    utc_ms_to_iso,
)
from .history import (
    assert_adapter_supported,
    assert_frozen_config,
    assert_source_identity,
    audit_batch_failure,
    evidence_manifest,
    stored_revision_config,
    validated_ownership_proof,
)
from .providers.evidence import (
    CANONICAL_ARTIFACTS,
    ORDER_SIDES,
    PILOT8,
    REQUIRED_REPORTS,
    RESULT_INDEX_REFERENCE,
    SIGNATURES,
    SUPPORTED_SUFFIXES,
    TITLE_QUALIFIER,
    GoldenExpectations,
    ReferenceSet,
    consume_materials,
    resolve_index_reference,
)
from .providers.quant_probe import read_run_materials
from .providers.run_source import QuantEvidenceSource
from .store import Store

CATALOG_ACTOR = "catalog-history"
MAX_COMPLETED_RUNS = 50
_PAGE_LIMIT = 100
_MAX_PAGES = 50
_WEIGHT_TOLERANCE = 1e-9
_OVERFILL_TOLERANCE = 1e-9

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PROFILE_PATTERN = re.compile(
    r"(?:^|[\s（(\[【])(?:策略\s*#?|strategy\s*#?|#)(8|4|1)(?!\d)",  # i18n: ignore
    re.IGNORECASE,
)

_ORDERS_REFERENCE = "output/strategy/orders.parquet"
_FILLS_REFERENCE = "output/strategy/fills.parquet"
_EXECUTION_ORDER_COLUMNS = ("id", "time", "instrument", "side", "qty", "filled", "price", "status", "reason")
_EXECUTION_FILL_COLUMNS = ("instrument", "time", "side", "price", "quantity")
_UNSUPPORTED_RUN_KINDS = frozenset({"sweep", "walkForward", "walk_forward", "combine", "publish"})
_MARKET_TIMEZONES = {"CN": "Asia/Shanghai", "HK": "Asia/Hong_Kong", "US": "America/New_York"}
_CALENDAR_TIMEZONES = {
    "XSHG": "Asia/Shanghai",
    "XSHE": "Asia/Shanghai",
    "XHKG": "Asia/Hong_Kong",
    "XNYS": "America/New_York",
    "XNAS": "America/New_York",
}


# ── Pure identity, profile and validation helpers ────────────────────────────────────────────────────────────────


def history_binding_id(workspace_id: str, object_id: str, run_id: str) -> str:
    """Deterministic UUIDv5 history binding id for one (workspace, object, run)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"talyx:history:{workspace_id}:{object_id}:{run_id}"))


def detect_profile(name: str | None, *, run_id: str | None = None) -> str | None:
    """Identify known pilot profile ('#8'/'#4'/'#1') from strategy name or registered baseline; else None."""
    if isinstance(name, str) and name.strip():
        match = _PROFILE_PATTERN.search(name.strip())
        if match:
            return f"#{match.group(1)}"
    if run_id == PILOT8.run_id:
        return "#8"
    return None


def _validate_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.match(value):
        raise DomainError(code="invalid_input", message="invalid identifier", details={"field": field})
    return value


def _safe_code(error: BaseException) -> str:
    code = getattr(error, "code", None)
    return str(code) if isinstance(code, str) and code else type(error).__name__


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(float(value))


def _strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _created_at_sort_key(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(float(value)):
        numeric = float(value)
        return int(numeric) if numeric > 1e14 else int(numeric * 1000)
    if isinstance(value, str) and value.strip():
        try:
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            return int(moment.timestamp() * 1_000_000)
        except ValueError:
            return 0
    return 0


def _canonical_params_digest(value: Any) -> str | None:
    try:
        encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
    except (TypeError, ValueError):
        return None


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


# ── Parquet & index helpers (worker-thread only, reference-bound) ────────────────────────────────────────────────


def _parquet_file(path: str):
    import pyarrow.parquet as parquet

    return parquet.ParquetFile(path)


def _parquet_meta(path: str) -> tuple[int, list[str]]:
    reader = _parquet_file(path)
    return int(reader.metadata.num_rows), [column.name for column in reader.schema_arrow]


def _parquet_rows(path: str, columns: list[str]) -> list[dict] | None:
    try:
        reader = _parquet_file(path)
        available = {column.name for column in reader.schema_arrow}
        selected = [column for column in columns if column in available]
        return reader.read(columns=selected or None).to_pylist()
    except Exception:  # noqa: BLE001 - unreadable parquet becomes a structured code, never a machine path
        return None


def _match_report(artifacts: list[dict], title: str) -> tuple[dict | None, str | None]:
    tables = [entry for entry in artifacts if entry.get("kind") == "table"]
    exact = [entry for entry in tables if entry.get("title") == title]
    if len(exact) > 1:
        return None, "report_title_duplicate"
    if exact:
        return exact[0], None
    qualified = [
        entry
        for entry in tables
        if isinstance(entry.get("title"), str) and entry["title"].startswith(title + TITLE_QUALIFIER)
    ]
    if len(qualified) > 1:
        return None, "report_multi_account_unsupported"
    if qualified:
        return qualified[0], None
    return None, "report_missing"


def _market_and_timezone(info: dict, invocation: dict) -> tuple[str, str]:
    sources = info.get("sources") if isinstance(info.get("sources"), list) else []
    for source in sources:
        if not isinstance(source, dict):
            continue
        instrument = source.get("instrument") if isinstance(source.get("instrument"), dict) else {}
        venue = instrument.get("venueId")
        calendar = instrument.get("calendarId")
        if isinstance(venue, str) and venue:
            tz = _CALENDAR_TIMEZONES.get(calendar or "") or _MARKET_TIMEZONES.get(venue) or "Asia/Shanghai"
            return venue, tz
    instruments = info.get("instruments") if isinstance(info.get("instruments"), list) else []
    for entry in instruments:
        if isinstance(entry, dict) and isinstance(entry.get("venue"), str) and entry["venue"]:
            venue = entry["venue"]
            return venue, _MARKET_TIMEZONES.get(venue, "Asia/Shanghai")
    selection = ((invocation.get("index") or {}).get("selection") or {}).get("instrument") \
        if isinstance(invocation.get("index"), dict) else None
    if isinstance(selection, dict) and isinstance(selection.get("venueId"), str) and selection["venueId"]:
        venue = selection["venueId"]
        tz = _CALENDAR_TIMEZONES.get(selection.get("calendarId") or "") or _MARKET_TIMEZONES.get(venue) or "Asia/Shanghai"
        return venue, tz
    return "CN", "Asia/Shanghai"


# ── Lightweight structural classification (for list_completed_runs & preflight entry) ────────────────────────────


def _inspect_structure(materials: Any, run_id: str) -> dict[str, Any]:
    """Fast, read-only structural classification using only returned material references (no full table scan)."""
    def unsupported(reason: str) -> dict[str, Any]:
        return {"capability": "unsupported", "channels": [], "reason": reason}

    if not isinstance(materials, dict):
        return unsupported("materials_unavailable")
    if materials.get("runId") != run_id:
        return unsupported("run_identity_mismatch")
    if materials.get("state") != "completed":
        return unsupported("run_state_mismatch")
    if materials.get("kind") != "strategy":
        return unsupported("run_kind_mismatch")

    paths = materials.get("paths")
    if not isinstance(paths, dict) or not paths:
        return unsupported("no_references")
    references = ReferenceSet(paths)
    if references.unsafe:
        return unsupported("reference_unsafe")
    if not references.names():
        return unsupported("no_references")

    for required in (RESULT_INDEX_REFERENCE, CANONICAL_ARTIFACTS["invocation"], CANONICAL_ARTIFACTS["info"]):
        file_path = references.file_of(required)
        if file_path is None or not os.path.isfile(file_path):
            return unsupported("missing_history_artifacts")

    try:
        index = references.read_json(RESULT_INDEX_REFERENCE)
        invocation = references.read_json(CANONICAL_ARTIFACTS["invocation"])
        info = references.read_json(CANONICAL_ARTIFACTS["info"])
    except (OSError, ValueError, LookupError):
        return unsupported("reference_unreadable")

    if not (isinstance(index, dict) and isinstance(invocation, dict) and isinstance(info, dict)):
        return unsupported("reference_unreadable")
    if index.get("runId") != run_id or invocation.get("runId") != run_id:
        return unsupported("run_identity_mismatch")
    if index.get("status") != "completed":
        return unsupported("index_status_mismatch")
    if index.get("operation") != "strategy.backtest" or invocation.get("operation") != "strategy.backtest":
        return unsupported("run_operation_mismatch")

    artifacts = [entry for entry in (index.get("artifacts") or []) if isinstance(entry, dict)]
    index_dir = posixpath.dirname(RESULT_INDEX_REFERENCE)
    table_titles = {entry.get("title") for entry in artifacts if entry.get("kind") == "table"}
    has_ranked_markers = (
        "Signal rebalances" in table_titles
        or "Signal ranking" in table_titles
        or references.has(CANONICAL_ARTIFACTS["ledger"])
    )

    if has_ranked_markers:
        resolved: dict[str, dict[str, Any]] = {}
        for spec in REQUIRED_REPORTS:
            found, problem = _match_report(artifacts, spec["title"])
            if found is None:
                return unsupported(problem or "report_missing")
            key, path, problem = resolve_index_reference(references, index_dir, found.get("name"))
            if problem is not None or key is None or path is None:
                return unsupported(problem or "reference_missing")
            if not key.endswith(SUPPORTED_SUFFIXES):
                return unsupported("format_unsupported")
            if not os.path.isfile(path):
                return unsupported("reference_file_missing")
            try:
                rows, columns = _parquet_meta(path)
            except Exception:  # noqa: BLE001
                return unsupported("reference_unreadable")
            if not set(spec["columns"]) <= set(columns):
                return unsupported("report_columns_mismatch")
            resolved[spec["role"]] = {"name": key, "rows": rows}

        for role in ("signals", "ledger"):
            artifact_key = CANONICAL_ARTIFACTS[role]
            path = references.file_of(artifact_key)
            if path is None or not os.path.isfile(path):
                return unsupported("reference_missing")
            try:
                _, columns = _parquet_meta(path)
            except Exception:  # noqa: BLE001
                return unsupported("reference_unreadable")
            if not set(SIGNATURES[role]) <= set(columns):
                return unsupported("artifact_columns_mismatch")

        index_cfg = invocation.get("index")
        if not isinstance(index_cfg, dict) or not isinstance(index_cfg.get("members"), list):
            return unsupported("invocation_members_missing")
        lib_values = invocation.get("libraryValues")
        lib_items = lib_values.get("items") if isinstance(lib_values, dict) else None
        if not isinstance(lib_items, list) or len(lib_items) != 1 or not isinstance(lib_items[0], dict):
            return unsupported("signal_pin_not_unique")
        pin = lib_items[0]
        if (
            not isinstance(pin.get("name"), str)
            or not pin["name"]
            or not _strict_int(pin.get("version"))
            or not isinstance(pin.get("versionId"), str)
            or not pin["versionId"]
            or not isinstance(pin.get("fields"), list)
            or not pin["fields"]
        ):
            return unsupported("signal_pin_mismatch")
        if resolved["decisions"]["rows"] <= 0 or resolved["ranking"]["rows"] <= 0:
            return unsupported("no_decision_evidence")
        return {
            "capability": "ranked_history",
            "channels": [Channel.DECISION.value, Channel.SIMULATION.value],
            "reason": None,
            "references": references,
            "index": index,
            "invocation": invocation,
            "info": info,
            "resolved": resolved,
            "artifacts": artifacts,
            "indexDir": index_dir,
        }

    # Execution-only path: no ranked decision evidence; verify simulated orders/fills structure.
    orders_path = references.file_of(_ORDERS_REFERENCE)
    if orders_path is None or not os.path.isfile(orders_path):
        return unsupported("missing_execution_artifacts")
    try:
        orders_rows, order_cols = _parquet_meta(orders_path)
    except Exception:  # noqa: BLE001
        return unsupported("reference_unreadable")
    if not set(_EXECUTION_ORDER_COLUMNS) <= set(order_cols):
        return unsupported("execution_columns_mismatch")
    if orders_rows <= 0:
        return unsupported("no_execution_events")

    fills_path = references.file_of(_FILLS_REFERENCE)
    if fills_path is not None:
        if not os.path.isfile(fills_path):
            return unsupported("reference_file_missing")
        try:
            _, fill_cols = _parquet_meta(fills_path)
        except Exception:  # noqa: BLE001
            return unsupported("reference_unreadable")
        if not set(_EXECUTION_FILL_COLUMNS) <= set(fill_cols):
            return unsupported("execution_columns_mismatch")

    return {
        "capability": "execution_only",
        "channels": [Channel.SIMULATION.value],
        "reason": "no_decision_evidence",
        "references": references,
        "index": index,
        "invocation": invocation,
        "info": info,
        "artifacts": artifacts,
        "indexDir": index_dir,
    }


# ── Ranked contract derivation & full verification ───────────────────────────────────────────────────────────────


def _infer_ranking_direction(ranking_rows: list[dict]) -> str | None:
    by_section: dict[str, list[dict]] = {}
    for row in ranking_rows:
        by_section.setdefault(str(row.get("ts_available")), []).append(row)
    for section in sorted(by_section, key=lambda key: int(key) if key.isdigit() else 0):
        rows = by_section[section]
        if any(not _strict_int(row.get("rank")) or not _finite(row.get("value")) for row in rows):
            return None
        ordered = sorted(rows, key=lambda row: int(row["rank"]))
        scores = [float(row["value"]) for row in ordered]
        if len(scores) < 2 or scores[0] == scores[-1]:
            continue
        if scores == sorted(scores):
            return "ascending"
        if scores == sorted(scores, reverse=True):
            return "descending"
        return None
    return "ascending"


def _derive_ranked_contract(
    references: ReferenceSet, resolved: dict[str, dict[str, Any]], invocation: dict, run_id: str
) -> tuple[GoldenExpectations | None, LongOnlyEqualBudget | None, str | None]:
    if run_id == PILOT8.run_id:
        cash_weight = round(1.0 - float(PILOT8.per_section_targets or 0) * float(PILOT8.weight_each or 0.0), 10)
        return PILOT8, LongOnlyEqualBudget(weight_each=float(PILOT8.weight_each or 0.0), cash_weight=cash_weight), None

    decisions_path = references.file_of(resolved["decisions"]["name"])
    ranking_path = references.file_of(resolved["ranking"]["name"])
    if decisions_path is None or ranking_path is None:
        return None, None, "reference_missing"

    decision_rows = _parquet_rows(decisions_path, ["ts_available", "state", "version"])
    ranking_rows = _parquet_rows(ranking_path, ["ts_available", "rank", "value", "weight"])
    if decision_rows is None or ranking_rows is None:
        return None, None, "reference_unreadable"

    accepted = [str(row["ts_available"]) for row in decision_rows if row.get("state") == "rebalanced"]
    if not accepted:
        return None, None, "no_accepted_decisions"

    direction = _infer_ranking_direction(ranking_rows)
    if direction is None:
        return None, None, "ranking_order_mismatch"

    params = invocation.get("params")
    if not isinstance(params, dict):
        return None, None, "params_digest_mismatch"
    params_digest = _canonical_params_digest(params)
    if params_digest is None:
        return None, None, "params_digest_mismatch"

    pin = invocation["libraryValues"]["items"][0]
    signal_name = pin["name"]
    fields = pin["fields"]
    requested_field = params.get("signal_field")
    signal_field = requested_field if isinstance(requested_field, str) and requested_field in fields else fields[0]
    signal_version = int(pin["version"])
    signal_version_id = str(pin["versionId"])

    per_section_targets: int | None = None
    weight_each: float | None = None
    invest_fraction: float | None = None
    budget: LongOnlyEqualBudget | None = None

    short_n = params.get("short_n")
    no_shorting = short_n is None or (isinstance(short_n, (int, float)) and not isinstance(short_n, bool) and short_n == 0)
    if (
        params.get("weighting") == "equal"
        and no_shorting
        and _strict_int(params.get("top_n"))
        and int(params["top_n"]) > 0
        and _finite(params.get("invest_fraction"))
        and 0.0 < float(params["invest_fraction"]) <= 1.0
    ):
        per_section_targets = int(params["top_n"])
        invest_fraction = float(params["invest_fraction"])
        weight_each = invest_fraction / per_section_targets
        cash_weight = max(0.0, round(1.0 - invest_fraction, 12))
        budget = LongOnlyEqualBudget(weight_each=weight_each, cash_weight=cash_weight)
    else:
        positive_rows = [
            row
            for row in ranking_rows
            if _finite(row.get("weight")) and float(row["weight"]) > 0.0
        ]
        counts = Counter(str(row["ts_available"]) for row in positive_rows)
        unique_counts = set(counts.values())
        if len(unique_counts) == 1 and set(counts) == set(accepted):
            n_each = next(iter(unique_counts))
            sample_w = float(positive_rows[0]["weight"])
            if all(abs(float(row["weight"]) - sample_w) <= _WEIGHT_TOLERANCE for row in positive_rows):
                total_w = n_each * sample_w
                if 0.0 < total_w <= 1.0 + _WEIGHT_TOLERANCE:
                    per_section_targets = n_each
                    weight_each = sample_w
                    invest_fraction = min(1.0, total_w)
                    cash_weight = max(0.0, round(1.0 - total_w, 12))
                    budget = LongOnlyEqualBudget(weight_each=weight_each, cash_weight=cash_weight)

    if per_section_targets is None or weight_each is None:
        return None, None, "non_equal_budget_unsupported"

    expectations = GoldenExpectations(
        name=f"frozen-{run_id}",
        run_id=run_id,
        state="completed",
        operation="strategy.backtest",
        object_kind="strategy",
        decisions=len(accepted),
        ranking_rows=len(ranking_rows),
        ranking_sections=len(accepted),
        ranking_direction=direction,
        per_section_targets=per_section_targets,
        weight_each=weight_each,
        invest_fraction=invest_fraction,
        signal_name=signal_name,
        signal_field=signal_field,
        signal_version=signal_version,
        signal_version_id=signal_version_id,
        params_digest=params_digest,
    )
    return expectations, budget, None


def _validate_execution_order(row: dict) -> tuple[dict[str, Any] | None, str | None]:
    raw_time = row.get("time")
    if not _finite(raw_time) or float(raw_time) <= 0 or float(raw_time) != int(raw_time):
        return None, "execution_order_invalid"
    instrument = row.get("instrument")
    if not isinstance(instrument, str) or not instrument.strip():
        return None, "execution_order_invalid"
    side = row.get("side")
    if not isinstance(side, str) or side not in ORDER_SIDES:
        return None, "execution_order_side_invalid"
    status = row.get("status")
    if not isinstance(status, str) or not status.strip():
        return None, "execution_order_invalid"
    reason = row.get("reason")
    if reason is not None and not isinstance(reason, str):
        return None, "execution_order_invalid"
    qty, filled = row.get("qty"), row.get("filled")
    if not _finite(qty) or float(qty) < 0.0 or not _finite(filled) or float(filled) < 0.0:
        return None, "execution_order_quantity_invalid"
    if float(filled) > float(qty) + _OVERFILL_TOLERANCE:
        return None, "execution_order_overfill"
    price = row.get("price")
    if price is not None and (not _finite(price) or float(price) < 0.0):
        return None, "execution_order_quantity_invalid"
    filled_at = row.get("filledAt")
    if filled_at is not None and (not _finite(filled_at) or float(filled_at) <= 0):
        return None, "execution_order_invalid"
    order_id = row.get("id")
    if order_id is not None and not isinstance(order_id, str):
        return None, "execution_order_invalid"
    return {
        "id": order_id,
        "time": int(raw_time),
        "instrument": instrument,
        "side": side,
        "qty": float(qty),
        "filled": float(filled),
        "price": float(price) if price is not None else None,
        "status": status,
        "filledAt": int(filled_at) if filled_at is not None else None,
        "reason": reason,
    }, None


def _verify_execution_only(structure: dict[str, Any]) -> dict[str, Any]:
    references: ReferenceSet = structure["references"]
    artifacts: list[dict] = structure["artifacts"]
    index_dir: str = structure["indexDir"]
    invocation: dict = structure["invocation"]
    info: dict = structure["info"]

    def fail(reason: str) -> dict[str, Any]:
        return {
            "verified": False,
            "capability": "unsupported",
            "channels": [],
            "reason": reason,
            "totals": {},
        }

    consumed_keys = [RESULT_INDEX_REFERENCE, CANONICAL_ARTIFACTS["invocation"], CANONICAL_ARTIFACTS["info"], _ORDERS_REFERENCE]
    if references.has(_FILLS_REFERENCE):
        consumed_keys.append(_FILLS_REFERENCE)

    digests: dict[str, str] = {}
    for key in consumed_keys:
        try:
            digest = references.sha256(key)
        except OSError:
            return fail("reference_file_missing")
        if not digest:
            return fail("reference_missing")
        digests[key] = digest

    orders_path = references.file_of(_ORDERS_REFERENCE)
    raw_orders = _parquet_rows(
        orders_path or "",
        ["id", "time", "instrument", "side", "type", "qty", "filled", "price", "status", "filledAt", "reason"],
    )
    if raw_orders is None:
        return fail("reference_unreadable")
    if not raw_orders:
        return fail("no_execution_events")

    orders_report, _ = _match_report(artifacts, "Orders")
    if orders_report is not None:
        declared_rows = orders_report.get("rows")
        if _strict_int(declared_rows) and int(declared_rows) != len(raw_orders):
            return fail("index_row_mismatch")
        rep_key, rep_path, rep_err = resolve_index_reference(references, index_dir, orders_report.get("name"))
        if rep_err is None and rep_key is not None and rep_path is not None and os.path.isfile(rep_path):
            try:
                actual_rows, _ = _parquet_meta(rep_path)
            except Exception:  # noqa: BLE001
                return fail("reference_unreadable")
            if actual_rows != len(raw_orders):
                return fail("index_row_mismatch")

    validated_orders: list[dict[str, Any]] = []
    for row in raw_orders:
        cleaned, err = _validate_execution_order(row)
        if err is not None or cleaned is None:
            return fail(err or "execution_order_invalid")
        validated_orders.append(cleaned)

    fills_count: int | None = None
    if references.has(_FILLS_REFERENCE):
        fills_rows = _parquet_rows(references.file_of(_FILLS_REFERENCE) or "", list(_EXECUTION_FILL_COLUMNS))
        if fills_rows is None:
            return fail("reference_unreadable")
        for row in fills_rows:
            if (
                not isinstance(row.get("instrument"), str)
                or not row["instrument"].strip()
                or not _finite(row.get("time"))
                or float(row["time"]) <= 0
                or not _finite(row.get("price"))
                or float(row["price"]) < 0.0
                or not _finite(row.get("quantity"))
                or float(row["quantity"]) < 0.0
            ):
                return fail("execution_fill_invalid")
        fills_count = len(fills_rows)
        fills_report, _ = _match_report(artifacts, "Fills")
        if fills_report is not None and _strict_int(fills_report.get("rows")) and int(fills_report["rows"]) != fills_count:
            return fail("index_row_mismatch")

    for key, original in digests.items():
        try:
            if references.sha256(key) != original:
                return fail("digest_unstable")
        except OSError:
            return fail("digest_unstable")

    _, timezone = _market_and_timezone(info, invocation)
    grouped: dict[date, list[dict[str, Any]]] = {}
    for idx, order in enumerate(validated_orders):
        session_day = datetime_of_ms(order["time"], timezone).date()
        grouped.setdefault(session_day, []).append({**order, "_seq": idx})
    grouped_days: list[tuple[date, list[dict[str, Any]]]] = []
    for session_day in sorted(grouped):
        day_orders = sorted(grouped[session_day], key=lambda item: (item["time"], item.get("id") or "", item["_seq"]))
        grouped_days.append((session_day, [{k: v for k, v in item.items() if k != "_seq"} for item in day_orders]))

    times = [order["time"] for order in validated_orders]
    filled_orders = sum(1 for order in validated_orders if order["status"] == "Filled")
    rejected_orders = sum(1 for order in validated_orders if order["status"] == "Rejected")
    totals = {
        "decisionEvents": 0,
        "acceptedSections": 0,
        "skippedEvents": 0,
        "simulationSections": len(grouped_days),
        "orders": len(validated_orders),
        "fills": fills_count if fills_count is not None else filled_orders,
        "rejected": rejected_orders,
        "firstOrder": utc_ms_to_iso(min(times)),
        "lastOrder": utc_ms_to_iso(max(times)),
    }
    return {
        "verified": True,
        "capability": "execution_only",
        "channels": [Channel.SIMULATION.value],
        "reason": "no_decision_evidence",
        "totals": totals,
        "groupedDays": grouped_days,
        "digests": digests,
        "consumed": sorted(digests),
        "invocation": invocation,
        "info": info,
    }


def _verify_materials(materials: Any, *, ownership: dict, run_id: str) -> dict[str, Any]:
    """Full read-only verification over returned material references (runs on worker thread)."""
    structure = _inspect_structure(materials, run_id)
    capability = structure["capability"]
    if capability == "unsupported":
        return {
            "verified": False,
            "capability": "unsupported",
            "channels": [],
            "reason": structure["reason"],
            "totals": {},
        }

    if capability == "execution_only":
        return _verify_execution_only(structure)

    # ranked_history: derive frozen contract expectations and run official consume_materials(extract=True).
    expectations, budget, problem = _derive_ranked_contract(
        structure["references"], structure["resolved"], structure["invocation"], run_id
    )
    if problem is not None or expectations is None:
        return {
            "verified": False,
            "capability": "unsupported",
            "channels": [],
            "reason": problem or "expectations_unresolved",
            "totals": {},
        }

    cash_contract = budget.as_rule() if budget is not None else None
    report = consume_materials(
        materials,
        expectations,
        request_run_id=run_id,
        ownership=ownership,
        extract=True,
        cash_contract=cash_contract,
    )
    extraction = report.get("extraction")
    if report.get("verdict") != "passed" or not extraction:
        failed_codes = [
            entry.get("code")
            for entry in (report.get("checks") or [])
            if entry.get("status") == "failed" and entry.get("code")
        ]
        limit_codes = [entry.get("code") for entry in (report.get("limitations") or []) if entry.get("code")]
        reason = failed_codes[0] if failed_codes else (limit_codes[0] if limit_codes else "evidence_not_verified")
        return {
            "verified": False,
            "capability": "unsupported",
            "channels": [],
            "reason": str(reason),
            "totals": {},
        }

    ext_totals = extraction["totals"]
    gold = report.get("gold") or {}
    sections = extraction.get("sections") or []
    sim_sections = sum(1 for section in sections if (section.get("simulation") or {}).get("ordersCount", 0) > 0)
    total_orders = sum((section.get("simulation") or {}).get("ordersCount", 0) for section in sections)
    totals = {
        "decisionEvents": ext_totals["decisionEvents"],
        "acceptedSections": ext_totals["acceptedSections"],
        "skippedEvents": ext_totals["skippedEvents"],
        "rankingRows": ext_totals["rankingRows"],
        "positiveTargets": ext_totals["positiveTargets"],
        "simulationSections": sim_sections,
        "orders": total_orders,
        "fills": gold.get("fillsRows"),
        "firstDecision": gold.get("firstDecision"),
        "lastDecision": gold.get("lastDecision"),
    }
    return {
        "verified": True,
        "capability": "ranked_history",
        "channels": [Channel.DECISION.value, Channel.SIMULATION.value],
        "reason": None,
        "totals": totals,
        "expectations": expectations,
        "budget": budget,
        "report": report,
        "digests": report.get("digests") or {},
        "consumed": report.get("consumedReferences") or [],
        "invocation": structure["invocation"],
        "info": structure["info"],
    }


# ── Public Quant client paging & source digest helpers ───────────────────────────────────────────────────────────


async def _list_strategy_objects(client: QuantClient, workspace_id: str) -> list[dict]:
    items: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_PAGES):
        payload: dict[str, Any] = {"kind": "strategy", "scope": "workspace", "limit": _PAGE_LIMIT}
        if cursor is not None:
            payload["cursor"] = cursor
        try:
            page = await client.list_objects(payload, workspace=workspace_id)
        except ContractError as error:
            raise DomainError(
                code="quant_query_failed",
                message="failed to list strategy objects",
                details={"reason": _safe_code(error)},
            ) from None
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            break
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("workspaceId") != workspace_id:
                continue
            if row.get("kind") not in (None, "strategy"):
                continue
            if isinstance(row.get("objectId"), str) and row["objectId"]:
                items.append(row)
        next_cursor = page.get("nextCursor") if isinstance(page, dict) else None
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return items


async def _list_object_completed_runs(client: QuantClient, workspace_id: str, object_id: str) -> list[dict]:
    items: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_PAGES):
        payload: dict[str, Any] = {
            "objectId": object_id,
            "scope": "workspace",
            "state": "completed",
            "limit": _PAGE_LIMIT,
        }
        if cursor is not None:
            payload["cursor"] = cursor
        try:
            page = await client.list_runs(payload, workspace=workspace_id)
        except ContractError:
            break
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            break
        for row in rows:
            if not isinstance(row, dict):
                continue
            if "workspaceId" in row and row.get("workspaceId") != workspace_id:
                continue
            if row.get("state") != "completed":
                continue
            if isinstance(row.get("runId"), str) and row["runId"]:
                items.append(row)
        next_cursor = page.get("nextCursor") if isinstance(page, dict) else None
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return items


async def _lookup_object_name(client: QuantClient, workspace_id: str, object_id: str) -> str:
    try:
        objects = await _list_strategy_objects(client, workspace_id)
    except DomainError:
        return ""
    for item in objects:
        if item.get("objectId") == object_id and isinstance(item.get("name"), str):
            return item["name"]
    return ""


async def _compute_source_digest(
    client: QuantClient,
    workspace_id: str,
    run_id: str,
    *,
    invocation: dict,
    digests: dict[str, str],
) -> str:
    """Hash frozen strategy source from public quant.read_run(part='code'), falling back to frozen artifact digests."""
    chunks: dict[str, list[str]] = {}
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_PAGES):
        payload: dict[str, Any] = {"runId": run_id, "part": "code"}
        if cursor is not None:
            payload["cursor"] = cursor
        try:
            page = await client.read_run(payload, workspace=workspace_id)
        except Exception:  # noqa: BLE001 - best-effort public code read; falls back to frozen artifact digests
            chunks.clear()
            break
        files = ((page.get("data") or {}).get("files")) if isinstance(page, dict) else None
        if not isinstance(files, list):
            break
        for item in files:
            if isinstance(item, dict) and isinstance(item.get("file"), str):
                text = item.get("text")
                if isinstance(text, str) and text:
                    chunks.setdefault(item["file"], []).append(text)
        raw_next = page.get("nextCursor") if isinstance(page, dict) else None
        if raw_next is None and isinstance(page, dict) and isinstance(page.get("data"), dict):
            next_offset = page["data"].get("nextOffset")
            if isinstance(next_offset, int) and not isinstance(next_offset, bool):
                raw_next = str(next_offset)
        next_cursor = raw_next if isinstance(raw_next, str) else None
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    if chunks:
        return content_digest({name: "".join(parts) for name, parts in sorted(chunks.items())})
    return content_digest(
        {
            "entry": invocation.get("entry"),
            "definition": invocation.get("definition"),
            "invocationDigest": digests.get(CANONICAL_ARTIFACTS["invocation"]),
            "indexDigest": digests.get(RESULT_INDEX_REFERENCE),
        }
    )


# ── Binding construction & atomic history recording ──────────────────────────────────────────────────────────────


def _record_ranked_from_report(
    store: Store,
    *,
    workspace_id: str,
    binding_id: str,
    revision: int,
    run_id: str,
    ownership: dict,
    materials: dict,
    verified: dict[str, Any],
) -> tuple[int, int]:
    """Persist a verified ``consume_materials(extract=True)`` report through the exact M2-B gates and adapter."""
    config = stored_revision_config(store, workspace_id, binding_id, revision)
    adapter = RankedHistoryAdapter()
    wanted = assert_adapter_supported(config, adapter, None)
    validated_ownership_proof(ownership, workspace_id=workspace_id, object_id=config.object_id, run_id=run_id)
    expectations = verified["expectations"]
    assert_source_identity(materials, request_run_id=run_id, config=config, expectations=expectations)
    assert_frozen_config(config, expectations)

    report = verified["report"]
    extraction = report["extraction"]
    source_run_id = extraction["source"]["runId"]
    identity = identity_of(
        config,
        revision,
        source_run_id=source_run_id,
        timezone=config.timezone,
        observed_at=utc_ms_to_iso(_now_ms()),
    )
    digests = report.get("digests") or {}
    consumed = report.get("consumedReferences") or []
    expectation_set = report.get("expectationSet")

    entries: list[dict[str, Any]] = []
    decision_count = 0
    simulation_count = 0
    for section in extraction["sections"]:
        session_date = adapter.session_date(section, config.timezone)
        for channel in (Channel.DECISION, Channel.SIMULATION):
            if channel not in wanted:
                continue
            if channel is Channel.SIMULATION and not section["simulation"]["ordersCount"]:
                continue
            key = request_key(
                slot_identity(workspace_id, config, revision, session_date, channel, Mode.REPLAY),
                {
                    "decisionAtNs": section["decisionAtNs"],
                    "sourceRunId": source_run_id,
                    "channel": channel.value,
                    "adapter": {"kind": config.adapter_kind.value, "version": config.adapter_version},
                },
            )
            entries.append(
                {
                    "bindingId": config.binding_id,
                    "revision": revision,
                    "market": config.market,
                    "sessionDate": session_date,
                    "channel": channel,
                    "mode": Mode.REPLAY,
                    "requestKey": key,
                    "payload": adapter.payload(section, channel, identity=identity),
                    "manifest": evidence_manifest(
                        section,
                        source_run_id=source_run_id,
                        adapter_kind=config.adapter_kind.value,
                        adapter_version=config.adapter_version,
                        digests=digests,
                        consumed=consumed,
                        expectation_set=expectation_set,
                    ),
                    "runId": source_run_id,
                }
            )
            if channel is Channel.DECISION:
                decision_count += 1
            else:
                simulation_count += 1

    try:
        store.publish_history_batch(workspace_id, entries, actor=CATALOG_ACTOR, explicit_validation=True)
    except DomainError as error:
        audit_batch_failure(store, workspace_id, config, error, actor=CATALOG_ACTOR)
        raise
    return decision_count, simulation_count


def _build_binding_config(
    *,
    workspace_id: str,
    object_id: str,
    run_id: str,
    capability: str,
    materials: dict,
    invocation: dict,
    info: dict,
    source_digest: str,
    budget: LongOnlyEqualBudget | None,
) -> BindingConfig:
    binding_id = history_binding_id(workspace_id, object_id, run_id)
    market, timezone = _market_and_timezone(info, invocation)
    params = invocation.get("params") if isinstance(invocation.get("params"), dict) else {}
    params_digest = _canonical_params_digest(params) or content_digest({})
    settings_payload = {
        "settings": materials.get("settings") if isinstance(materials.get("settings"), dict) else {},
        "runSettings": invocation.get("runSettings") if isinstance(invocation.get("runSettings"), dict) else {},
    }
    settings_digest = content_digest(settings_payload)
    backtest = invocation.get("backtest") if isinstance(invocation.get("backtest"), dict) else {}
    engine = str(backtest.get("engine") or "quant")
    operation = str(invocation.get("operation") or "strategy.backtest")
    generation = invocation.get("generation")
    gen = generation if _strict_int(generation) else 1
    engine_identity = f"{engine}:{operation}:v{gen}"

    pins: list[SignalPin] = []
    if capability == "ranked_history":
        lib_items = (invocation.get("libraryValues") or {}).get("items") or []
        for item in lib_items:
            if isinstance(item, dict) and isinstance(item.get("versionId"), str) and item["versionId"]:
                param_name = str(item.get("parameter") or item.get("name") or "signal")
                pins.append(SignalPin(parameter=param_name, version_id=item["versionId"]))

    channels = (
        frozenset({Channel.DECISION, Channel.SIMULATION})
        if capability == "ranked_history"
        else frozenset({Channel.SIMULATION})
    )
    return BindingConfig(
        binding_id=binding_id,
        object_id=object_id,
        baseline_run_id=run_id,
        source_digest=source_digest,
        params_digest=params_digest,
        settings_digest=settings_digest,
        engine_identity=engine_identity,
        adapter_kind=AdapterKind.RANKED_TARGETS,
        adapter_version=1,
        signal_pins=tuple(pins),
        market=market,
        timezone=timezone,
        channels=channels,
        rolling_policy=None,
        budget=budget if capability == "ranked_history" else None,
    )


def _ensure_history_binding(
    store: Store,
    *,
    workspace_id: str,
    config: BindingConfig,
    capability: str,
    totals: dict[str, Any],
    name: str | None = None,
) -> int:
    """Create or idempotently verify the history-only binding (always disabled, never activated for forward)."""
    receipt = {
        "parity": "passed",
        "kind": "ranked-history-import" if capability == "ranked_history" else "execution-only-history-import",
        "capability": capability,
        "objectId": config.object_id,
        "runId": config.baseline_run_id,
        "strategyName": name,
        "totals": totals,
    }
    try:
        existing = store.get_binding(workspace_id, config.binding_id)
    except DomainError as error:
        if error.code != "not_found":
            raise
        revision = store.create_binding(workspace_id, config)
        store.record_revision_validation(workspace_id, config.binding_id, revision, receipt, actor=CATALOG_ACTOR)
        return revision

    revision = int(existing["currentRevision"])
    stored_cfg = stored_revision_config(store, workspace_id, config.binding_id, revision)
    if (
        stored_cfg.object_id != config.object_id
        or stored_cfg.baseline_run_id != config.baseline_run_id
        or stored_cfg.digest() != config.digest()
    ):
        raise DomainError(
            code="conflict",
            message="existing history binding configuration does not match this run",
            details={"bindingId": config.binding_id, "revision": revision},
        )
    rev_record = store.get_revision_config(workspace_id, config.binding_id, revision)
    if not rev_record.get("verifiedAtMs") or (rev_record.get("validation") or {}).get("parity") != "passed":
        store.record_revision_validation(workspace_id, config.binding_id, revision, receipt, actor=CATALOG_ACTOR)
    return revision


def _record_execution_only(
    store: Store,
    *,
    workspace_id: str,
    binding_id: str,
    revision: int,
    run_id: str,
    verified: dict[str, Any],
) -> int:
    """Persist verified execution-only orders as historical replay simulation snapshots in one atomic batch."""
    config = stored_revision_config(store, workspace_id, binding_id, revision)
    if config.baseline_run_id != run_id:
        raise DomainError(code="evidence_not_verified", message="binding baseline run does not match requested run")
    if Channel.SIMULATION not in config.channels or Channel.WATCH in config.channels:
        raise DomainError(code="adapter_channel_unsupported", message="history binding channels are invalid")

    observed_at = utc_ms_to_iso(_now_ms())
    digests = verified["digests"]
    consumed = verified["consumed"]
    entries: list[dict[str, Any]] = []
    for session_day, day_orders in verified["groupedDays"]:
        key = request_key(
            slot_identity(workspace_id, config, revision, session_day, Channel.SIMULATION, Mode.REPLAY),
            {
                "sessionDate": session_day.isoformat(),
                "sourceRunId": run_id,
                "channel": Channel.SIMULATION.value,
                "capability": "execution_only",
                "adapter": {"kind": config.adapter_kind.value, "version": config.adapter_version},
            },
        )
        fill_times = [order["filledAt"] for order in day_orders if order.get("filledAt") is not None]
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "bindingId": config.binding_id,
            "bindingRevision": revision,
            "market": config.market,
            "sessionDate": session_day.isoformat(),
            "channel": Channel.SIMULATION.value,
            "mode": Mode.REPLAY.value,
            "outcome": Outcome.UPDATED.value,
            "validity": Validity.HISTORICAL.value,
            "publication": Publication.RESEARCH_ONLY.value,
            "sourceRunId": run_id,
            "reasonCodes": [],
            "replay": {
                "sourceRunId": run_id,
                "sessionDate": session_day.isoformat(),
                "capability": "execution_only",
                "adapter": {"kind": config.adapter_kind.value, "version": config.adapter_version},
            },
            "observedAt": observed_at,
            "simulation": {
                "ordersCount": len(day_orders),
                "orderStatusCounts": dict(sorted(Counter(order["status"] for order in day_orders).items())),
                "orders": [
                    {
                        "name": order["instrument"],
                        "side": order["side"],
                        "qty": order["qty"],
                        "filled": order["filled"],
                        "price": order["price"],
                        "status": order["status"],
                        "reason": order["reason"],
                    }
                    for order in day_orders
                ],
                "unfilled": [
                    {"name": order["instrument"], "reason": order["reason"]}
                    for order in day_orders
                    if order["status"] != "Filled" or order["filled"] < order["qty"] - _OVERFILL_TOLERANCE
                ],
                "actualWeights": {},
                "executionTimes": {
                    "orderAt": utc_ms_to_iso(min(order["time"] for order in day_orders)),
                    "fillAt": utc_ms_to_iso(max(fill_times)) if fill_times else "unknown",
                    "evidence": "strategy_orders_parquet",
                },
                "explicitZeroTargetSymbols": [],
            },
            "events": [
                {
                    "eventKey": f"{run_id}-{session_day.isoformat()}-order-{idx}",
                    "kind": "order",
                    "tsMs": order["time"],
                    "payload": {
                        "orderId": order.get("id"),
                        "name": order["instrument"],
                        "side": order["side"],
                        "qty": order["qty"],
                        "filled": order["filled"],
                        "price": order["price"],
                        "status": order["status"],
                        "reason": order["reason"],
                        "orderAt": utc_ms_to_iso(order["time"]),
                        "orderAtKnown": True,
                        "fillAt": utc_ms_to_iso(order["filledAt"]) if order.get("filledAt") is not None else None,
                        "timeAnchor": "order_init_time",
                    },
                }
                for idx, order in enumerate(day_orders)
            ],
        }
        manifest = {
            "kind": "execution-only-history-evidence",
            "sourceRunId": run_id,
            "sessionDate": session_day.isoformat(),
            "adapter": {"kind": config.adapter_kind.value, "version": config.adapter_version},
            "extraction": {
                "ordersCount": len(day_orders),
                "filledCount": sum(1 for order in day_orders if order["status"] == "Filled"),
                "rejectedCount": sum(1 for order in day_orders if order["status"] == "Rejected"),
            },
            "referenceDigests": digests,
            "consumedReferences": consumed,
        }
        entries.append(
            {
                "bindingId": config.binding_id,
                "revision": revision,
                "market": config.market,
                "sessionDate": session_day,
                "channel": Channel.SIMULATION,
                "mode": Mode.REPLAY,
                "requestKey": key,
                "payload": payload,
                "manifest": manifest,
                "runId": run_id,
            }
        )
    try:
        published = store.publish_history_batch(
            workspace_id, entries, actor=CATALOG_ACTOR, explicit_validation=True
        )
    except DomainError as error:
        audit_batch_failure(store, workspace_id, config, error, actor=CATALOG_ACTOR)
        raise
    return len(published)


# ── Public API ───────────────────────────────────────────────────────────────────────────────────────────────────


async def list_completed_runs(ctx, workspace_id: str) -> list[dict]:
    """List completed strategy runs in ``workspace_id`` sorted newest-first (limit 50), classified by capability."""
    workspace = _validate_id(workspace_id, "workspaceId")
    client = QuantClient(ctx)
    objects = await _list_strategy_objects(client, workspace)

    candidates: list[tuple[int, str, str, str, dict]] = []
    for obj in objects:
        object_id = obj["objectId"]
        name = obj.get("name") if isinstance(obj.get("name"), str) else ""
        runs = await _list_object_completed_runs(client, workspace, object_id)
        for run in runs:
            run_id = run["runId"]
            sort_key = _created_at_sort_key(run.get("createdAt"))
            candidates.append((sort_key, run_id, object_id, name, run))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    candidates = candidates[:MAX_COMPLETED_RUNS]

    rows: list[dict] = []
    for _, run_id, object_id, name, run in candidates:
        binding_id = history_binding_id(workspace, object_id, run_id)
        run_kind = run.get("runKind")
        if isinstance(run_kind, str) and run_kind in _UNSUPPORTED_RUN_KINDS:
            rows.append(
                {
                    "objectId": object_id,
                    "runId": run_id,
                    "name": name,
                    "profile": detect_profile(name, run_id=run_id),
                    "bindingId": binding_id,
                    "capability": "unsupported",
                    "channels": [],
                    "reason": f"unsupported_run_kind:{run_kind}",
                }
            )
            continue
        try:
            materials = await read_run_materials(client, run_id, workspace=workspace)
        except Exception as error:  # noqa: BLE001 - never leak raw transport/OS errors in catalog listing
            rows.append(
                {
                    "objectId": object_id,
                    "runId": run_id,
                    "name": name,
                    "profile": detect_profile(name, run_id=run_id),
                    "bindingId": binding_id,
                    "capability": "unsupported",
                    "channels": [],
                    "reason": f"materials_unavailable:{_safe_code(error)}",
                }
            )
            continue
        if "workspaceId" in materials and materials.get("workspaceId") != workspace:
            rows.append(
                {
                    "objectId": object_id,
                    "runId": run_id,
                    "name": name,
                    "profile": detect_profile(name, run_id=run_id),
                    "bindingId": binding_id,
                    "capability": "unsupported",
                    "channels": [],
                    "reason": "source_workspace_mismatch",
                }
            )
            continue
        structure = await asyncio.to_thread(_inspect_structure, materials, run_id)
        resolved_name = name or (
            structure.get("invocation", {}).get("title")
            if isinstance(structure.get("invocation"), dict)
            else ""
        ) or ""
        rows.append(
            {
                "objectId": object_id,
                "runId": run_id,
                "name": resolved_name,
                "profile": detect_profile(resolved_name, run_id=run_id),
                "bindingId": binding_id,
                "capability": structure["capability"],
                "channels": list(structure["channels"]),
                "reason": structure["reason"],
            }
        )
    return rows


async def preflight_history(ctx, workspace_id: str, object_id: str, run_id: str) -> dict:
    """Read-only capability & evidence preflight for one completed run. Never starts a backtest or writes to store."""
    workspace = _validate_id(workspace_id, "workspaceId")
    obj_id = _validate_id(object_id, "objectId")
    rid = _validate_id(run_id, "runId")
    binding_id = history_binding_id(workspace, obj_id, rid)

    source = QuantEvidenceSource(ctx, workspace=workspace)
    try:
        collected = await source.collect(obj_id, rid)
    except Exception as error:  # noqa: BLE001 - safe error code only, no paths
        return {
            "objectId": obj_id,
            "runId": rid,
            "name": "",
            "profile": None,
            "bindingId": binding_id,
            "capability": "unsupported",
            "channels": [],
            "reason": f"materials_unavailable:{_safe_code(error)}",
            "verified": False,
            "totals": {},
        }

    ownership = collected.get("ownership") if isinstance(collected, dict) else None
    if not isinstance(ownership, dict) or ownership.get("verified") is not True:
        reason = ownership.get("code") if isinstance(ownership, dict) and ownership.get("code") else "run_not_in_workspace"
        return {
            "objectId": obj_id,
            "runId": rid,
            "name": "",
            "profile": None,
            "bindingId": binding_id,
            "capability": "unsupported",
            "channels": [],
            "reason": str(reason),
            "verified": False,
            "totals": {},
        }

    materials = collected.get("materials")
    verified = await asyncio.to_thread(_verify_materials, materials, ownership=ownership, run_id=rid)

    client = QuantClient(ctx)
    name = await _lookup_object_name(client, workspace, obj_id)
    if not name and isinstance(verified.get("invocation"), dict):
        title = verified["invocation"].get("title")
        if isinstance(title, str):
            name = title
    if not name and isinstance(materials, dict) and isinstance(materials.get("object"), str):
        name = materials["object"]

    return {
        "objectId": obj_id,
        "runId": rid,
        "name": name,
        "profile": detect_profile(name, run_id=rid),
        "bindingId": binding_id,
        "capability": verified["capability"],
        "channels": list(verified["channels"]),
        "reason": verified["reason"],
        "verified": bool(verified["verified"]),
        "totals": dict(verified["totals"]),
    }


async def import_history(ctx, store: Store, workspace_id: str, object_id: str, run_id: str) -> dict:
    """Verify and idempotently import one completed Quant backtest into ``store`` as replay history."""
    workspace = _validate_id(workspace_id, "workspaceId")
    obj_id = _validate_id(object_id, "objectId")
    rid = _validate_id(run_id, "runId")
    if store is None:
        raise DomainError(code="invalid_input", message="store is required")

    source = QuantEvidenceSource(ctx, workspace=workspace)
    try:
        collected = await source.collect(obj_id, rid)
    except ContractError as error:
        raise DomainError(
            code="unsupported_run",
            message="run materials could not be read",
            details={"reason": _safe_code(error)},
        ) from None
    except DomainError:
        raise
    except Exception as error:  # noqa: BLE001 - never leak raw exception text or machine paths
        raise DomainError(
            code="unsupported_run",
            message="run materials could not be collected",
            details={"reason": _safe_code(error)},
        ) from None

    ownership = collected.get("ownership") if isinstance(collected, dict) else None
    if not isinstance(ownership, dict) or ownership.get("verified") is not True:
        code = ownership.get("code") if isinstance(ownership, dict) and ownership.get("code") else "run_not_in_workspace"
        raise DomainError(
            code="unsupported_run",
            message="run is not a verified completed run in this workspace",
            details={"stage": "ownership", "reason": str(code)},
        )

    materials = collected.get("materials")
    verified = await asyncio.to_thread(_verify_materials, materials, ownership=ownership, run_id=rid)
    if not verified["verified"]:
        raise DomainError(
            code="unsupported_run",
            message="this run does not carry verifiable history for import",
            details={"reason": verified["reason"], "capability": verified["capability"]},
        )

    capability = verified["capability"]
    client = QuantClient(ctx)
    source_digest = await _compute_source_digest(
        client,
        workspace,
        rid,
        invocation=verified["invocation"],
        digests=verified["digests"],
    )
    config = _build_binding_config(
        workspace_id=workspace,
        object_id=obj_id,
        run_id=rid,
        capability=capability,
        materials=materials,
        invocation=verified["invocation"],
        info=verified["info"],
        source_digest=source_digest,
        budget=verified.get("budget"),
    )
    name = await _lookup_object_name(QuantClient(ctx), workspace, obj_id)
    revision = await asyncio.to_thread(
        _ensure_history_binding,
        store,
        workspace_id=workspace,
        config=config,
        capability=capability,
        totals=verified["totals"],
        name=name,
    )

    if capability == "ranked_history":
        decision_count, simulation_count = await asyncio.to_thread(
            _record_ranked_from_report,
            store,
            workspace_id=workspace,
            binding_id=config.binding_id,
            revision=revision,
            run_id=rid,
            ownership=ownership,
            materials=materials,
            verified=verified,
        )
        return {
            "bindingId": config.binding_id,
            "revision": revision,
            "decisionCount": decision_count,
            "simulationCount": simulation_count,
            "totals": dict(verified["totals"]),
        }

    simulation_count = await asyncio.to_thread(
        _record_execution_only,
        store,
        workspace_id=workspace,
        binding_id=config.binding_id,
        revision=revision,
        run_id=rid,
        verified=verified,
    )
    return {
        "bindingId": config.binding_id,
        "revision": revision,
        "decisionCount": 0,
        "simulationCount": simulation_count,
        "totals": dict(verified["totals"]),
    }
