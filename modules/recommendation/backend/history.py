"""M2-B history service: verified replay history, recorded through the M1 store, and queried per workspace.

The recording rule is absolute: **rows enter the store only from a fully verified evidence pass whose source the
recorder proved itself** (M2-B.1). The recorder accepts evidence through one protocol only —
:class:`RunEvidenceSource` — a source that proves workspace ownership with the public ``quant.list_runs`` proof
(``scope=workspace``, the selected object, ``state=completed``, paged to the end) and then reads the run's
materials through the public ``read_run(part="materials")`` contract. There is no parameter that hands the recorder a
materials blob or an ownership dictionary: the formal path is the Quant source over the generated public client,
the synthetic tests implement the same protocol over isolated seeds, and every identity the proof names —
workspace, binding revision (read back from the store, never trusted from the caller), object, original run,
request run, materials run and expectation set — is cross-checked before anything is written. An incomplete or
mismatched proof, a swapped binding object or baseline run, and a rejected verification all refuse the recording
with ``evidence_not_verified`` and write nothing.

Each accepted decision section is recorded per enabled channel as its own historical snapshot (``mode=replay``,
``validity=historical``), keyed by a semantic request key (slot identity + source run + section instant + adapter
identity), so a retry reproduces the original publication and a changed result under the same key is a
``nondeterministic`` conflict, never a silent replace. The whole recording commits as **one atomic batch**
(M2-B.1): a gate refusal halfway through rolls every section back — history is never left half-written — and a
failed batch leaves only an audit record behind.

History records are marked as replay everywhere a consumer can see: the payload's mode/validity, the ``replay``
block carrying the source run and the section's native instant, and ``notify=False`` — no outbox event, no live
pointer, no notification, no schedule. The real golden chain (pilot #8) stays explicitly blocked until an
authorized evidence export exists; recording from synthetic isolated seeds is the verified path this phase ships.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import UTC, date, datetime
from typing import Protocol

from .adapters.ranked import RankedHistoryAdapter, identity_of
from .domain import (
    BindingConfig,
    Channel,
    DomainError,
    Mode,
    request_key,
    slot_identity,
    utc_ms_to_iso,
)
from .providers.evidence import GoldenExpectations, consume_materials
from .store import Store

DEFAULT_ACTOR = "history-replay"
_LOG = logging.getLogger(__name__)
_LEASE_TTL_MS = 600_000
_HISTORY_CHANNELS = (Channel.DECISION, Channel.SIMULATION)


class RunEvidenceSource(Protocol):
    """Synchronous evidence source protocol (used by isolated unit seeds). A source pins one trusted workspace,
    proves workspace ownership with the public list_runs proof, and only then hands over the materials it read
    through the public contract. ``collect`` returns ``{"ownership": …, "materials": …}``; a failed proof carries
    no materials at all."""

    workspace: str

    def collect(self, object_id: str, run_id: str) -> dict: ...


class AsyncRunEvidenceSource(Protocol):
    """Asynchronous evidence source protocol (used by the formal :class:`QuantEvidenceSource` over
    ``ModuleProcess``). Public RPCs must be awaited on the event loop that owns the module pipe."""

    workspace: str

    async def collect(self, object_id: str, run_id: str) -> dict: ...


def _prepare_recording(store: Store, *, workspace_id: str, binding_id: str, revision: int,
                       source: RunEvidenceSource | AsyncRunEvidenceSource, request_run_id: str | None,
                       channels: frozenset[Channel] | None) -> tuple[BindingConfig, RankedHistoryAdapter,
                                                                     frozenset[Channel], str]:
    if request_run_id is None:
        raise DomainError(code="invalid_input", message="a recording names the run it records (requestRunId)")
    if getattr(source, "workspace", None) != workspace_id:
        raise _source_refused("workspace_context_mismatch", stage="identity",
                              message="the evidence source's trusted workspace is not this recording's workspace")
    config = stored_revision_config(store, workspace_id, binding_id, revision)
    adapter = RankedHistoryAdapter()
    wanted = assert_adapter_supported(config, adapter, channels)
    return config, adapter, wanted, request_run_id


def _consume_and_persist(store: Store, *, workspace_id: str, revision: int, config: BindingConfig,
                         adapter: RankedHistoryAdapter, wanted: frozenset[Channel], collected: object,
                         expectations: GoldenExpectations | None, request_run_id: str, actor: str,
                         lease_ttl_ms: int) -> dict:
    if not isinstance(collected, dict):
        raise _source_refused("source_response_invalid", stage="ownership")
    ownership = validated_ownership_proof(collected.get("ownership"), workspace_id=workspace_id,
                                          object_id=config.object_id, run_id=request_run_id)
    materials = collected.get("materials")
    if not isinstance(materials, dict):
        # a failed proof hands over no materials: the chain stopped before any read
        raise _source_refused("materials_not_read", stage="materials")
    assert_source_identity(materials, request_run_id=request_run_id, config=config, expectations=expectations)
    cash_contract = config.budget.as_rule() if config.budget is not None else None
    report = consume_materials(materials, expectations, request_run_id=request_run_id, ownership=ownership,
                               extract=True, cash_contract=cash_contract)
    extraction = report.get("extraction")
    if report.get("verdict") != "passed" or not extraction:
        raise DomainError(
            code="evidence_not_verified",
            message="history is recorded only from a fully verified evidence pass; nothing was written",
            details={"stage": "verification", "verdict": report.get("verdict"),
                     "failedCodes": sorted({entry.get("code") for entry in report.get("checks") or []
                                            if entry.get("status") == "failed" and entry.get("code")})})
    source_run_id = extraction["source"]["runId"]
    assert_frozen_config(config, expectations)
    identity = identity_of(config, revision, source_run_id=source_run_id,
                           timezone=config.timezone, observed_at=utc_ms_to_iso(_now_ms()))
    manifest_evidence = {"digests": report.get("digests") or {}, "consumed": report.get("consumedReferences") or [],
                         "expectationSet": report.get("expectationSet")}
    entries, recorded = [], []
    for section in extraction["sections"]:
        session_date = adapter.session_date(section, config.timezone)
        entry = {"sessionDate": session_date.isoformat(), "decisionId": section["decisionId"], "channels": {}}
        for channel in _HISTORY_CHANNELS:
            if channel not in wanted:
                continue
            if channel is Channel.SIMULATION and not section["simulation"]["ordersCount"]:
                continue  # an execution snapshot exists only where the ledger recorded orders
            key = request_key(slot_identity(workspace_id, config, revision, session_date, channel, Mode.REPLAY),
                              {"decisionAtNs": section["decisionAtNs"], "sourceRunId": source_run_id,
                               "channel": channel.value,
                               "adapter": {"kind": config.adapter_kind.value, "version": config.adapter_version}})
            entries.append({
                "bindingId": config.binding_id, "revision": revision, "market": config.market,
                "sessionDate": session_date, "channel": channel, "mode": Mode.REPLAY,
                "requestKey": key,
                "payload": adapter.payload(section, channel, identity=identity),
                "manifest": evidence_manifest(section, source_run_id=source_run_id,
                                              adapter_kind=config.adapter_kind.value,
                                              adapter_version=config.adapter_version,
                                              digests=manifest_evidence["digests"],
                                              consumed=manifest_evidence["consumed"],
                                              expectation_set=manifest_evidence["expectationSet"]),
                "runId": source_run_id,
            })
            entry["channels"][channel.value] = len(entries) - 1     # resolved from the batch result below
        recorded.append(entry)
    try:
        published = store.publish_history_batch(workspace_id, entries, actor=actor, explicit_validation=True,
                                                lease_ttl_ms=lease_ttl_ms)
    except DomainError as error:
        audit_batch_failure(store, workspace_id, config, error, actor=actor)
        raise
    for item in recorded:
        for channel_value, index in item["channels"].items():
            item["channels"][channel_value] = published[index]["snapshotId"]
    return {"sourceRunId": source_run_id, "recorded": recorded, "totals": extraction["totals"],
            "expectationSet": report["expectationSet"], "verdict": "passed"}


def record_run_history(store: Store, *, workspace_id: str, binding_id: str, revision: int,
                       source: RunEvidenceSource, expectations: GoldenExpectations | None = None,
                       request_run_id: str | None = None, actor: str = DEFAULT_ACTOR,
                       channels: frozenset[Channel] | None = None,
                       lease_ttl_ms: int = _LEASE_TTL_MS) -> dict:
    """Synchronous recording entry (for synchronous sources / isolated unit seeds): prove one run's source,
    consume its evidence with the existing public consumer, and record every accepted section as replay history
    in one atomic batch. Async sources such as :class:`QuantEvidenceSource` must use
    :func:`record_run_history_async` on the owning event loop."""
    config, adapter, wanted, run_id = _prepare_recording(
        store, workspace_id=workspace_id, binding_id=binding_id, revision=revision,
        source=source, request_run_id=request_run_id, channels=channels,
    )
    collected = source.collect(config.object_id, run_id)
    if inspect.isawaitable(collected):
        if inspect.iscoroutine(collected):
            collected.close()
        raise DomainError(
            code="async_source_requires_async_recorder",
            message="an async evidence source must be recorded with record_run_history_async on the event loop",
        )
    return _consume_and_persist(
        store, workspace_id=workspace_id, revision=revision, config=config, adapter=adapter,
        wanted=wanted, collected=collected, expectations=expectations,
        request_run_id=run_id, actor=actor, lease_ttl_ms=lease_ttl_ms,
    )


async def record_run_history_async(store: Store, *, workspace_id: str, binding_id: str, revision: int,
                                   source: AsyncRunEvidenceSource, expectations: GoldenExpectations | None = None,
                                   request_run_id: str | None = None, actor: str = DEFAULT_ACTOR,
                                   channels: frozenset[Channel] | None = None,
                                   lease_ttl_ms: int = _LEASE_TTL_MS) -> dict:
    """Async-safe formal recording entry: reads the stored binding revision off the event loop, awaits the
    source's public RPCs (ownership proof → materials read) directly on the event loop that owns
    ``ModuleProcess``, then runs Parquet consumption and the atomic SQLite batch write via ``asyncio.to_thread``."""
    config, adapter, wanted, run_id = await asyncio.to_thread(
        _prepare_recording,
        store, workspace_id=workspace_id, binding_id=binding_id, revision=revision,
        source=source, request_run_id=request_run_id, channels=channels,
    )
    collected = await source.collect(config.object_id, run_id)
    return await asyncio.to_thread(
        _consume_and_persist,
        store, workspace_id=workspace_id, revision=revision, config=config, adapter=adapter,
        wanted=wanted, collected=collected, expectations=expectations,
        request_run_id=run_id, actor=actor, lease_ttl_ms=lease_ttl_ms,
    )


def stored_revision_config(store: Store, workspace_id: str, binding_id: str, revision: int) -> BindingConfig:
    """The binding revision's actual configuration, read back from the store — the recorder never trusts a
    caller-supplied config (M2-B.1): the stored immutable revision is what a recording binds to, and its stored
    digest must still match its own content."""
    found = store.get_revision_config(workspace_id, binding_id, revision)
    config = BindingConfig.from_dict(found["config"])
    if config.digest() != found["configDigest"]:
        raise DomainError(code="revision_config_corrupt",
                          message="the stored revision config does not match its recorded digest")
    return config


def assert_adapter_supported(config: BindingConfig, adapter: RankedHistoryAdapter,
                             channels: frozenset[Channel] | None) -> frozenset[Channel]:
    """The stored revision must pin exactly this history adapter's kind and version, and only channels the
    adapter carries may be recorded (M2-B.1)."""
    if config.adapter_kind is not adapter.kind or config.adapter_version != adapter.version:
        raise DomainError(
            code="adapter_identity_mismatch",
            message="history recording runs on the ranked-targets adapter; the stored revision pins another"
                    " adapter identity",
            details={"stage": "identity", "code": "adapter_identity_mismatch",
                     "adapter": {"kind": config.adapter_kind.value, "version": config.adapter_version},
                     "supported": {"kind": adapter.kind.value, "version": adapter.version}})
    wanted = channels if channels is not None else config.channels
    unsupported = sorted(channel.value for channel in wanted if channel not in _HISTORY_CHANNELS)
    if unsupported:
        raise DomainError(code="adapter_channel_unsupported",
                          message="the ranked history adapter carries only the decision and simulation channels",
                          details={"stage": "identity", "code": "adapter_channel_unsupported",
                                   "channels": unsupported})
    return frozenset(wanted)


def validated_ownership_proof(ownership, *, workspace_id: str, object_id: str, run_id: str) -> dict:
    """The public ownership proof, checked against every identity it must prove (M2-B.1): verified, the proven
    object and run, the recording workspace as the run's own workspace, and the paged ``scope=workspace`` /
    ``state=completed`` provenance. A bare ``{"verified": true}``, a proof of another object or run, and a proof
    naming another workspace all refuse the recording before anything is written."""
    required = {"objectId": object_id, "runId": run_id, "runWorkspaceId": workspace_id,
                "scope": "workspace", "stateFilter": "completed"}
    if not isinstance(ownership, dict) or ownership.get("verified") is not True:
        raise _source_refused("ownership_proof_not_verified", stage="ownership",
                              verified=bool(isinstance(ownership, dict) and ownership.get("verified")))
    missing = sorted(key for key, value in required.items() if ownership.get(key) != value)
    pages = ownership.get("pages")
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
        missing.append("pages")
    if missing:
        raise _source_refused("ownership_proof_incomplete", stage="ownership", missing=missing)
    return ownership


def assert_source_identity(materials: dict, *, request_run_id: str, config: BindingConfig,
                           expectations: GoldenExpectations | None) -> None:
    """The identity chain across source, materials and binding (M2-B.1): the materials are the requested run's,
    and the binding's baseline run *is* that run. The binding's frozen config digests are cross-checked after
    the verification verdict, so a wrong-run attempt is refused with the verification's own evidence codes."""
    if not isinstance(materials.get("paths"), dict):
        raise _source_refused("materials_shape_invalid", stage="identity")
    if materials.get("runId") != request_run_id:
        raise _source_refused("materials_run_mismatch", stage="identity",
                              returned=materials.get("runId"), requested=request_run_id)
    if "objectId" in materials and materials.get("objectId") not in (None, config.object_id):
        raise _source_refused("materials_object_mismatch", stage="identity",
                              returned=materials.get("objectId"), expected=config.object_id)
    if config.baseline_run_id != request_run_id:
        raise _source_refused("baseline_run_mismatch", stage="identity",
                              baselineRunId=config.baseline_run_id, requested=request_run_id)


