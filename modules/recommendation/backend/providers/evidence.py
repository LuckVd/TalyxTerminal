"""Reference-driven evidence consumption: the read-only verification this module performs over the material
references the Quant public contract returned (M2-A.2 rework of the M2-A.1 consumer).

The rule this whole file enforces: **the only files that exist are the ones the contract returned.** Every read
below resolves its path through the normalized ``paths`` mapping of a ``quant.read_run(part="materials")``
response — never by joining
a module-private directory, never by enumerating neighbours of a returned reference, never by trusting a relative
path found inside a document for a file the contract did not hand over.

M2-A.2 hardening, on top of the M2-A.1 consumer:

* **real reference keys** (problem A): the result index declares artifact names relative to *its own logical
  directory* (``output/result-index.json`` names ``python/<unit>/report-17.parquet``), while the contract returns
  run-root keys (``output/python/<unit>/report-17.parquet``). Resolution normalizes the index name against the
  index's logical directory and matches only keys the contract actually returned; if the direct name and the
  index-relative name both hit *different* files the reference is refused as ambiguous. Absolute names, ``..``
  escapes, backslashes, drive letters and non-conforming values are refused; a missing reference is refused even
  when the neighbouring file sits on disk.
* **report identity by semantics** (problem B): an ``Account``-titled report is resolved by exact title or by the
  explicit ``Title · qualifier`` form, ``kind == "table"``, and the declared/actual column signature — never by a
  bare title prefix, which in the real index also matches ``Account equity``, ``Account performance`` and
  ``Account daily returns · …``. Several qualified candidates (multi-account) are refused, never defaulted.
* **identity and completion state** (problem C): request / materials / result-index / invocation run ids must
  agree; ``state`` must be ``completed``; index ``status``/``operation`` and the run kind must match the frozen
  strategy contract; accepted and skipped decision events are counted separately (a flipped ``skipped`` event can
  never masquerade as accepted); the frozen signal pin (integer ``version`` + ``versionId`` string, two different
  fields) and the frozen parameter digest are checked, not just declared; per ranking row the frozen signal is
  joined by section × native identity and its score, version and clocks are verified; files lost or corrupted
  after being returned answer as structured ``rejected`` checks — no unhandled exception, no machine path.
* **per-section constituents** (problem E): every accepted decision section is checked against the frozen
  invocation membership (``knownAt <= decisionAt``, ``effectiveTime <= decisionAt <= effectiveUntil``) through the
  real identity chain ``info.sources[].nativeInstrument → instrument.instrumentId → members[].instrumentId`` —
  not just the example period, and never derived from the ranking.

M2-A.3 hardening, on top of the M2-A.2 consumer (the ten independently-constructed reviewer counter-examples):

* **per-section target semantics** (problems 1–4): one section may not rank one instrument twice; the positive
  weights must be exactly the top-N ranks of their section (a positive/zero swap that preserves counts and the
  invested total is refused); weights are finite *and non-negative*; and every accepted section's ledger targets
  must carry exactly the ranking's positive targets — cash and explicit zero entries verified as the separate
  facts the original semantics keep them, never derived from orders, fills or positions.
* **baseline authenticity** (problem 5): a registered baseline name binds uniquely to its full registered set;
  an inline dict carrying a registered name plus its own keys is refused (``expectations_refused``); an
  incomplete expectation set verifies at most ``degraded``; the report states the effective set (source,
  pinned fields, completeness).
* **required evidence cannot vanish** (problems 6–8): the identity mapping is one-to-one in *both* directions
  (two natives on one stable id is a conflict, not a duplicate target); a required exclusions or instruments
  check is answered ``passed``/``failed``/``not_run`` — never silently dropped from the report.
* **strict identity of reports and integers** (problems 9–10): only exact titles and the explicit
  ``Title · qualifier`` forms match — a unique bare prefix is not a match; boolean ``True`` never passes for an
  integer signal version, decision version or rank.

Material references are not platform ``FileRef`` s, and the difference matters (M2-A.1 E-10):

* a material reference is the run's own frozen artifact, handed over as an absolute path for this one purpose:
  reading that file's content to consume the run's evidence. It carries no sha256 pin, no ``keep()`` lifetime, no
  independent existence: it lives and dies with the run record it belongs to;
* a platform FileRef (``hand_over``) is a written-once, sha256-pinned, 24-hour-kept copy in the provider's own
  directory — a different channel (the whole-table file export) with different semantics;
* the fact that a material reference is technically an openable absolute path is **not** a general file permission:
  this module opens only returned references, does not store their absolute paths (they die with the run; a later
  stage re-resolves references per run), and treats "the file also exists somewhere else on disk" as irrelevant —
  if the contract did not return it, it is not evidence.

Checks are separated into a ``structure`` phase (references, index, identity, report resolution) and a ``content``
phase (counts, scores, signals, constituents, execution semantics); checks that could not run are recorded as
``not_run`` — never as ``passed``. The verdict is ``rejected`` when any check failed, and otherwise capped at
``degraded`` while workspace ownership of the run is unproven (the caller's ``list_runs`` proof, see
``quant_probe.py``). Reading happens off the event loop (the probe wraps ``consume_materials`` in
``asyncio.to_thread``); content is never shipped wholesale — the consumer reads column projections and parquet
metadata, aggregates vectorised, and returns counts, small samples and digests only.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from math import fsum, isfinite, isnan
from typing import Any

# The one canonical document that describes a run's own artifacts. It is a frozen product of the run itself, not a
# directory-layout guess; if the contract did not return it, verification is refused.
RESULT_INDEX_REFERENCE = "output/result-index.json"

# Canonical frozen artifacts of a completed strategy run, resolved by exact run-root key among the *returned
# references* (never searched on disk). Index-declared artifacts (reports, exclusion tables) go through
# ``resolve_index_reference`` instead — the index names them relative to its own logical directory.
CANONICAL_ARTIFACTS: dict[str, str] = {
    "invocation": "invocation.json",
    "info": "info.json",
    "signals": "library-values.parquet",
    "ledger": "output/strategy/rebalances.parquet",
}

SIGNATURES: dict[str, tuple[str, ...]] = {
    "info": ("instruments",),
    "signals": ("name", "instrument", "field", "value", "version", "ts_event", "ts_init"),
    "ledger": ("at", "targets", "ranks", "values", "actual", "orders", "count", "unfilled", "skipped"),
}

# The reports this stage consumes, matched in the result index by *semantics* — exact title, or the explicit
# ``Title · qualifier`` form, with ``kind == "table"``, the declared columns and the declared row count. ``Order
# fills`` and ``Fills`` are *different reports* with different business meanings (M2-A.1 problem I); equal row
# counts prove nothing and are never used as identity. The account *state* table is ``Account · <account>`` — the
# bare ``Account`` prefix would also match equity/performance/daily-returns, so prefix matching alone is refused.
REQUIRED_REPORTS: tuple[dict[str, Any], ...] = (
    {"title": "Signal rebalances", "role": "decisions", "columns": ("ts_available", "state", "version")},  # i18n: ignore
    {"title": "Signal ranking", "role": "ranking", "columns": ("ts_available", "instrument", "rank", "value",  # i18n: ignore
                                                               "weight")},
    {"title": "Orders", "role": "orders", "columns": ("instrument_id", "side", "quantity", "status", "ts_init")},  # i18n: ignore
    {"title": "Order fills", "role": "order_fills", "columns": ("instrument_id", "status", "filled_qty", "ts_init")},  # i18n: ignore
    {"title": "Fills", "role": "fills", "columns": ("trade_id", "last_qty", "last_px", "ts_event")},  # i18n: ignore
    {"title": "Positions", "role": "positions", "columns": ("position_id", "quantity", "ts_opened")},  # i18n: ignore
    {"title": "Account", "role": "account", "columns": ("account_id", "currency", "total", "free", "locked")},  # i18n: ignore
    {"title": "Order events", "role": "order_events", "columns": ("event_id", "ts_event")},  # i18n: ignore
)

EXCLUSIONS_TITLE = "Excluded historical index members and periods"  # i18n: ignore (a data key into the run's own index)
TITLE_QUALIFIER = " · "        # the explicit separator form: ``Account · SIM_CNY``, never ``Account equity``
SUPPORTED_SUFFIXES = (".parquet", ".json")
_UNSAFE_NAME = re.compile(r"(^|/)\.\.(/|$)|^/|^\\\\|^[A-Za-z]:|\\")
_UNSAFE_INDEX_NAME = re.compile(r"(^|/)\.\.(/|$)|^/|^[A-Za-z]:|\\|(^|/)\.(/|$)|/$")
_WEIGHT_TOLERANCE = 1e-9
_FRACTION_TOLERANCE = 1e-6


# ── expectations: what "the same numbers as the accepted baseline" means ────────────────────────────────────────────


@dataclass(frozen=True)
class GoldenExpectations:
    """The golden facts a verification run checks the returned references against. ``None`` fields are skipped, so
    the same consumer verifies a real accepted baseline and a synthetic smoke seed. Expectations come from this
    module (the registered acceptance baseline) or from an explicitly gated diagnostic caller — never from run
    content itself, which would make the check self-fulfilling. ``signal_version`` is the frozen *integer* version
    the signal and decision rows carry; ``signal_version_id`` is the ``ver-…`` string — two different fields that
    must never be conflated (M2-A.2 problem C). ``source`` records where the set came from: the registered
    acceptance baseline (``registered``) or a caller-provided dict (``inline``) — reported verbatim, so an inline
    set can never pass itself off as the registered one (M2-A.3 problem 5)."""

    name: str = "inline"
    run_id: str | None = None
    state: str = "completed"
    operation: str = "strategy.backtest"
    object_kind: str = "strategy"
    decisions: int | None = None
    decision_state: str = "rebalanced"
    decision_version: int | None = None
    signal_name: str | None = None
    signal_field: str | None = None
    signal_version: int | None = None
    signal_version_id: str | None = None
    params_digest: str | None = None
    ranking_rows: int | None = None
    ranking_sections: int | None = None
    ranking_direction: str | None = None  # the pinned contract's ordering direction: "ascending" or "descending"
    per_section_targets: int | None = None
    weight_each: float | None = None
    invest_fraction: float | None = None
    first_decision: str | None = None   # ISO instant prefix, e.g. "2019-01-11T07:00"
    last_decision: str | None = None
    signals_rows: int | None = None
    instruments: int | None = None
    member_intervals: int | None = None
    members_at_example: int | None = None
    ranked_at_example: int | None = None
    exclusions_rows: int | None = None
    example_decision: str | None = None  # ISO instant prefix of the section the example lives in
    example_symbol: str | None = None
    example_rank: int | None = None
    example_weight: float | None = None
    example_orders: int | None = None
    example_filled: int | None = None
    example_rejected: int | None = None
    source: str = "inline"

    @classmethod
    def from_dict(cls, value: dict) -> GoldenExpectations:
        fields = {name for name in cls.__dataclass_fields__ if name not in ("name", "source")}
        normalized = {re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).lower(): item for key, item in value.items()}
        unknown = sorted(set(normalized) - fields - {"name"})
        if unknown:
            raise ExpectationsRefused(f"unknown expectation keys: {', '.join(unknown)}")
        name = str(value.get("name") or "inline")
        if name in REGISTERED and set(normalized) - {"name"}:
            # M2-A.3 problem 5: a registered name binds uniquely to its full registered set. An inline dict that
            # carries the name plus its own keys is an impersonation attempt — refused, never merged.
            raise ExpectationsRefused(
                f"inline expectations may not carry the registered name {name}; resolve it by name alone")
        if name in REGISTERED:
            return REGISTERED[name]
        return cls(name=name, **{key: normalized[key] for key in normalized if key in fields})


class ExpectationsRefused(ValueError):
    """An expectation selection this consumer refuses: unknown names or keys, or an inline set carrying a
    registered baseline name. A structured refusal — the diagnostic answers it as a stable error code."""

    code = "expectations_refused"


# The fields whose presence makes an expectation set *complete* — i.e. strong enough that a full pass means
# "the accepted baseline's identity, shape and signal pin were all pinned by the caller", not merely "the run is
# self-consistent". Registered sets are complete; a partial inline set verifies at most ``degraded``.
COMPLETE_FIELDS: tuple[str, ...] = (
    "run_id", "decisions", "ranking_rows", "per_section_targets", "weight_each",
    "signal_name", "signal_field", "signal_version", "signal_version_id", "params_digest",
)


def expectation_set_summary(expectations: GoldenExpectations | None) -> dict:
    """The effective expectation set, stated in the report: where it came from, which fields it pins, whether it
    is complete. ``None`` expectations (the untargeted diagnostic) are explicitly recorded as such."""
    if expectations is None:
        return {"name": None, "source": None, "complete": False, "pinned": [], "missing": list(COMPLETE_FIELDS)}
    pinned = sorted(field for field in expectations.__dataclass_fields__
                    if field not in ("name", "source") and getattr(expectations, field) is not None)
    missing = sorted(field for field in COMPLETE_FIELDS if getattr(expectations, field) is None)
    return {"name": expectations.name, "source": expectations.source, "complete": not missing,
            "pinned": pinned, "missing": missing}


# The documented #8 acceptance baseline (docs/handover-strategy-recommendation.md, reviewer cross-checks, and the
# pilot's read-only facts: frozen signal name/field/version/versionId and the canonical parameter digest). Used
# only where an authorized real evidence channel exists; these identifiers are acceptance facts of this machine's
# pilot, not production defaults — the real golden chain stays skipped until such a channel is approved.
PILOT8 = GoldenExpectations(
    name="pilot8-csi500-lowvol-monthly",
    run_id="run-33d4c144c9af46a9b674ed26229548e5",
    state="completed",
    operation="strategy.backtest",
    decisions=96,
    decision_version=1,
    signal_name="中证500低波动(月)",
    signal_field="value",
    signal_version=1,
    signal_version_id="ver-5165bcf4042e",
    params_digest="e2e8cae2b4903db787033f13d8b2cc6a1405bc19be36559218d85dd7ffc096d7",
    ranking_rows=47_319,
    ranking_sections=96,
    ranking_direction="ascending",
    per_section_targets=20,
    weight_each=0.0475,
    invest_fraction=0.95,
    first_decision="2019-01-11T07:00",
    last_decision="2026-12-01T07:00",
    signals_rows=948_056,
    instruments=1_180,
    member_intervals=1_360,
    members_at_example=500,
    ranked_at_example=488,
    exclusions_rows=460,
    example_decision="2019-05-06T07:00",
    example_symbol="600277.SH",
    example_rank=17,
    example_weight=0.0475,
    example_orders=22,
    example_filled=21,
    example_rejected=1,
    source="registered",
)

REGISTERED: dict[str, GoldenExpectations] = {PILOT8.name: PILOT8}


def expectations_of(value: dict | str | None) -> GoldenExpectations | None:
    """Resolve the caller's expectation selection: a registered acceptance baseline by name, or an explicitly given
    set (the gated diagnostic path). Anything else is refused — no silent default that could pass on nothing."""
    if value is None:
        return None
    if isinstance(value, str):
        found = REGISTERED.get(value)
        if found is None:
            raise ValueError(f"no registered expectation set named {value}")
        return found
    if isinstance(value, dict):
        return GoldenExpectations.from_dict(value)
    raise ValueError("expectations must be a registered name or an object")


# ── reference access: the only way this module touches a file ───────────────────────────────────────────────────────


class DuplicateJsonKeyError(ValueError):
    """Raised when a JSON object repeats a key, regardless of whether repeated values agree or conflict."""

    def __init__(self, key: str) -> None:
        super().__init__(f"duplicate JSON key: {key!r}")
        self.key = key


def _strict_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateJsonKeyError(key)
        out[key] = value
    return out


def _strict_json_loads(raw: str) -> Any:
    """Strictly parse JSON text, rejecting any duplicate object key at every nesting level."""
    return json.loads(raw, object_pairs_hook=_strict_object_pairs)


class ReferenceSet:
    """The authorized references of one ``read_run_materials`` response. Resolution is by exact relative name among
    the returned keys; there is no other way to obtain a path, so a file the contract did not return cannot be read,
    no matter that it exists on disk."""

    def __init__(self, paths: dict):
        if not isinstance(paths, dict):
            raise ValueError("materials paths must be an object of name -> absolute path")
        self._paths: dict[str, str] = {}
        self.unsafe: list[str] = []
        for name, path in paths.items():
            name = str(name)
            if _UNSAFE_NAME.search(name) or not str(path):
                self.unsafe.append(name)
                continue
            self._paths[name] = str(path)

    def names(self) -> set[str]:
        return set(self._paths)

    def has(self, name: str) -> bool:
        return name in self._paths

    def file_of(self, name: str) -> str | None:
        """The authorized absolute path for a returned reference name, or ``None`` — never a guess."""
        return self._paths.get(name)

    def read_json(self, name: str):
        path = self._paths.get(name)
        if path is None or not name.endswith(".json"):
            raise LookupError(name)
        with open(path, "rb") as handle:
            return _strict_json_loads(handle.read().decode("utf-8"))

    def sha256(self, name: str) -> str | None:
        path = self._paths.get(name)
        if path is None:
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()


def resolve_index_reference(references: ReferenceSet, index_dir: str, name: Any) -> tuple[str | None, str | None, str | None]:
    """Resolve one result-index artifact name against the *returned* references (M2-A.2 problem A).

    The index names its artifacts relative to its own logical directory, the contract returns run-root keys, so
    both forms are candidates: the name as given, and ``<index-dir>/<name>``. Both candidates may not hit different
    files — that is an ambiguity, refused. Absolute names, ``..`` escapes, backslashes, drive letters, ``.``
    segments and trailing slashes are non-conforming and refused without any lookup. The result is either a key
    that is literally present in the returned references (the only thing this module may open), or a stable refusal
    code."""
    if not isinstance(name, str) or not name or _UNSAFE_INDEX_NAME.search(name):
        return None, None, "reference_unsafe"
    candidates = [name]
    joined = posixpath.normpath(posixpath.join(index_dir, name) if index_dir else name)
    if joined != name and not _UNSAFE_INDEX_NAME.search(joined):
        candidates.append(joined)
    hits: dict[str, str] = {}
    for candidate in candidates:
        path = references.file_of(candidate)
        if path is not None:
            hits[candidate] = path
    if len(set(hits.values())) > 1:
        return None, None, "reference_ambiguous"
    if hits:
        key = candidates[0] if candidates[0] in hits else candidates[1]
        return key, hits[key], None
    return None, None, "reference_missing"


def _reader(path: str):
    import pyarrow.parquet as parquet

    return parquet.ParquetFile(path)


def _columns_of(path: str) -> list[str]:
    return [column.name for column in _reader(path).schema_arrow]


def _rows_of(path: str) -> int:
    return int(_reader(path).metadata.num_rows)


def _table(path: str, columns: list[str]):
    """A column projection of one returned reference — never the whole file into the answer."""
    reader = _reader(path)
    available = set(_columns_of(path))
    return reader.read(columns=[column for column in columns if column in available] or None)


def _rows(path: str, columns: list[str]) -> list[dict] | None:
    """Projected rows of a returned reference, or ``None`` when the file cannot be read (a failed check, never a
    crash and never an exception carrying a machine path)."""
    try:
        return _table(path, columns).to_pylist()
    except Exception:  # noqa: BLE001 - unreadable declared content is a failed check, not a crash
        return None


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(float(value))


def _strict_int(value) -> bool:
    """A strict integer: ``True`` is ``1`` to Python's ``==``, but a boolean is never an integer version or rank
    (M2-A.3 problem 10)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _iso_of_ns(ts) -> str:
    return datetime.fromtimestamp(int(ts) / 1_000_000_000, tz=UTC).isoformat()


def _section_of_prefix(prefix: str, sections: list) -> str | None:
    for section in sorted(sections, key=int):
        if _iso_of_ns(section).startswith(prefix):
            return str(section)
    return None


def _canonical_digest(value) -> str | None:
    try:
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError):
        return None


def normalize_run_materials(raw: Any) -> dict[str, Any]:
    """Normalize a Quant v0.3.5 ``read_run(part="materials")`` envelope/manifest or legacy materials dict into the
    canonical consumer shape (``runId``, ``kind``, ``object``, ``state``, ``paths``, ``settings``, ``data``, ...).

    Never trusts duplicate or malformed ``files`` entries: if ``files`` contains a non-dict item, non-string
    ``name``/``path``, or a duplicate ``name``, ``paths`` is omitted so downstream checks refuse cleanly."""
    if not isinstance(raw, dict):
        return {}
    source = raw["data"] if raw.get("part") == "materials" and isinstance(raw.get("data"), dict) else raw
    if not isinstance(source, dict):
        return {}

    out: dict[str, Any] = {}
    for key in ("runId", "state", "number", "objectId", "workspaceId", "runKind", "bindings"):
        if key in source:
            out[key] = source[key]
    out["kind"] = source["kind"] if source.get("kind") is not None else source.get("objectKind")

    if source.get("object") is not None:
        out["object"] = source["object"]
    elif isinstance(source.get("invocation"), dict) and isinstance(source["invocation"].get("title"), str):
        out["object"] = source["invocation"]["title"]
    elif "objectId" in source:
        out["object"] = source["objectId"]

    if isinstance(source.get("settings"), dict):
        out["settings"] = source["settings"]
    elif isinstance(source.get("effectiveSettings"), dict):
        out["settings"] = source["effectiveSettings"]
    else:
        out["settings"] = {}

    if source.get("dataTo") is not None:
        out["dataTo"] = source["dataTo"]
    elif isinstance(source.get("freezeMeta"), dict) and source["freezeMeta"].get("end") is not None:
        out["dataTo"] = source["freezeMeta"]["end"]

    if source.get("data") is not None:
        out["data"] = source["data"]
    else:
        pointers = {k: source[k] for k in ("barsPath", "infoPath") if source.get(k) is not None}
        out["data"] = pointers or None

    if "paths" in source:
        out["paths"] = source["paths"]
    elif "files" in source and isinstance(source["files"], list):
        paths: dict[str, str] = {}
        valid = True
        for item in source["files"]:
            if not isinstance(item, dict):
                valid = False
                break
            name, path = item.get("name"), item.get("path")
            if not isinstance(name, str) or not isinstance(path, str) or name in paths:
                valid = False
                break
            paths[name] = path
        if valid:
            out["paths"] = paths
    return out


# ── the consumer ────────────────────────────────────────────────────────────────────────────────────────────────────


def consume_materials(materials: dict, expectations: GoldenExpectations | None = None, *,
                      request_run_id: str | None = None, ownership: dict | None = None,
                      extract: bool = False, cash_contract: dict | None = None) -> dict:
    """Verify one run's evidence by consuming only what the public contract returned. Returns a verification
    report: per-check results with stable codes and phases, observed golden numbers, consumed reference digests,
    and the authorization facts — workspace ownership proven by the caller (``list_runs``) plus the separate,
    still-unclaimed use authorization. Nothing here raises for an unmet expectation: a failed expectation is a
    failed check, i.e. a rejected verification; unreadable or vanished files answer as structured failed checks.

    With ``extract=True`` the same single pass also captures the full per-section material the ranked history
    adapter consumes (M2-B): every accepted section's complete ranking rows, complete positive targets, explicit
    zeros, cash and the separately-kept simulation facts. The extraction is *part of the verified read* — the
    rows are captured under the same digest-stability window as the verification — and the finished report
    carries it only when the verdict is a full ``passed``; a rejected or degraded verification never ships rows.

    ``cash_contract`` is the caller's confirmed weight-budget contract (M2-B.1): for a ``long_only_equal``
    contract the remaining cash is *derived* with high-precision summation once the positive targets verified —
    a native ledger without a CASH line still resolves its cash — and an explicitly present CASH line is
    independently cross-checked against that derivation. The contract comes from the binding revision's own
    budget configuration; without one the cash stays the explicit ledger fact it was, and no derivation is
    applied to strategies outside the contract class."""
    checks: list[dict] = []

    def record(check: str, passed: bool, *, phase: str = "structure", code: str | None = None, **detail) -> dict:
        entry: dict[str, Any] = {"check": check, "status": "passed" if passed else "failed", "phase": phase}
        if not passed:
            entry["code"] = code or f"{check}_failed"
            entry.update({key: value for key, value in detail.items() if value is not None})
        checks.append(entry)
        return entry

    def not_run(check: str, reason: str, *, phase: str = "content") -> dict:
        entry: dict[str, Any] = {"check": check, "status": "not_run", "phase": phase, "reason": reason}
        checks.append(entry)
        return entry

    try:
        normalized = (
            normalize_run_materials(materials)
            if isinstance(materials, dict)
            and "paths" not in materials
            and ("files" in materials or materials.get("part") == "materials")
            else (materials if isinstance(materials, dict) else {})
        )
        report = _consume(normalized, expectations, request_run_id,
                          ownership, record, not_run, extract, cash_contract)
    except Exception:  # noqa: BLE001 - the consumer never escapes with an exception (paths stay unspoken)
        record("evidence_consumed", False, phase="structure", code="evidence_consumer_error")
        report = {"verdict": "rejected", "checks": checks, "gold": {}, "consumedReferences": [], "digests": {}}
    return _finish(report, checks, expectations, ownership)