def assert_frozen_config(config: BindingConfig, expectations: GoldenExpectations | None) -> None:
    """The verified run must be the binding's own frozen baseline (M2-B.1): the revision's parameter digest and,
    where pinned, its signal version must be the ones the verified expectation set pins — a binding whose
    frozen config points at other parameters cannot record this run's history."""
    if expectations is None:
        return
    if expectations.params_digest is not None and config.params_digest != expectations.params_digest:
        raise _source_refused("frozen_config_mismatch", stage="identity", field="paramsDigest")
    if expectations.signal_version_id is not None and config.signal_pins:
        pins = {pin.version_id for pin in config.signal_pins}
        if expectations.signal_version_id not in pins:
            raise _source_refused("frozen_config_mismatch", stage="identity", field="signalVersionId")


def evidence_manifest(section: dict, *, source_run_id: str, adapter_kind: str, adapter_version: int,
                      digests: dict | None = None, consumed: list[str] | None = None,
                      expectation_set: dict | None = None) -> dict:
    """The sealed evidence manifest of one section: which run, which section instant, which adapter, and — when
    the caller passes them — the consumed references and their digests from the verification report."""
    manifest = {
        "kind": "ranked-history-evidence",
        "sourceRunId": source_run_id,
        "decisionAtNs": section["decisionAtNs"],
        "decisionId": section["decisionId"],
        "adapter": {"kind": adapter_kind, "version": adapter_version},
        "extraction": {"rankingRows": len(section["ranking"]), "positiveTargets": len(section["targets"]),
                       "cashWeight": section["targetCashWeight"], "cashSource": section.get("cashSource"),
                       "explicitZeros": len(section["explicitZeroTargetSymbols"])},
    }
    if digests:
        manifest["referenceDigests"] = digests
    if consumed:
        manifest["consumedReferences"] = consumed
    if expectation_set:
        manifest["expectationSet"] = expectation_set
    return manifest