def _consume(materials: dict, expectations: GoldenExpectations | None, request_run_id: str | None,
             ownership: dict | None, record, not_run, extract: bool = False,
             cash_contract: dict | None = None) -> dict:
    references = ReferenceSet(materials.get("paths") or {})
    consumed: list[str] = []
    digests: dict[str, str] = {}
    gold: dict[str, Any] = {}
    extraction: dict | None = {"sections": {}, "identity": {}, "rankingRows": [], "ledgerRows": []} \
        if extract else None

    def use(name: str) -> str | None:
        consumed.append(name)
        path = references.file_of(name)
        if path is not None and name not in digests:
            try:
                digests[name] = references.sha256(name) or ""
            except OSError:
                digests.pop(name, None)
                return None
        return path

    record("references_shape", not references.unsafe and bool(references.names()),
           code="reference_unsafe" if references.unsafe else "no_references",
           names=references.unsafe[:5])
    missing_files = sorted(name for name in references.names()
                           if not os.path.isfile(references.file_of(name) or ""))
    record("references_exist", not missing_files, code="reference_file_missing", names=missing_files[:5])

    # ── the result index: the run's own artifact registry, named relative to its own logical directory ───────────
    index: dict = {}
    if references.has(RESULT_INDEX_REFERENCE):
        try:
            candidate = references.read_json(RESULT_INDEX_REFERENCE)
            if isinstance(candidate, dict):
                index = candidate
                use(RESULT_INDEX_REFERENCE)
                record("result_index_readable", bool(index.get("runId")), code="index_unreadable")
            else:
                record("result_index_readable", False, code="index_not_object")
        except (OSError, ValueError):
            record("result_index_readable", False, code="index_unreadable")
    else:
        record("result_index_readable", False, code="reference_missing", reference=RESULT_INDEX_REFERENCE)
    index_dir = posixpath.dirname(RESULT_INDEX_REFERENCE)

    baseline = expectations if expectations is not None else GoldenExpectations()
    artifacts = [entry for entry in (index.get("artifacts") or []) if isinstance(entry, dict)]

    # ── identity and completion state (M2-A.2 problem C) ─────────────────────────────────────────────────────────
    identity_ok = materials.get("runId") is not None and index.get("runId") == materials.get("runId") \
        and (request_run_id is None or request_run_id == materials.get("runId"))
    record("run_identity", identity_ok, code="run_identity_mismatch", returned=materials.get("runId"),
           indexed=index.get("runId"), requested=request_run_id,
           expected=expectations.run_id if expectations else None)
    record("run_state", materials.get("state") == baseline.state, code="run_state_mismatch",
           state=materials.get("state"), expected=baseline.state)
    if index:
        record("index_status", index.get("status") == baseline.state, code="index_status_mismatch",
               status=index.get("status"), expected=baseline.state)
    else:
        not_run("index_status", "index_unresolved", phase="structure")
    record("run_kind", materials.get("kind") == baseline.object_kind, code="run_kind_mismatch",
           kind=materials.get("kind"), expected=baseline.object_kind)
    if expectations is not None and expectations.run_id:
        record("run_expectation", materials.get("runId") == expectations.run_id, code="run_identity_mismatch",
               returned=materials.get("runId"), expected=expectations.run_id)

    # ── report identification by semantics, resolution through the returned references ───────────────────────────

    def match_report(title: str) -> tuple[dict | None, str | None]:
        """Find one report in the result index by exact title or by the explicit ``Title · qualifier`` form —
        both restricted to ``kind == "table"`` (M2-A.2 problem B). These are the *only* supported forms: a bare
        prefix never matches, not even uniquely (M2-A.3 problem 9 — ``Signal ranking`` → ``Signal ranking
        obsolete`` is a different report, not a match), and several qualified instances (multi-account) are
        explicitly unsupported rather than defaulted to the first."""
        tables = [entry for entry in artifacts if entry.get("kind") == "table"]
        exact = [entry for entry in tables if entry.get("title") == title]
        if len(exact) > 1:
            return None, "report_title_duplicate"
        if exact:
            return exact[0], None
        qualified = [entry for entry in tables if isinstance(entry.get("title"), str)
                     and entry["title"].startswith(title + TITLE_QUALIFIER)]
        if len(qualified) > 1:
            return None, "report_multi_account_unsupported"
        if qualified:
            return qualified[0], None
        return None, "report_missing"

    def resolve_report(spec: dict) -> dict | None:
        title, role = spec["title"], spec["role"]
        found, problem = match_report(title)
        if found is None:
            record(f"report:{role}", False, code=problem, title=title)
            return None
        key, path, problem = resolve_index_reference(references, index_dir, found.get("name"))
        if problem is not None:
            record(f"report:{role}", False, code=problem, title=title, reference=found.get("name"))
            return None
        if not key.endswith(SUPPORTED_SUFFIXES):
            record(f"report:{role}", False, code="format_unsupported", title=title, reference=key)
            return None
        path = use(key)
        if path is None:
            record(f"report:{role}", False, code="reference_file_missing", title=title, reference=key)
            return None
        try:
            actual_rows, actual_columns = _rows_of(path), _columns_of(path)
        except Exception:  # noqa: BLE001 - unreadable declared content is a failed check, not a crash
            record(f"report:{role}", False, code="reference_unreadable", title=title, reference=key)
            return None
        declared_rows, declared_columns = found.get("rows"), found.get("columns") or []
        ok = True
        if isinstance(declared_rows, int) and declared_rows != actual_rows:
            record(f"report:{role}", False, code="index_row_mismatch", title=title,
                   declared=declared_rows, actual=actual_rows)
            ok = False
        if declared_columns and sorted(actual_columns) != sorted(declared_columns):
            record(f"report:{role}", False, code="index_columns_mismatch", title=title)
            ok = False
        if not set(spec["columns"]) <= set(actual_columns):
            record(f"report:{role}", False, code="report_columns_mismatch", title=title,
                   missing=sorted(set(spec["columns"]) - set(actual_columns)))
            ok = False
        if ok:
            record(f"report:{role}", True)
        gold[f"{role}Rows"] = actual_rows
        return {"name": key, "rows": actual_rows}

    resolved = {spec["role"]: resolve_report(spec) for spec in REQUIRED_REPORTS}

    # ── canonical frozen artifacts: exact run-root keys among the returned references ─────────────────────────────
    canonical: dict[str, str] = {}
    for role, name in CANONICAL_ARTIFACTS.items():
        path = references.file_of(name)
        if path is None:
            record(f"artifact:{role}", False, code="reference_missing", reference=name)
            continue
        path = use(name)
        if path is None:
            record(f"artifact:{role}", False, code="reference_file_missing", reference=name)
            continue
        ok = True
        if name.endswith(".parquet"):
            try:
                missing = sorted(set(SIGNATURES[role]) - set(_columns_of(path)))
            except Exception:  # noqa: BLE001
                record(f"artifact:{role}", False, code="reference_unreadable", reference=name)
                ok = False
            else:
                if missing:
                    record(f"artifact:{role}", False, code="artifact_columns_mismatch", reference=name,
                           missing=missing)
                    ok = False
        if ok:
            record(f"artifact:{role}", True)
            canonical[role] = name

    # the exclusion table is an index artifact like the reports: resolved through the returned keys only
    exclusions_key: str | None = None
    exclusions_declared = any(entry.get("title") == EXCLUSIONS_TITLE for entry in artifacts)
    exclusions_required = expectations is not None and expectations.exclusions_rows is not None
    if exclusions_declared or exclusions_required:
        found, problem = match_report(EXCLUSIONS_TITLE)
        entry = None
        if found is None:
            record("artifact:exclusions", False, code=problem or "report_missing", title=EXCLUSIONS_TITLE)
        else:
            entry, _, problem = resolve_index_reference(references, index_dir, found.get("name"))
            if problem is not None:
                record("artifact:exclusions", False, code=problem, title=EXCLUSIONS_TITLE,
                       reference=found.get("name"))
            elif not entry.endswith(SUPPORTED_SUFFIXES):
                record("artifact:exclusions", False, code="format_unsupported", title=EXCLUSIONS_TITLE)
                entry = None
            else:
                path = use(entry)
                if path is None:
                    record("artifact:exclusions", False, code="reference_file_missing", reference=entry)
                    entry = None
        exclusions_key = entry

    # ── the frozen invocation and identity documents ─────────────────────────────────────────────────────────────
    invocation: dict = {}
    if canonical.get("invocation"):
        try:
            candidate = references.read_json(canonical["invocation"])
            if isinstance(candidate, dict):
                invocation = candidate
        except (OSError, ValueError):
            record("invocation_readable", False, code="reference_unreadable")
        if invocation:
            record("invocation_identity",
                   invocation.get("runId") == materials.get("runId")
                   and invocation.get("operation") == baseline.operation,
                   code="run_identity_mismatch" if invocation.get("runId") != materials.get("runId")
                   else "run_operation_mismatch",
                   invocationRunId=invocation.get("runId"), returned=materials.get("runId"))
            record("run_operation",
                   index.get("operation") == baseline.operation
                   and invocation.get("operation") == baseline.operation,
                   code="run_operation_mismatch", indexed=index.get("operation"),
                   invocation=invocation.get("operation"), expected=baseline.operation)
        else:
            not_run("invocation_identity", "invocation_unresolved", phase="structure")
            not_run("run_operation", "invocation_unresolved", phase="structure")
    else:
        not_run("invocation_identity", "invocation_reference_missing", phase="structure")
        not_run("run_operation", "invocation_reference_missing", phase="structure")

    info: dict = {}
    instruments: dict[str, str] = {}
    if canonical.get("info"):
        try:
            candidate = references.read_json(canonical["info"])
            if isinstance(candidate, dict):
                info = candidate
        except (OSError, ValueError):
            record("info_readable", False, code="reference_unreadable")
        listed = info.get("instruments") if isinstance(info, dict) else None
        if isinstance(listed, list):
            instruments = {entry.get("id"): entry.get("symbol") for entry in listed if isinstance(entry, dict)}
            gold["instruments"] = len(instruments)
        # M2-A.3 problem 8: an expectation that requires the identity evidence makes the check required — a
        # missing instruments list fails it, it never silently disappears from the report.
        if expectations is not None and expectations.instruments is not None:
            if not isinstance(listed, list):
                record("instruments_shape", False, phase="content", code="instruments_reference_missing")
            else:
                record("instruments_shape", len(instruments) == expectations.instruments, phase="content",
                       code="instruments_count_mismatch", count=len(instruments),
                       expected=expectations.instruments)
    elif expectations is not None and expectations.instruments is not None:
        record("instruments_shape", False, phase="content", code="reference_missing", reference=canonical.get("info"))

    if expectations is not None:
        def content_record(check: str, passed: bool, **detail) -> dict:
            return record(check, passed, phase="content", **detail)

        _content_checks(expectations, references, resolved, canonical, exclusions_key, invocation, info,
                        content_record, not_run, gold, exclusions_declared, exclusions_required, extraction)
    else:
        for name in ("decisions_structure", "decisions_ranking_agree", "targets_structure", "targets_top_n",
                     "decision_span", "ledger_sections", "targets_ledger_agree", "execution_evidence",
                     "signal_pin", "params_digest", "ranking_integrity", "ranking_order", "signal_linkage",
                     "ranked_within_constituents", "exclusions_cross_check", "example_decision"):
            not_run(name, "no_expectations")

    unstable = []
    for name, digest in digests.items():
        try:
            if references.sha256(name) != digest:
                unstable.append(name)
        except OSError:
            unstable.append(name)
    record("digests_stable", not unstable, code="digest_unstable", references=unstable[:5])

    extraction_built = _build_extraction(extraction, gold, materials, cash_contract) if extraction is not None \
        else None
    return {"runId": materials.get("runId"), "object": materials.get("object"),
            "state": materials.get("state"), "kind": materials.get("kind"),
            "expectations": expectations.name if expectations else None,
            "gold": gold,
            "extraction": extraction_built,
            "consumedReferences": sorted(set(consumed)), "digests": digests}


def _finish(report: dict, checks: list[dict], expectations: GoldenExpectations | None, ownership: dict | None) -> dict:
    """Attach the phase summary and the authorization facts: workspace ownership as proven by the caller (or the
    explicit refusal to claim it), and — kept deliberately separate — the use authorization this stage never
    claims (owning a run is not a permission to use it for any purpose). The effective expectation set is stated
    in the report (registered vs inline, pinned fields, completeness); an incomplete set can never back a full
    pass (M2-A.3 problem 5)."""
    phases: dict[str, dict[str, int]] = {}
    for entry in checks:
        summary = phases.setdefault(entry.get("phase", "structure"), {"passed": 0, "failed": 0, "notRun": 0})
        key = "notRun" if entry["status"] == "not_run" else ("passed" if entry["status"] == "passed" else "failed")
        summary[key] += 1
    failed = any(entry["status"] == "failed" for entry in checks)
    unfinished = any(entry["status"] == "not_run" for entry in checks)
    if failed:
        verdict = "rejected"
    elif ownership and ownership.get("verified") and not unfinished:
        verdict = "passed"
    else:
        verdict = "degraded"
    unproven_note = ("按 runId 的公开只读读数不按工作区过滤；仅当前可信工作区自己产生的、明确选中对象下的已完成 "
                     "历史运行才被接受（quant.list_runs scope=workspace 逐页证明）。未执行该证明时读取成功本身"
                     "不构成归属。")  # i18n: ignore
    if ownership is None:
        ownership = {"verified": False, "code": "source_workspace_unproven", "scope": "workspace",
                     "stateFilter": "completed", "note": unproven_note}
    limitations = list(report.get("limitations") or [])
    if not ownership.get("verified"):
        limitations.append({"code": ownership.get("code") or "source_workspace_unproven",
                            "note": "来源工作区归属未证明：本阶段仅做只读证据消费验证，不作为正式接入依据。"})  # i18n: ignore
    expectation_set = expectation_set_summary(expectations)
    if expectations is not None and not expectation_set["complete"]:
        # a set that pins too little verifies at most degraded: "the run is self-consistent" is not "the run is
        # the accepted baseline"
        if verdict == "passed":
            verdict = "degraded"
        limitations.append({"code": "expectations_incomplete",
                            "note": "有效期望集不完整（缺 " + ", ".join(expectation_set["missing"])
                                    + "）：完整通过必须绑定完整期望集。"})  # i18n: ignore
    if report.get("extraction") is not None and verdict != "passed":
        # rows captured during a read that did not fully verify are never shipped: extraction exists only for a
        # full pass, and a rejected/degraded verification carries no replayable material
        report["extraction"] = None
    report.update({
        "verdict": verdict,
        "checks": checks,
        "expectations": expectations.name if expectations else report.get("expectations"),
        "expectationSet": expectation_set,
        "phases": phases,
        "authorization": {
            "workspaceOwnership": ownership,
            "useAuthorization": {"verified": False, "code": "use_authorization_not_claimed",
                                 "note": "工作区归属只证明 run 由当前工作区产生；任何其他用途授权另行取得，"  # i18n: ignore
                                         "list_runs 不等于任意用途权限。"},
        },
        "limitations": limitations,
    })
    return report


def apply_limitations(report: dict, limitations: list[dict]) -> dict:
    """Fold caller-side findings (e.g. a failed whole-table file channel) into a verification report. A limitation
    never upgrades a verdict; it caps ``passed`` down to ``degraded`` so a partial result can never be read as a
    full evidence pass."""
    if not limitations:
        return report
    merged = {**report, "limitations": [*(report.get("limitations") or []), *limitations]}
    if merged.get("verdict") == "passed":
        merged["verdict"] = "degraded"
    return merged


# ── content checks ──────────────────────────────────────────────────────────────────────────────────────────────────