def query_history(store: Store, workspace_id: str, *, binding_id: str | None = None, run_id: str | None = None,
                  date_from: date | None = None, date_to: date | None = None, channel: str | None = None,
                  mode: str | None = None, outcome: str | None = None, limit: int = 500) -> list[dict]:
    """Workspace-isolated history lookup: by strategy (binding), by original run, by decision-date range, per
    channel/mode/outcome. Every row is a summary — the rows live in the snapshot payload and its items."""
    return store.query_history(workspace_id, binding_id=binding_id, run_id=run_id, date_from=date_from,
                               date_to=date_to, channel=channel, mode=mode, outcome=outcome, limit=limit)


def history_detail(store: Store, workspace_id: str, snapshot_id: str) -> dict:
    """One history record in full: the snapshot payload (with the complete ranking) and its item rows."""
    snapshot = store.get_snapshot(workspace_id, snapshot_id)
    snapshot["items"] = store.list_items(workspace_id, snapshot_id)
    return snapshot


def _source_refused(code: str, *, stage: str, message: str | None = None, **details) -> DomainError:
    """One refusal of the source chain, at one stage, with one stable code: the recording gate raises
    ``evidence_not_verified`` and names the stage and the specific cause — nothing was written."""
    detail = {"stage": stage, "code": code}
    detail.update({key: value for key, value in details.items() if value is not None})
    return DomainError(code="evidence_not_verified", message=message or
                       "history is recorded only from a proven, fully verified source; nothing was written",
                       details=detail)


def audit_batch_failure(store: Store, workspace_id: str, config: BindingConfig, error: DomainError, *,
                        actor: str) -> None:
    """After an atomic batch rolled itself back, leave exactly one audit record of the refusal — the audit of a
    failure must never mask the failure it records."""
    try:
        store.audit_event(workspace_id, "history_batch_failed",
                          {"bindingId": config.binding_id, "errorCode": error.code,
                           "details": error.details or {}}, actor=actor)
    except Exception:  # noqa: BLE001 - the trace is best-effort; the original error still propagates
        _LOG.debug("best-effort audit_batch_failure write failed for binding %s", config.binding_id, exc_info=True)


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)