def _content_checks(expectations: GoldenExpectations, references: ReferenceSet, resolved: dict,
                    canonical: dict, exclusions_key: str | None, invocation: dict, info: dict,
                    record, not_run, gold: dict, exclusions_declared: bool = False,
                    exclusions_required: bool = False, extraction: dict | None = None) -> None:
    """The content phase: counts, scores, signal joins, per-section constituents and execution semantics. Every
    check here depends on references the structure phase resolved; a missing dependency is ``not_run``, never a
    silent pass."""
    decisions, ranking = resolved.get("decisions"), resolved.get("ranking")
    accepted: list[str] = []
    skipped: list[str] = []
    ranking_rows: list[dict] = []

    # frozen parameter digest and the signal pin: declared evidence must match the frozen content (problem C.5/C.6)
    if not invocation:
        not_run("params_digest", "invocation_unresolved")
        not_run("signal_pin", "invocation_unresolved")
        params, items = None, None
    else:
        params = invocation.get("params")
        if expectations.params_digest is not None:
            if isinstance(params, dict):
                record("params_digest", _canonical_digest(params) == expectations.params_digest,
                       code="params_digest_mismatch")
            else:
                record("params_digest", False, code="params_digest_mismatch")
        items = invocation.get("libraryValues", {}).get("items") \
            if isinstance(invocation.get("libraryValues"), dict) else None
    if invocation and (expectations.signal_version_id is not None or expectations.signal_name is not None):
        if not isinstance(items, list) or len(items) != 1:
            record("signal_pin", False, code="signal_pin_not_unique",
                   items=len(items) if isinstance(items, list) else None)
        else:
            item = items[0]
            ok = (item.get("name") == expectations.signal_name
                  and (expectations.signal_field is None or expectations.signal_field in (item.get("fields") or []))
                  and item.get("version") == expectations.signal_version
                  and isinstance(item.get("version"), int) and not isinstance(item.get("version"), bool)
                  and item.get("versionId") == expectations.signal_version_id)
            record("signal_pin", ok, code="signal_pin_mismatch", name=item.get("name"),
                   version=item.get("version"), versionId=item.get("versionId"),
                   expectedVersion=expectations.signal_version, expectedVersionId=expectations.signal_version_id)

    if decisions is not None:
        rows = _rows(references.file_of(decisions["name"]), ["ts_available", "state", "version"])
        if rows is None:
            record("decisions_structure", False, code="reference_unreadable")
        else:
            seen: set[str] = set()
            duplicate = False
            unknown: list[str] = []
            for row in rows:
                section = str(row.get("ts_available"))
                if section in seen:
                    duplicate = True
                seen.add(section)
                state = row.get("state")
                if extraction is not None and section not in extraction["sections"]:
                    extraction["sections"][section] = {"tsAvailableNs": int(section), "state": state,
                                                       "version": row.get("version")}
                if state == expectations.decision_state:
                    accepted.append(section)
                elif state == "skipped":
                    skipped.append(section)          # counted, never converted into a target
                else:
                    unknown.append(str(state))
            versions = {row.get("version") for row in rows}
            versions_strict = all(_strict_int(version) for version in versions)
            value_agrees = ((expectations.decisions is None or len(accepted) == expectations.decisions)
                            and not duplicate and not unknown
                            and (expectations.decision_version is None
                                 or versions == {expectations.decision_version}))
            ok = value_agrees and versions_strict
            # a boolean masquerading as the pinned integer version is a type fault of its own (M2-A.3 problem 10);
            # every other version/value disagreement stays the structural mismatch it always was
            code = "decisions_structure_mismatch"
            if versions and not versions_strict and (expectations.decision_version is None
                                                     or versions == {expectations.decision_version}):
                code = "decision_version_not_integer"
            record("decisions_structure", ok, code=code, rows=len(rows),
                   accepted=len(accepted), skipped=len(skipped),
                   unknownStates=sorted(set(unknown)), duplicateSections=duplicate or None,
                   versions=sorted(str(version) for version in versions),
                   expectedRows=expectations.decisions, expectedVersion=expectations.decision_version)
            gold.update({"decisions": len(rows), "acceptedEvents": len(accepted), "skippedEvents": len(skipped)})

    if decisions is not None and ranking is not None:
        rows = _rows(references.file_of(ranking["name"]),
                     ["ts_available", "instrument", "rank", "value", "weight"])
        if rows is None:
            not_run("decisions_ranking_agree", "ranking_unreadable")
            not_run("targets_top_n", "ranking_unreadable")
        else:
            ranking_rows = rows
            if extraction is not None:
                extraction["rankingRows"] = rows
            ranking_sections = sorted({str(row["ts_available"]) for row in ranking_rows}, key=int)
            positive_rows = [row for row in ranking_rows
                             if isinstance(row.get("weight"), (int, float)) and not isinstance(row.get("weight"), bool)
                             and row["weight"] > 0]
            per_section: Counter = Counter(str(row["ts_available"]) for row in positive_rows)
            outside = sorted({str(row["ts_available"]) for row in positive_rows
                              if str(row["ts_available"]) not in accepted} - set(skipped))
            in_skipped = sorted({str(row["ts_available"]) for row in positive_rows
                                 if str(row["ts_available"]) in skipped})
            weights_total = sum(float(row["weight"]) for row in positive_rows)
            gold.update({"rankingRows": len(ranking_rows), "rankingSections": len(ranking_sections),
                         "positiveTargets": len(positive_rows),
                         "firstDecision": _iso_of_ns(ranking_sections[0]) if ranking_sections else None,
                         "lastDecision": _iso_of_ns(ranking_sections[-1]) if ranking_sections else None})
            record("decisions_ranking_agree",
                   (expectations.ranking_rows is None or len(ranking_rows) == expectations.ranking_rows)
                   and (expectations.ranking_sections is None
                        or len(ranking_sections) == expectations.ranking_sections)
                   and ranking_sections == accepted,
                   code="decisions_ranking_mismatch", decisionSections=len(accepted),
                   rankingSections=len(ranking_sections),
                   missingSections=sorted(set(accepted) - set(ranking_sections))[:5],
                   extraSections=sorted(set(ranking_sections) - set(accepted))[:5],
                   expectedRows=expectations.ranking_rows, expectedSections=expectations.ranking_sections)
            record("targets_structure",
                   (expectations.per_section_targets is None
                    or (bool(per_section) and all(count == expectations.per_section_targets
                                                  for count in per_section.values())))
                   and (not positive_rows or expectations.weight_each is None
                        or all(abs(float(row["weight"]) - expectations.weight_each) <= _WEIGHT_TOLERANCE
                               for row in positive_rows))
                   and (expectations.invest_fraction is None or not ranking_sections
                        or abs(weights_total - expectations.invest_fraction * len(accepted))
                        <= _FRACTION_TOLERANCE)
                   and not outside,
                   code="targets_structure_mismatch" if not outside else "target_outside_accepted_section",
                   perSection=sorted(set(per_section.values())), positiveTotal=len(positive_rows),
                   expectedEach=expectations.weight_each, expectedPerSection=expectations.per_section_targets,
                   outsideSections=outside[:5] or None, skippedSectionsWithTargets=in_skipped[:5] or None)
            if expectations.first_decision or expectations.last_decision:
                first_ok = not expectations.first_decision or (ranking_sections and
                                                               _iso_of_ns(ranking_sections[0]).startswith(
                                                                   expectations.first_decision))
                last_ok = not expectations.last_decision or (ranking_sections and
                                                             _iso_of_ns(ranking_sections[-1]).startswith(
                                                                 expectations.last_decision))
                record("decision_span", first_ok and last_ok, code="decision_span_mismatch",
                       first=gold.get("firstDecision"), last=gold.get("lastDecision"))
            # M2-A.3 problems 1/2: per accepted section the positive weights are exactly the top-N ranks —
            # strict integer ranks 1..N with none skipped and no instrument carried in from outside the N.
            # (The original strategy's Top-N contract, re-derived from the frozen evidence alone.)
            positive_by_section: dict[str, list[dict]] = {}
            for row in positive_rows:
                positive_by_section.setdefault(str(row["ts_available"]), []).append(row)
            top_n_bad = []
            for section in accepted:
                rows_here = positive_by_section.get(section) or []
                if not rows_here:
                    continue
                ranks = [row.get("rank") for row in rows_here]
                if not all(_strict_int(rank) for rank in ranks) \
                        or sorted(ranks) != list(range(1, len(rows_here) + 1)):
                    top_n_bad.append(section)
            record("targets_top_n", not top_n_bad, code="targets_not_top_n",
                   sections=top_n_bad[:5] or None, sectionsChecked=len(accepted),
                   perSection=sorted({len(positive_by_section[section]) for section in accepted
                                      if positive_by_section.get(section)}) or None)

    if ranking_rows:
        _ranking_integrity(expectations, ranking_rows, record)
        _ranking_order(expectations, ranking_rows, record, not_run)

    # the execution ledger: one row per accepted section, never for a skipped one, never duplicated
    ledger_name = canonical.get("ledger")
    if accepted:
        if ledger_name is None:
            record("ledger_sections", False, code="ledger_reference_missing")
        else:
            rows = _rows(references.file_of(ledger_name), ["at", "targets", "orders", "unfilled", "count",
                                                           "actual"])
            if extraction is not None:
                extraction["ledgerRows"] = rows or []
            if rows is None:
                record("ledger_sections", False, code="reference_unreadable")
            else:
                ats = [int(row["at"]) for row in rows]
                expected_ms = {int(section) // 1_000_000 for section in accepted}
                skipped_ms = {int(section) // 1_000_000 for section in skipped}
                duplicated = len(ats) != len(set(ats))
                missing = sorted(expected_ms - set(ats))
                extra = sorted(set(ats) - expected_ms)
                skipped_hit = sorted(set(ats) & skipped_ms)
                record("ledger_sections",
                       not duplicated and not missing and not extra and not skipped_hit,
                       code="ledger_duplicate_section" if duplicated
                       else "ledger_section_missing" if missing
                       else "ledger_section_for_skipped" if skipped_hit
                       else "ledger_section_mismatch",
                       ledgerRows=len(ats), missing=missing[:5], extra=extra[:5],
                       skipped=skipped_hit[:5] or None)

    # M2-A.3 problems 2/4: every accepted section's own ledger targets must agree with the ranking's positive
    # targets — per symbol, per weight — with cash and explicit zeros as separate facts (never derived from
    # orders, fills or positions, which stay execution evidence)
    if accepted and ledger_name is not None and ranking_rows:
        _ledger_target_checks(expectations, references, ledger_name, accepted, ranking_rows, invocation,
                              record, gold)
    else:
        not_run("targets_ledger_agree", "ledger_or_ranking_unresolved")

    # M2-B.1: per accepted section the execution evidence itself is parsed strictly — orders/unfilled/actual as
    # legal JSON of the declared shape, count as a strict integer equal to the real order count, every order
    # carrying its required fields with finite numbers. A corrupt document is a structured rejection, never a
    # silent empty array; missing evidence, corruption and a legal empty list are three different codes.
    if accepted and ledger_name is not None:
        _execution_evidence_checks(references, ledger_name, accepted, record, gold, extraction)
    else:
        not_run("execution_evidence", "ledger_or_sections_unresolved")

    signals_name = canonical.get("signals")
    if signals_name is None:
        not_run("signals_shape", "signals_reference_missing")
        not_run("signal_linkage", "signals_reference_missing")
    else:
        if expectations.signals_rows is not None:
            try:
                rows = _rows_of(references.file_of(signals_name))
            except Exception:  # noqa: BLE001
                rows = None
            gold["signalsRows"] = rows
            record("signals_shape", rows == expectations.signals_rows, code="signals_row_mismatch",
                   rows=rows, expected=expectations.signals_rows)
        if accepted and ranking_rows:
            _signal_linkage(expectations, references, signals_name, accepted, ranking_rows, record, gold)
        else:
            not_run("signal_linkage", "decisions_or_ranking_unresolved")

    if accepted and invocation:
        _constituent_checks(expectations, references, resolved, canonical, exclusions_key, invocation, info,
                            record, not_run, gold, accepted, ranking_rows,
                            exclusions_declared, exclusions_required, extraction)
    else:
        not_run("ranked_within_constituents",
                "no_accepted_sections" if not accepted else "invocation_unresolved")
        if expectations.exclusions_rows is not None:
            # the required exclusion evidence cannot even be looked at without the invocation: recorded, not dropped
            not_run("exclusions_cross_check", "invocation_unresolved")
            not_run("exclusions_shape", "invocation_unresolved")
    if expectations.example_decision:
        _example_checks(expectations, references, resolved, canonical, [str(s) for s in accepted],
                        [row for row in ranking_rows
                         if isinstance(row.get("weight"), (int, float))
                         and not isinstance(row.get("weight"), bool) and row["weight"] > 0],
                        record, not_run, gold)


def _ranking_integrity(expectations: GoldenExpectations, ranking_rows: list[dict], record) -> None:
    """Per section (M2-A.2 problem D, M2-A.3 problems 1/3/10): ranks are strict integers, unique, and form the
    complete 1..n sequence; every instrument appears at exactly one rank; every score and weight is a finite
    number and no weight is negative."""
    by_section: dict[str, list[dict]] = {}
    for row in ranking_rows:
        by_section.setdefault(str(row["ts_available"]), []).append(row)
    typed = [section for section, rows in by_section.items()
             if any(not _strict_int(row.get("rank")) for row in rows)]
    duplicated = [section for section, rows in by_section.items()
                  if all(_strict_int(row.get("rank")) for row in rows)
                  and len({row.get("rank") for row in rows}) != len(rows)]
    broken = [section for section, rows in by_section.items()
              if all(_strict_int(row.get("rank")) for row in rows)
              and sorted(int(row["rank"]) for row in rows) != list(range(1, len(rows) + 1))]
    repeated = [section for section, rows in by_section.items()
                if len({row.get("instrument") for row in rows}) != len(rows)]
    negative = [section for section, rows in by_section.items()
                if any(isinstance(row.get("weight"), (int, float)) and not isinstance(row.get("weight"), bool)
                       and row["weight"] < 0 for row in rows)]
    not_finite = sum(1 for row in ranking_rows
                     if not _finite(row.get("value")) or not _finite(row.get("weight")))
    code = ("ranking_rank_not_integer" if typed
            else "ranking_duplicate_rank" if duplicated
            else "ranking_rank_sequence" if broken
            else "ranking_duplicate_instrument" if repeated
            else "ranking_weight_negative" if negative
            else "ranking_value_not_finite" if not_finite else None)
    record("ranking_integrity", code is None, code=code,
           typedSections=typed[:5] or None, duplicateSections=duplicated[:5] or None,
           brokenSections=broken[:5] or None, repeatedSections=repeated[:5] or None,
           negativeSections=negative[:5] or None, notFinite=not_finite or None)


def _ranking_order(expectations: GoldenExpectations, ranking_rows: list[dict], record, not_run) -> None:
    """The original strategy's ordering semantics, row by row (M2-B boundary finding 2): along the rank column
    the frozen published score must move in the *pinned* direction — the engine's own selection order — not
    merely occupy a contiguous 1..n sequence. Equal scores keep their engine-given order: the consumer verifies
    the direction the contract pins and invents no tie-break rule of its own."""
    if expectations.ranking_direction is None:
        not_run("ranking_order", "ranking_direction_unpinned")
        return
    ascending = expectations.ranking_direction == "ascending"
    if expectations.ranking_direction not in ("ascending", "descending"):
        record("ranking_order", False, code="ranking_direction_invalid", direction=expectations.ranking_direction)
        return
    by_section: dict[str, list[dict]] = {}
    for row in ranking_rows:
        by_section.setdefault(str(row["ts_available"]), []).append(row)
    bad: list[dict] = []
    for section, rows in by_section.items():
        ordered = sorted(rows, key=lambda row: row.get("rank") if _strict_int(row.get("rank")) else 0)
        scores = [row.get("value") for row in ordered if _finite(row.get("value"))]
        ordered_scores = sorted(scores) if ascending else sorted(scores, reverse=True)
        if scores != ordered_scores:
            bad.append({"section": _iso_of_ns(int(section)), "ranks": len(rows)})
    record("ranking_order", not bad, code="ranking_order_mismatch",
           direction=expectations.ranking_direction, sectionsChecked=len(by_section),
           mismatchedSections=[entry["section"] for entry in bad[:5]] or None)


CASH_KEY = "CASH"   # the ledger's cash line: a separate fact, never an instrument target


def _positive_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _zero_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def _weights_match(left: dict, right: dict, tol: float = _WEIGHT_TOLERANCE) -> bool:
    """The pilot's own comparison semantics (same key sets, equal values within tolerance), re-derived here —
    the consumer never imports from the pilot script."""
    return left.keys() == right.keys() and all(abs(left[key] - right[key]) <= tol for key in left)


def _ledger_target_checks(expectations: GoldenExpectations, references: ReferenceSet, ledger_name: str,
                          accepted: list[str], ranking_rows: list[dict], invocation: dict,
                          record, gold: dict) -> None:
    """Every accepted section's ledger targets must carry exactly the positive targets the ranking names — same
    symbols (through the frozen display map), same weights. Cash and the explicit zero entries are handled as the
    separate facts the original semantics keep them: cash is checked against 1 − Σ positive weights, and a
    ledger zero entry must name a symbol in the run's frozen universe (``invocation.display``, disjoint from the
    section's positive targets — matching ``strategy_presets.py``, which seeds 0.0 across all tradable universe
    instruments, wider than the current section's ranked rows). Targets come from the ledger and the ranking only
    — never reconstructed from orders, fills or positions."""
    display = invocation.get("display") if isinstance(invocation, dict) else None
    display_map = {entry.get("nativeInstrument"): entry.get("symbol") for entry in display
                   if isinstance(entry, dict)} if isinstance(display, list) else {}
    universe_symbols = {symbol for symbol in display_map.values() if isinstance(symbol, str) and symbol}
    rows = _rows(references.file_of(ledger_name), ["at", "targets"])
    by_at: dict[int, dict] = {}
    if rows is not None:
        for row in rows:
            try:
                by_at[int(row["at"])] = row
            except (TypeError, ValueError):
                pass
    positives: dict[str, dict[str, float]] = {}
    for row in ranking_rows:
        weight = row.get("weight")
        if not isinstance(weight, (int, float)) or isinstance(weight, bool):
            continue
        section = str(row["ts_available"])
        if weight > 0:
            positives.setdefault(section, {})[row.get("instrument")] = float(weight)
    missing, duplicate_keys, unreadable, invalid, mismatched, unknown_zeros, cash_bad = [], [], [], [], [], [], []
    agreed = 0
    for section in accepted:
        row = by_at.get(int(section) // 1_000_000)
        if row is None:
            missing.append(section)
            continue
        targets, problem = _strict_json_value(row.get("targets"), kind="map")
        if problem == "duplicate_key":
            duplicate_keys.append(section)
            continue
        if targets is None:
            unreadable.append(section)
            continue
        # M2-B boundary finding 1: legality comes *before* classification. Every non-cash ledger weight must be a
        # finite, non-negative number — a boolean, a negative, a null or a string belongs to no weight class and
        # must refuse the section instead of silently falling through the positive/zero split.
        illegal = sorted(key for key, value in targets.items()
                         if key != CASH_KEY and not (isinstance(value, (int, float))
                                                     and not isinstance(value, bool)
                                                     and isfinite(float(value)) and value >= 0))
        if illegal:
            invalid.append(section)
            continue
        expected = {display_map.get(native): weight for native, weight in positives.get(section, {}).items()}
        ledger_positive = {key: value for key, value in targets.items()
                           if key != CASH_KEY and _positive_number(value)}
        if any(symbol is None for symbol in expected) or not _weights_match(expected, ledger_positive):
            mismatched.append(section)
            continue
        ledger_zeros = {key for key, value in targets.items() if key != CASH_KEY and _zero_number(value)}
        allowed_zeros = universe_symbols - expected.keys()
        if not ledger_zeros <= allowed_zeros:
            unknown_zeros.append(section)
            continue
        cash = targets.get(CASH_KEY)
        invested = fsum(positives.get(section, {}).values())
        # cash is its own fact: present or not, it is never a weight class — and a present cash line must be a
        # real number that equals 1 − Σ positive weights, cross-checked against the high-precision sum the
        # derivation itself uses (M2-B.1)
        if CASH_KEY in targets and not _finite(cash):
            cash_bad.append(section)
            continue
        if cash is not None and abs(float(cash) - (1.0 - invested)) > _FRACTION_TOLERANCE:
            cash_bad.append(section)
            continue
        agreed += 1
    code = ("ledger_targets_section_missing" if missing
            else "ledger_targets_duplicate_key" if duplicate_keys
            else "ledger_targets_unreadable" if unreadable
            else "ledger_targets_invalid_weight" if invalid
            else "ledger_targets_mismatch" if mismatched
            else "ledger_zero_target_unknown" if unknown_zeros
            else "ledger_cash_mismatch" if cash_bad else None)
    record("targets_ledger_agree", code is None, code=code,
           sectionsChecked=len(accepted), agreed=agreed,
           missingSections=missing[:5] or None, duplicateKeySections=duplicate_keys[:5] or None,
           unreadableSections=unreadable[:5] or None,
           invalidWeightSections=invalid[:5] or None, mismatchedSections=mismatched[:5] or None,
           unknownZeroSections=unknown_zeros[:5] or None, cashMismatchSections=cash_bad[:5] or None)
    gold["ledgerTargetsAgreedSections"] = agreed


# ── M2-B.1: strict execution evidence — corrupt, missing and legally empty are three different facts ────────────────


def _strict_json_value(raw, *, kind: str) -> tuple[Any, str | None]:
    """Strictly parse one ledger JSON column: ``None``/absent is *missing*, a repeated key in any object is
    *duplicate_key* (whether values agree or conflict), an unparseable string is *corrupt*, and a parseable
    document of the wrong shape is *shape*. A corrupt or duplicate-key document is never silently coerced into
    an empty value or resolved by last-write-wins."""
    if raw is None:
        return None, "missing"
    value = raw
    if isinstance(raw, str):
        try:
            value = _strict_json_loads(raw)
        except DuplicateJsonKeyError:
            return None, "duplicate_key"
        except ValueError:
            return None, "corrupt"
    if kind == "list" and not isinstance(value, list):
        return None, "shape"
    if kind == "map" and not isinstance(value, dict):
        return None, "shape"
    return value, None


# The order facts the native ledger can prove — exactly the field set the producer serializes per ledger order
# (modules/quant/native/strategy_report.py, the ``rebalances`` row: name/side/qty/filled/price/status/reason).
# The order quantity is ``qty``; ``price`` is the one field the producer legitimately writes as ``None`` (an
# order that never traded has no price evidence). A contract test pins this tuple to the producer's site.
ORDER_FACT_KEYS = ("name", "side", "qty", "filled", "price", "status", "reason")

# The ledger's order directions — exactly the two literals the producer's ``order_rows`` writes (``"Buy" if
# … == "BUY" else "Sell"``). A contract test pins this set to that site, so the consumer and the fixture can
# never drift back to a private direction vocabulary.
ORDER_SIDES = frozenset({"Buy", "Sell"})

_OVERFILL_TOLERANCE = 1e-9


def _order_problem(order) -> str | None:
    """The stable refusal code for one ledger order entry, or ``None``. Structure first (an object with a
    non-empty ``name``/``side``/``status`` and a null-or-string ``reason``), then the direction contract: the
    side must be one of the producer's two mappings, not merely any non-empty string. Then the numbers: ``qty``
    and ``filled`` must be finite non-negative numbers — the ordered quantity is required evidence, the native
    producer writes it on every order — and ``price``, when it is not the producer's legal ``None``, must be a
    finite non-negative number. Finally the consistency rule: a fill can never exceed its order."""
    if not isinstance(order, dict):
        return "execution_order_invalid"
    if not isinstance(order.get("name"), str) or not order["name"]:
        return "execution_order_invalid"
    if not isinstance(order.get("side"), str) or not order["side"]:
        return "execution_order_invalid"
    if order["side"] not in ORDER_SIDES:
        return "execution_order_side_invalid"
    if not isinstance(order.get("status"), str) or not order["status"]:
        return "execution_order_invalid"
    if order.get("reason") is not None and not isinstance(order["reason"], str):
        return "execution_order_invalid"
    for key in ("qty", "filled"):
        value = order.get(key)
        if not _finite(value) or float(value) < 0:
            return "execution_order_quantity_invalid"
    price = order.get("price")
    if price is not None and (not _finite(price) or float(price) < 0):
        return "execution_order_quantity_invalid"
    if float(order["filled"]) > float(order["qty"]) + _OVERFILL_TOLERANCE:
        return "execution_order_overfill"
    return None


def _unfilled_problem(entry) -> bool:
    if not isinstance(entry, dict):
        return True
    if not isinstance(entry.get("name"), str) or not entry["name"]:
        return True
    return entry.get("reason") is not None and not isinstance(entry["reason"], str)


def _section_execution_problem(row: dict) -> tuple[str | None, list[str]]:
    """The first stable refusal code for one ledger row's execution evidence (plus missing actual symbols when
    applicable), in a fixed order: orders → count → unfilled → actual → actual coverage of targets → auxiliary
    ledger maps (ranks/values). ``(None, [])`` means the row's execution evidence is complete, legal and
    self-consistent."""
    orders, problem = _strict_json_value(row.get("orders"), kind="list")
    if problem == "missing":
        return "execution_orders_missing", []
    if problem == "duplicate_key":
        return "execution_orders_duplicate_key", []
    if problem == "corrupt":
        return "execution_orders_corrupt", []
    if problem == "shape":
        return "execution_orders_shape", []
    count = row.get("count")
    if count is None:
        return "execution_count_missing", []
    if not _strict_int(count):
        return "execution_count_not_integer", []
    if int(count) != len(orders):
        return "execution_count_mismatch", []
    for order in orders:
        problem = _order_problem(order)
        if problem is not None:
            return problem, []
    unfilled, problem = _strict_json_value(row.get("unfilled"), kind="list")
    if problem == "missing":
        return "execution_unfilled_missing", []
    if problem == "duplicate_key":
        return "execution_unfilled_duplicate_key", []
    if problem == "corrupt":
        return "execution_unfilled_corrupt", []
    if problem == "shape":
        return "execution_unfilled_shape", []
    if any(_unfilled_problem(entry) for entry in unfilled):
        return "execution_unfilled_invalid", []
    actual, problem = _strict_json_value(row.get("actual"), kind="map")
    if problem == "missing":
        return "execution_actual_missing", []
    if problem == "duplicate_key":
        return "execution_actual_duplicate_key", []
    if problem == "corrupt":
        return "execution_actual_corrupt", []
    if problem == "shape":
        return "execution_actual_shape", []
    for key, value in actual.items():
        if not isinstance(key, str) or not key or not _finite(value) or float(value) < 0:
            return "execution_actual_invalid", []
    # Native strategy_report.py:1094 outputs actual over {*targets, *actual}, explicitly writing 0.0 for any
    # unheld target symbol. Every non-CASH target symbol must appear explicitly in actual (missing != explicit
    # zero), while native valid extra holdings remain allowed once their weights pass legality above.
    targets, targets_problem = _strict_json_value(row.get("targets"), kind="map")
    if targets_problem == "duplicate_key":
        return "execution_targets_duplicate_key", []
    if targets_problem is not None:
        return "execution_targets_unreadable", []
    required_actual = {key for key in targets if key != CASH_KEY}
    missing_actual = sorted(required_actual - actual.keys())
    if missing_actual:
        return "execution_actual_missing_targets", missing_actual
    for column in ("ranks", "values"):
        if row.get(column) is not None:
            _, problem = _strict_json_value(row.get(column), kind="map")
            if problem == "duplicate_key":
                return f"execution_{column}_duplicate_key", []
            if problem == "corrupt":
                return f"execution_{column}_corrupt", []
            if problem == "shape":
                return f"execution_{column}_shape", []
    return None, []


def _execution_evidence_checks(references: ReferenceSet, ledger_name: str, accepted: list[str],
                               record, gold: dict, extraction: dict | None) -> None:
    """Per accepted section the execution ledger is verified strictly: the parsed order count must equal the
    ledger's own ``count``, every order entry must carry its required fields with finite numbers, the unfilled
    and actual columns (and auxiliary ledger JSON maps when present) must be legal strict-JSON documents of
    their declared shape with no duplicate keys, and ``actual`` must explicitly cover every non-CASH target
    symbol of the section. A legal zero-order section passes as the zero fact it is; a corrupt, duplicate-key
    or missing column refuses with its own stable code — it is never read as an empty array."""
    rows = _rows(references.file_of(ledger_name),
                 ["at", "targets", "ranks", "values", "orders", "unfilled", "actual", "count"])
    if extraction is not None and rows is not None:
        extraction["executionRows"] = rows
    if rows is None:
        record("execution_evidence", False, code="reference_unreadable")
        return
    by_ms: dict[int, dict] = {}
    for row in rows:
        try:
            by_ms[int(row["at"])] = row
        except (TypeError, ValueError):
            continue
    problems: list[dict] = []
    missing_actual_symbols: list[str] = []
    for section in accepted:
        row = by_ms.get(int(section) // 1_000_000)
        if row is None:
            continue                      # a missing ledger section is the ledger/targets checks' own refusal
        problem, missing_symbols = _section_execution_problem(row)
        if problem is not None:
            problems.append({"section": _iso_of_ns(int(section)), "code": problem})
            for symbol in missing_symbols:
                if symbol not in missing_actual_symbols:
                    missing_actual_symbols.append(symbol)
    code = problems[0]["code"] if problems else None
    record("execution_evidence", code is None, code=code, sectionsChecked=len(accepted),
           problemSections=[entry["section"] for entry in problems[:5]] or None,
           problemCodes=sorted({entry["code"] for entry in problems}) or None,
           missingActualSymbols=missing_actual_symbols[:5] or None)
    gold["executionSectionsChecked"] = len(accepted)


def _signal_rows_at(references: ReferenceSet, signals_name: str, accepted_ns: list[int]) -> list[dict] | None:
    """Frozen signal rows restricted to the accepted decision sections (vectorised filter; the frozen file also
    carries rows on days with no decision, which is normal and never treated as a mismatch)."""
    path = references.file_of(signals_name)
    if path is None:
        return None
    try:
        import pyarrow as pa
        import pyarrow.compute as pc

        table = _table(path, ["name", "instrument", "field", "value", "version", "ts_event", "ts_init"])
        stamps = table.column("ts_init")
        if not pa.types.is_integer(stamps.type):
            stamps = pc.cast(stamps, pa.int64())
        keep = pa.array(sorted(set(accepted_ns)), pa.int64())
        # the sections' rows are the join set; a one-day window after each section is kept so a signal stamped
        # after its own decision (the look-ahead defect) stays visible and classifiable
        first, last = min(accepted_ns), max(accepted_ns)
        accepted_set = set(accepted_ns)
        in_window = pc.and_(pc.greater(stamps, pa.scalar(first, pa.int64())),
                            pc.less_equal(stamps, pa.scalar(last + 86_400_000_000_000, pa.int64())))
        rows = table.filter(pc.or_(pc.is_in(stamps, value_set=keep), in_window)).to_pylist()
        rows = [row for row in rows if int(row["ts_init"]) in accepted_set
                or any(moment < int(row["ts_init"]) <= moment + 86_400_000_000_000 for moment in accepted_ns)]
    except Exception:  # noqa: BLE001 - unreadable declared content is a failed check, not a crash
        return None
    selected = []
    for row in rows:
        try:
            row["ts_init"], row["ts_event"] = int(row["ts_init"]), int(row["ts_event"])
        except (TypeError, ValueError):
            return None
        selected.append(row)
    return selected


def _signal_linkage(expectations: GoldenExpectations, references: ReferenceSet, signals_name: str,
                    accepted: list[str], ranking_rows: list[dict], record, gold: dict) -> None:
    """The native join (M2-A.2 problem D): every ranked row of an accepted section traces to exactly one frozen
    signal of the pinned name/field at ``ts_init == section``; score, integer version and the label clock must
    agree. Row counts are never compared — the frozen file legitimately holds rows no ranking row consumes."""
    accepted_ns = [int(section) for section in accepted]
    rows = _signal_rows_at(references, signals_name, accepted_ns)
    if rows is None:
        record("signal_linkage", False, code="reference_unreadable")
        return
    by_instrument: dict[str, list[dict]] = {}
    for row in rows:
        by_instrument.setdefault(row.get("instrument"), []).append(row)
    problems: Counter = Counter()
    linked = 0
    for section in accepted:
        moment = int(section)
        for row in (candidate for candidate in ranking_rows if str(candidate["ts_available"]) == section):
            instrument = row.get("instrument")
            candidates = [event for event in by_instrument.get(instrument, []) if event["ts_init"] == moment
                          and (expectations.signal_name is None or event.get("name") == expectations.signal_name)
                          and (expectations.signal_field is None or event.get("field") == expectations.signal_field)]
            if not candidates:
                # a signal stamped into the same session but after the decision is a look-ahead defect; a row on
                # some other, later decision day is simply a non-matching section (the file covers many days)
                later = [event for event in by_instrument.get(instrument, []) if moment < event["ts_init"] <= moment + 86_400_000_000_000
                         and (expectations.signal_name is None or event.get("name") == expectations.signal_name)
                         and (expectations.signal_field is None or event.get("field") == expectations.signal_field)]
                problems["signal_from_future" if later else "signal_not_available_at_section"] += 1
                continue
            if len(candidates) > 1:
                problems["signal_duplicate"] += 1
                continue
            event = candidates[0]
            if not _finite(event.get("value")) or not _finite(row.get("value")):
                problems["signal_value_not_finite"] += 1
            elif float(event["value"]) != float(row["value"]):
                problems["signal_value_mismatch"] += 1
            elif not _strict_int(event.get("version")):
                # ``True`` is ``1`` to ``==`` — the frozen version is a strict integer or it is wrong (M2-A.3 10)
                problems["signal_version_not_integer"] += 1
            elif expectations.signal_version is not None and event.get("version") != expectations.signal_version:
                problems["signal_version_mismatch"] += 1
            elif event["ts_event"] > event["ts_init"]:
                problems["signal_clock_mismatch"] += 1
            else:
                linked += 1
    total = sum(1 for candidate in ranking_rows if str(candidate["ts_available"]) in accepted)
    gold["signalLinkedRows"] = linked
    record("signal_linkage", not problems and linked == total, code=next(iter(problems), "signal_linkage_failed"),
           linked=linked, ranked=total, problems=dict(problems) or None)


def _constituent_checks(expectations: GoldenExpectations, references: ReferenceSet, resolved: dict,
                        canonical: dict, exclusions_key: str | None, invocation: dict, info: dict,
                        record, not_run, gold: dict, accepted: list[str], ranking_rows: list[dict],
                        exclusions_declared: bool = False, exclusions_required: bool = False,
                        extraction: dict | None = None) -> None:
    """Original time-point membership for *every* accepted decision section (M2-A.2 problem E) — from the
    invocation document the run froze, through the real identity chain, never from today's index composition and
    never rebuilt backwards out of the ranked symbols. The check direction is one-way: every ranked instrument
    must already be inside the frozen member set of that decision time."""
    index = invocation.get("index") if isinstance(invocation, dict) else None
    members = index.get("members") if isinstance(index, dict) else None
    if not isinstance(members, list):
        record("constituents_readable", False, code="invocation_members_missing")
        not_run("ranked_within_constituents", "invocation_members_missing")
        return
    gold["memberIntervals"] = len(members)
    record("constituents_readable",
           expectations.member_intervals is None or len(members) == expectations.member_intervals,
           code="member_interval_mismatch", intervals=len(members), expected=expectations.member_intervals)

    # the stable identity chain: native engine id → info.sources instrumentId → frozen member instrumentId.
    # Both directions must be one-to-one: one native with two ids *and* two natives sharing one id are the same
    # broken mapping — the second form silently duplicates a section's stable target (M2-A.3 problem 6).
    sources_map: dict[str, str] = {}
    conflicts: list[str] = []
    shared: dict[str, list[str]] = {}
    for source in (info.get("sources") or []) if isinstance(info.get("sources"), list) else []:
        native, instrument = source.get("nativeInstrument"), (source.get("instrument") or {}).get("instrumentId")
        if not isinstance(native, str) or not isinstance(instrument, str):
            continue
        if native in sources_map and sources_map[native] != instrument:
            conflicts.append(native)
        sources_map[native] = instrument
        shared.setdefault(instrument, []).append(native)
    duplicated_ids = sorted(iid for iid, natives in shared.items() if len(natives) > 1)
    record("identity_mapping", not conflicts and not duplicated_ids, code="identity_mapping_conflict",
           instruments=sorted(set(conflicts))[:5], duplicateInstrumentIds=duplicated_ids[:5] or None)
    display = invocation.get("display") if isinstance(invocation, dict) else None
    display_map = {entry.get("nativeInstrument"): entry.get("symbol") for entry in display} \
        if isinstance(display, list) else {}
    if extraction is not None:
        extraction["identity"]["nativeToInstrumentId"] = dict(sources_map)
        extraction["identity"]["nativeToSymbol"] = dict(display_map)

    gaps: list[dict] = []
    outside: list[dict] = []
    section_stats: list[dict] = []
    for section in accepted:
        moment_ms = int(section) // 1_000_000
        members_here = set()
        for member in members:
            known, effective, until = member.get("knownAt"), member.get("effectiveTime"), member.get("effectiveUntil")
            if not isinstance(known, int) or not isinstance(effective, int):
                continue
            if known <= moment_ms and effective <= moment_ms and (until is None or int(until) >= moment_ms):
                if member.get("instrumentId"):
                    members_here.add(member["instrumentId"])
        rows = [row for row in ranking_rows if str(row["ts_available"]) == section]
        for row in rows:
            instrument_id = sources_map.get(row.get("instrument"))
            if instrument_id is None:
                gaps.append({"section": _iso_of_ns(moment_ms * 1_000_000), "instrument": row.get("instrument")})
            elif instrument_id not in members_here:
                outside.append({"section": _iso_of_ns(moment_ms * 1_000_000), "instrumentId": instrument_id,
                                "symbol": display_map.get(row.get("instrument"))})
        section_stats.append({"section": _iso_of_ns(moment_ms * 1_000_000), "members": len(members_here),
                              "ranked": len(rows)})
    gold["constituentSections"] = section_stats
    record("ranked_within_constituents", not gaps and not outside,
           code="identity_mapping_gap" if gaps else "ranked_outside_constituents",
           unmapped=gaps[:5], outside=outside[:5], sectionsChecked=len(accepted))

    info_instruments = {entry.get("id"): entry.get("symbol") for entry in info.get("instruments") or []}
    if info_instruments:
        mismatched = sorted({row.get("instrument") for row in ranking_rows
                             if info_instruments.get(row.get("instrument")) is not None
                             and info_instruments[row.get("instrument")] != display_map.get(row.get("instrument"))})
        record("display_matches_info", not mismatched, code="identity_mapping_conflict", instruments=mismatched[:5])
    else:
        # the auxiliary display cross-check has no evidence to run against: recorded as not_run, never dropped
        not_run("display_matches_info", "info_instruments_missing")

    example_ns = _section_of_prefix(expectations.example_decision, accepted) \
        if expectations.example_decision else None
    if example_ns is None:
        if expectations.example_decision:
            not_run("members_at_example", "example_section_missing")
        return
    example_stat = next((stat for stat in section_stats if stat["section"].startswith(expectations.example_decision
                                                                                        or "~")), None)
    gold["membersAtExample"] = example_stat["members"] if example_stat else None
    gold["rankedAtExample"] = example_stat["ranked"] if example_stat else None
    record("members_at_example",
           expectations.members_at_example is None or (example_stat and example_stat["members"]
                                                       == expectations.members_at_example),
           code="members_at_example_mismatch", members=example_stat["members"] if example_stat else None,
           expected=expectations.members_at_example,
           rule="knownAt <= decisionAt and effectiveTime <= decisionAt <= effectiveUntil")
    record("ranked_at_example",
           expectations.ranked_at_example is None or (example_stat and example_stat["ranked"]
                                                      == expectations.ranked_at_example),
           code="ranked_at_example_mismatch", ranked=example_stat["ranked"] if example_stat else None,
           expected=expectations.ranked_at_example)
    if expectations.example_symbol:
        native_ids = sorted(native for native, code in display_map.items() if code == expectations.example_symbol)
        example_rows = [row for row in ranking_rows
                        if str(row["ts_available"]) == example_ns and row.get("instrument") in native_ids]
        ok = (len(example_rows) == 1
              and (expectations.example_rank is None or example_rows[0].get("rank") == expectations.example_rank)
              and (expectations.example_weight is None
                   or abs(float(example_rows[0].get("weight") or 0.0) - expectations.example_weight)
                   <= _WEIGHT_TOLERANCE))
        record("example_ranked", ok, code="example_rank_mismatch", symbol=expectations.example_symbol,
               rankedRows=len(example_rows),
               rank=example_rows[0].get("rank") if example_rows else None,
               expectedRank=expectations.example_rank)
        # the display symbol must trace to a member instrumentId at the example time — symbol is auxiliary only
        symbol_iids = {sources_map.get(native) for native in native_ids}
        record("example_symbol_is_member",
               bool(symbol_iids) and None not in symbol_iids
               and all(symbol_iid in _members_at(members, int(example_ns) // 1_000_000)
                       for symbol_iid in symbol_iids),
               code="example_symbol_not_member", symbol=expectations.example_symbol)

    inline_exclusions = index.get("exclusions") if isinstance(index, dict) else None
    if isinstance(inline_exclusions, list):
        gold["exclusionsInline"] = len(inline_exclusions)
        if exclusions_key is not None:
            try:
                declared_rows = _rows_of(references.file_of(exclusions_key))
            except Exception:  # noqa: BLE001
                declared_rows = None
            record("exclusions_cross_check", declared_rows == len(inline_exclusions),
                   code="exclusions_mismatch", parquetRows=declared_rows, inline=len(inline_exclusions))
            if expectations.exclusions_rows is not None:
                record("exclusions_shape", declared_rows == expectations.exclusions_rows,
                       code="exclusions_count_mismatch", rows=declared_rows,
                       expected=expectations.exclusions_rows)
        else:
            record("exclusions_cross_check", False, code="exclusions_reference_missing")
    elif exclusions_required or exclusions_declared:
        # M2-A.3 problem 7: the exclusion evidence is required (by the expectations, or because the run's own
        # index declares the table) — deleting the inline list must fail the check, never drop it from the
        # report and never let the rest of a verification pass without it.
        record("exclusions_cross_check", False, code="exclusions_inline_missing",
               declared=exclusions_declared, required=exclusions_required)
        not_run("exclusions_shape", "exclusions_inline_missing")


def _members_at(members: list, moment_ms: int) -> set:
    here = set()
    for member in members:
        known, effective, until = member.get("knownAt"), member.get("effectiveTime"), member.get("effectiveUntil")
        if isinstance(known, int) and isinstance(effective, int) and known <= moment_ms \
                and effective <= moment_ms and (until is None or int(until) >= moment_ms):
            if member.get("instrumentId"):
                here.add(member["instrumentId"])
    return here


def _invalid_weight_detail(actual: dict, symbol: str) -> dict[str, Any]:
    """Controlled, strictly JSON-serializable detail for a missing or invalid post-order weight: raw
    ``NaN``/``±Inf`` floats never enter the verification report, and every invalid shape stays distinguishable
    from a normal JSON ``null``."""
    if symbol not in actual:
        return {"postOrderWeightStatus": "missing"}
    raw = actual[symbol]
    if raw is None:
        return {"postOrderWeightStatus": "null"}
    if isinstance(raw, bool):
        return {"postOrderWeightStatus": "invalid_type", "postOrderWeightType": "bool"}
    if isinstance(raw, float) and not isfinite(raw):
        label = "NaN" if isnan(raw) else ("Infinity" if raw > 0 else "-Infinity")
        return {"postOrderWeightStatus": "non_finite", "postOrderWeight": label}
    return {"postOrderWeightStatus": "invalid_type", "postOrderWeightType": type(raw).__name__}


def _example_checks(expectations: GoldenExpectations, references: ReferenceSet, resolved: dict,
                    canonical: dict, accepted: list[str], positive_rows: list[dict], record, not_run,
                    gold: dict) -> None:
    """The pre-match example: the symbol is ranked into the target *before* any order exists, and the ledger's
    execution record stays a separate fact (rejected order, zero filled, target kept)."""
    example_ns = _section_of_prefix(expectations.example_decision, accepted)
    if example_ns is None:
        record("example_decision", False, code="example_section_missing", expected=expectations.example_decision)
        return
    if expectations.per_section_targets is not None and expectations.example_symbol:
        here = [row for row in positive_rows if str(row.get("ts_available")) == example_ns]
        record("example_section_targets", len(here) == expectations.per_section_targets,
               code="example_targets_mismatch", ranked=len(here), expected=expectations.per_section_targets)
    symbol = expectations.example_symbol
    ledger_name = canonical.get("ledger")
    if not symbol or not ledger_name:
        not_run("example_decision", "ledger_or_symbol_missing")
        return
    rows = _rows(references.file_of(ledger_name), ["at", "targets", "orders", "unfilled", "actual"])
    rows = [row for row in (rows or []) if int(row["at"]) == int(example_ns) // 1_000_000]
    if not rows:
        record("example_decision", False, code="ledger_section_missing", at=int(example_ns) // 1_000_000)
        return
    ledger_row = rows[0]
    targets, targets_problem = _strict_json_value(ledger_row["targets"], kind="map")
    orders, problem = _strict_json_value(ledger_row["orders"], kind="list")
    unfilled, unfilled_problem = _strict_json_value(ledger_row["unfilled"], kind="list")
    actual, actual_problem = _strict_json_value(ledger_row["actual"], kind="map")
    if targets_problem is not None or problem is not None or unfilled_problem is not None or actual_problem is not None:
        # the example's own execution evidence is unreadable: a failed check with a stable code — never a crash
        record("example_decision", False, code="example_execution_unreadable",
               targets=targets_problem, orders=problem, unfilled=unfilled_problem, actual=actual_problem)
        return
    orders = [order for order in orders if isinstance(order, dict)]
    states: dict[str, int] = {}
    for order in orders:
        states[order.get("status")] = states.get(order.get("status"), 0) + 1
    gold["exampleOrders"] = len(orders)
    kept = abs(float(targets.get(symbol) or 0.0) - (expectations.example_weight or 0.0)) <= _WEIGHT_TOLERANCE
    rejected = next((order for order in orders if order.get("status") == "Rejected" and order.get("name") == symbol),
                    None)
    # G02's fourth fact: the rejected example symbol's post-order weight must be *explicit zero evidence*.
    # The native ledger writes the actual weight for every target symbol (0.0 when nothing was held), so the
    # golden line demands the symbol present in ``actual`` with a legal finite weight exactly zero: a missing
    # key, an empty map, a null or a non-numeric weight is missing evidence (its own code), a finite nonzero
    # weight is a proven position (a different code). Both refuse the verification with nothing recorded.
    # A golden-sample constraint — never generalized into "every rejected order has no position".
    if symbol not in actual or not _finite(actual[symbol]):
        record("example_decision", False, code="example_post_order_position_unknown",
               symbol=symbol, **_invalid_weight_detail(actual, symbol))
        return
    post_weight = float(actual[symbol])
    if post_weight != 0.0:
        record("example_decision", False, code="example_post_order_position_nonzero",
               symbol=symbol, postOrderWeight=post_weight)
        return
    ok = (kept and rejected is not None and float(rejected.get("filled") or 0.0) == 0.0
          and (expectations.example_orders is None or len(orders) == expectations.example_orders)
          and (expectations.example_filled is None or states.get("Filled", 0) == expectations.example_filled)
          and (expectations.example_rejected is None or states.get("Rejected", 0) == expectations.example_rejected)
          and any(isinstance(entry, dict) and entry.get("name") == symbol for entry in unfilled))
    record("example_decision", ok, code="example_execution_semantics",
           orders=len(orders), states={key: value for key, value in states.items() if key},
           postOrderWeight=post_weight)


# ── M2-B: the ranked history adapter's extraction, captured inside the verified read ────────────────────────────────


def _cash_contract_active(cash_contract: dict | None) -> bool:
    """Whether the caller pinned a confirmed long-only-equal budget: the only contract class whose remaining
    cash the consumer derives. Without it the cash stays the ledger's own explicit fact (or none)."""
    return isinstance(cash_contract, dict) and cash_contract.get("kind") == "long_only_equal"


def _build_extraction(extraction: dict | None, gold: dict, materials: dict,
                      cash_contract: dict | None = None) -> dict | None:
    """Assemble the ranked history adapter's material from what the verified read captured (M2-B). The ranking is
    the *complete* per-section ranking — never a paginated top summary — and ranking, decision, target and
    simulation facts stay separate fields of one section record; the positive targets come from the ranking and
    the ledger only, never from orders, fills or positions.

    Cash (M2-B.1): after the positive targets verified, the remaining cash is derived by high-precision
    summation. Under a confirmed ``long_only_equal`` contract the derived value is the section's cash whenever
    the ledger carries no explicit CASH line, and an explicit line is only kept after the ledger check
    independently cross-checked it against the same derivation. ``cashSource`` records which one it was.

    Execution facts (M2-B.1): the ledger's own order facts (side/quantity/filled/price/status/reason where it
    carries them), its unfilled reasons and its post-order actual positions are preserved verbatim; the real
    execution times stay explicitly unknown — the decision instant is never reused as orderAt or fillAt.
    This build runs for rejected reads too and is discarded with them, so a corrupt section never ships."""
    if not extraction:
        return None
    contract = cash_contract if _cash_contract_active(cash_contract) else None
    identity = extraction.get("identity") or {}
    iid_of = identity.get("nativeToInstrumentId") or {}
    symbol_of = identity.get("nativeToSymbol") or {}
    ledger_by_ms: dict[int, dict] = {}
    for row in extraction.get("ledgerRows") or []:
        try:
            ledger_by_ms[int(row["at"])] = row
        except (TypeError, ValueError, KeyError):
            continue
    ranking_by_section: dict[str, list[dict]] = {}
    for row in extraction.get("rankingRows") or []:
        ranking_by_section.setdefault(str(row.get("ts_available")), []).append(row)
    stats_by_section = {stat.get("section"): stat for stat in gold.get("constituentSections") or []}
    run_id = materials.get("runId")
    sections = []
    for section, meta in sorted((extraction.get("sections") or {}).items(), key=lambda item: int(item[0])):
        if meta.get("state") != "rebalanced":
            continue                                     # skipped events are counted, never converted to targets
        ns = int(section)
        ms = ns // 1_000_000
        rows = ranking_by_section.get(section) or []
        ranking = []
        for row in sorted(rows, key=lambda item: item.get("rank") if _strict_int(item.get("rank")) else 0):
            native = row.get("instrument")
            ranking.append({"nativeInstrument": native, "instrumentId": iid_of.get(native),
                            "symbol": symbol_of.get(native), "rank": row.get("rank"), "score": row.get("value"),
                            "weight": row.get("weight"), "selected": _positive_number(row.get("weight"))})
        ledger = ledger_by_ms.get(ms) or {}
        orders, _ = _strict_json_value(ledger.get("orders"), kind="list")
        unfilled, _ = _strict_json_value(ledger.get("unfilled"), kind="list")
        actual, _ = _strict_json_value(ledger.get("actual"), kind="map")
        targets_map, _ = _strict_json_value(ledger.get("targets"), kind="map")
        orders = [order for order in (orders or []) if isinstance(order, dict)]
        unfilled = unfilled or []
        actual = actual or {}
        targets_map = targets_map or {}
        # the native order shape is preserved verbatim: every key the ledger carries rides along, with None
        # kept as the producer's own "no evidence for this fact" (e.g. the price of an order that never traded)
        order_facts = [{key: order.get(key) for key in ORDER_FACT_KEYS if key in order} for order in orders]
        stat = stats_by_section.get(_iso_of_ns(ns)) or {}
        derived_cash = 1.0 - fsum(float(row["weight"]) for row in ranking if _positive_number(row.get("weight")))
        raw_cash = targets_map.get(CASH_KEY)
        if _finite(raw_cash):
            cash, cash_source = float(raw_cash), "explicit"
        elif contract is not None:
            cash, cash_source = derived_cash, "derived"
        else:
            cash, cash_source = None, None
        sections.append({
            "decisionAtNs": ns, "decisionAtMs": ms, "decisionAt": _iso_of_ns(ns),
            "decisionId": f"{run_id}-{ns}",
            "decisionVersion": meta.get("version"),
            "coverage": {"poolTotal": stat.get("members"), "ranked": stat.get("ranked")},
            "ranking": ranking,
            "targets": [{"instrumentId": item["instrumentId"], "symbol": item["symbol"], "rank": item["rank"],
                         "signalValue": item["score"], "targetWeight": item["weight"],
                         "reasonCode": "ranked_lowest_published_score"}
                        for item in ranking if item["selected"]],
            "explicitZeroTargetSymbols": sorted(key for key, value in targets_map.items()
                                                if key != CASH_KEY and _zero_number(value)),
            "targetCashWeight": cash,
            "cashSource": cash_source,
            "targetCashDerivedWeight": derived_cash if contract is not None else None,
            "simulation": {"ordersCount": len(orders),
                           "orderStatusCounts": dict(sorted(
                               Counter(str(order.get("status")) for order in orders).items())),
                           "orders": order_facts,
                           "unfilled": unfilled,
                           "actualWeights": {str(key): value for key, value in actual.items()},
                           "executionTimes": {"orderAt": "unknown", "fillAt": "unknown",
                                              "evidence": "ledger_row_instant_only",
                                              "note": "原账本未携带订单/成交时间戳；快照事件时刻是账本行的记录时刻，"  # i18n: ignore
                                                      "不充当 orderAt 或 fillAt。"}},
        })
    all_sections = extraction.get("sections") or {}
    return {"source": {"runId": run_id, "objectId": materials.get("object")},
            "sections": sections,
            "identity": {"nativeToInstrumentId": iid_of, "nativeToSymbol": symbol_of},
            "totals": {"decisionEvents": len(all_sections), "acceptedSections": len(sections),
                       "skippedEvents": sum(1 for meta in all_sections.values() if meta.get("state") == "skipped"),
                       "rankingRows": gold.get("rankingRows"), "positiveTargets": gold.get("positiveTargets")}}
