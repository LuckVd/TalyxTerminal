"""Recommendation's pure domain logic: configuration, immutable results, states, validation and fingerprints.

Nothing here touches storage, the network or Quant/Market; the store and the providers call these functions, and the
unit tests run them on synthetic data. Every user-facing message is built by the routes layer, not here: errors carry a
stable ``code`` so the caller can translate.

Three serialization concepts live here and must never be confused (M1.1, M1.2):

* ``canonical_json`` / ``content_digest`` / ``evidence_digest`` — the **full** stable serialization of a value:
  sorted keys, UTC integer times, sorted sets, NaN refused, and *every field kept*. Persistence (payloads,
  manifests, audit subjects) uses this: stored history is evidence and loses nothing.
* ``semantic_projection`` / ``request_key`` — the **request fingerprint**: the same canonical form over a projection
  that drops only explicitly runtime fields (when-was-this-checked, bookkeeping ids, timings, temp paths). Semantic
  clocks and source identities (an input version's ``publishedAt``, a source ``runId``) are never dropped.
* ``result_digest`` — the **business-output digest** used for idempotency: the full canonical form of a result with
  only the runtime keys removed. A retry whose payload differs in ``observedAt``, generation time, task duration or
  attempt bookkeeping reproduces the original publication; a change in ranks, instruments, weights, decision times
  or source versions is a ``nondeterministic`` failure.
* ``snapshot_summary`` — the **business result summary** of a published payload: identity, verdicts and counts, no
  rows. Outbox notifications and list views carry the summary, not the whole payload.
"""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum, StrEnum

SCHEMA_VERSION = 2
WEIGHT_TOLERANCE = 1e-8

# Runtime fields the request fingerprint drops — and the only ones. Everything else, including an input version's
# publishedAt, a source runId, dataThrough and receipt times, is semantic and stays in the key (v1 §6.3: input clocks
# that affect availability belong in the semantic fingerprint; the random native runId of an attempt never enters a
# requestKey because keys are computed before submission).
NON_SEMANTIC_KEYS = frozenset({
    "observedAt", "receivedAt", "generatedAt", "tookMs", "tempPath", "attemptId", "jobId",
    # Clue/derived runtime metadata: receipts are clues (never the input version), and the display hint of
    # realtime/next backfill must not turn a same-input retry into a second snapshot.
    "realtime", "nextBackfillAt", "receipt", "receiptHint",
})


class DomainError(Exception):
    """A domain rule refused something. ``code`` is stable and translatable upstream; ``message`` is a default."""

    def __init__(self, *, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details


class JobState(StrEnum):
    """A scheduling attempt's progress. Success is only ever reached from ``validating``; ``unknown`` is a
    reconciliation state, not an end — only evidence moves it onward (M1.1)."""

    QUEUED = "queued"
    CHECKING = "checking"
    WAITING_MARKET = "waiting_market"
    WAITING_DATA = "waiting_data"
    RUNNING = "running"
    VALIDATING = "validating"
    SUCCEEDED = "succeeded"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


_TERMINAL_JOB_STATES = {JobState.SUCCEEDED, JobState.BLOCKED, JobState.FAILED, JobState.CANCELLED}
_JOB_TRANSITIONS: dict[JobState, set[JobState]] = {
    JobState.QUEUED: {JobState.CHECKING, JobState.BLOCKED, JobState.FAILED, JobState.CANCELLED, JobState.UNKNOWN},
    JobState.CHECKING: {JobState.WAITING_MARKET, JobState.WAITING_DATA, JobState.RUNNING, JobState.BLOCKED,
                        JobState.FAILED, JobState.CANCELLED, JobState.UNKNOWN},
    JobState.WAITING_MARKET: {JobState.CHECKING, JobState.BLOCKED, JobState.FAILED, JobState.CANCELLED,
                              JobState.UNKNOWN},
    JobState.WAITING_DATA: {JobState.CHECKING, JobState.BLOCKED, JobState.FAILED, JobState.CANCELLED,
                            JobState.UNKNOWN},
    JobState.RUNNING: {JobState.VALIDATING, JobState.BLOCKED, JobState.FAILED, JobState.CANCELLED,
                       JobState.UNKNOWN},
    JobState.VALIDATING: {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.UNKNOWN},
    # unknown: no blind retry. Only an explicit reconciliation moves it onward; even a found-completed native run
    # goes back through validating, so success still passes the same gate as everything else.
    JobState.UNKNOWN: {JobState.BLOCKED},
}


def assert_transition(current: JobState, following: JobState) -> None:
    """Refuse a job-state change the state machine does not allow (idempotent stays are allowed)."""
    if current == following:
        return
    if current in _TERMINAL_JOB_STATES:
        raise DomainError(code="job_state_terminal", message="the job state is terminal and takes no further"
                          " transitions", details={"from": current.value, "to": following.value})
    if following not in _JOB_TRANSITIONS[current]:
        raise DomainError(code="job_state_invalid", message="this job state change is not allowed",
                          details={"from": current.value, "to": following.value})


class ReconciliationResolution(StrEnum):
    """What checking the provider by correlation key proved about an ``unknown`` attempt."""

    FOUND_RUNNING = "found_running"
    FOUND_COMPLETED = "found_completed"
    FOUND_FAILED = "found_failed"
    FOUND_CANCELLED = "found_cancelled"
    NOT_FOUND = "not_found"


RECONCILIATION_TARGETS: dict[ReconciliationResolution, JobState] = {
    ReconciliationResolution.FOUND_RUNNING: JobState.RUNNING,  # resume polling the proven-live run
    ReconciliationResolution.FOUND_COMPLETED: JobState.VALIDATING,  # adopt the run, validate again, then publish
    ReconciliationResolution.FOUND_FAILED: JobState.FAILED,
    ReconciliationResolution.FOUND_CANCELLED: JobState.CANCELLED,
    ReconciliationResolution.NOT_FOUND: JobState.BLOCKED,  # unproven submission: manual reconciliation, no retry
}


def reconciliation_resolution(provider_state: str | None) -> ReconciliationResolution:
    """Map a provider lookup result onto a reconciliation resolution. ``None`` means the provider has no record for
    the correlation key — which proves nothing about whether the submission happened."""
    mapping = {
        "queued": ReconciliationResolution.FOUND_RUNNING, "running": ReconciliationResolution.FOUND_RUNNING,
        "completed": ReconciliationResolution.FOUND_COMPLETED, "failed": ReconciliationResolution.FOUND_FAILED,
        "cancelled": ReconciliationResolution.FOUND_CANCELLED,
    }
    if provider_state not in mapping:
        raise DomainError(code="invalid_input", message="unknown provider state for reconciliation",
                          details={"providerState": provider_state})
    return mapping[provider_state]


class Outcome(StrEnum):
    """What a published day snapshot says. Every enabled strategy gets one every day; absence of data is a state, not
    an empty recommendation."""

    SELECTED = "selected"
    DECIDED = "decided"
    NO_EVENT = "no_event"
    SKIPPED = "skipped"
    EMPTY = "empty"
    UPDATED = "updated"
    UNSUPPORTED = "unsupported"


class Validity(StrEnum):
    CURRENT = "current"
    EXPIRED = "expired"
    HISTORICAL = "historical"


class Channel(StrEnum):
    WATCH = "watch"
    DECISION = "decision"
    SIMULATION = "simulation"


class Mode(StrEnum):
    FORWARD = "forward"
    REPLAY = "replay"
    BACKFILL = "backfill"


class CoverageClass(StrEnum):
    """Per-instrument data coverage. ``UNKNOWN_MISSING`` is the only honest reading when no evidence exists; missing
    bars, a calendar gap or ST text are never treated as suspension."""

    VALID = "valid"
    CONFIRMED_SUSPENDED = "confirmed_suspended"
    INSUFFICIENT_HISTORY = "insufficient_history"
    NOT_APPLICABLE = "not_applicable"
    UNKNOWN_MISSING = "unknown_missing"
    INVALID = "invalid"


class ReasonCode(StrEnum):
    CALENDAR_UNKNOWN = "calendar_unknown"
    MARKET_INCOMPLETE = "market_incomplete"
    COVERAGE_UNEXPLAINED = "coverage_unexplained"
    SIGNAL_STALE = "signal_stale"
    INPUT_REVISION_CHANGED = "input_revision_changed"
    NO_VERIFIED_ROLLING_SIGNAL_VERSION = "no_verified_rolling_signal_version"
    SOURCE_CHANGED = "source_changed"
    ARTIFACT_INCOMPLETE = "artifact_incomplete"
    STRATEGY_SKIPPED = "strategy_skipped"
    NO_PRIOR_FORWARD_DECISION = "no_prior_forward_decision"
    TERMINAL_STATE_MISMATCH = "terminal_state_mismatch"
    SUBMISSION_UNKNOWN = "submission_unknown"
    DEADLINE_MISSED = "deadline_missed"
    CAPABILITY_MISSING = "capability_missing"


class AdapterKind(StrEnum):
    RANKED_TARGETS = "ranked_targets"
    TIMING = "timing"
    EXPOSURE = "exposure"


class Activation(StrEnum):
    DISABLED = "disabled"
    ENABLED = "enabled"
    PAUSED = "paused"


class Publication(StrEnum):
    """Research-only until an explicit deployment decision says otherwise; never a trading endorsement."""

    RESEARCH_ONLY = "research_only"


# ── full serialization: persistence keeps every field ──────────────────────────────────────────────────────────────

def _canonical(value):
    if isinstance(value, Enum):
        return _canonical(value.value)
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DomainError(code="non_finite_number", message="snapshots cannot carry NaN or infinity")
        return value
    if isinstance(value, (datetime,)):
        return to_utc_ms(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_canonical(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False,
                                                         default=str)) if isinstance(value, (set, frozenset)) else items
    raise DomainError(code="unserializable_value", message="snapshots cannot carry this value type",
                          details={"type": type(value).__name__})


def canonical_json(value) -> str:
    """The full stable text form: sorted keys, UTC integer times, sets sorted, NaN refused, **no field dropped**.
    This is the persistence form — history read back is exactly the history that was written."""
    return json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def content_digest(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def evidence_digest(value) -> str:
    """The full-evidence digest — the same computation as ``content_digest``, named for the concept it carries:
    every field of the raw content, runtime noise included."""
    return content_digest(value)


def result_digest(value) -> str:
    """The business-output digest: the canonical form with only the runtime keys removed. Idempotency compares this,
    so a retry with a new observedAt or new bookkeeping ids reproduces the original publication, while any semantic
    change — ranks, instruments, weights, decision times, source versions — still refuses."""
    return content_digest(semantic_projection(value))


# ── request fingerprint: an explicitly reduced projection ───────────────────────────────────────────────────────────

def semantic_projection(value):
    """The fingerprint projection: the canonical form with only the runtime keys from ``NON_SEMANTIC_KEYS`` removed.
    Semantic clocks and source identities survive, at any depth."""
    if isinstance(value, dict):
        return {str(key): semantic_projection(item) for key, item in value.items() if key not in NON_SEMANTIC_KEYS}
    if isinstance(value, (list, tuple)):
        return [semantic_projection(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((semantic_projection(item) for item in value),
                      key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str))
    return _canonical(value)


def request_key(*parts) -> str:
    """sha256 over the canonical form of every semantic input: slot identity, rule/engine fingerprints, input content
    and version fingerprints, adapter identity. Only the explicitly runtime fields are excluded."""
    return hashlib.sha256(canonical_json(semantic_projection(list(parts))).encode("utf-8")).hexdigest()


def to_utc_ms(moment: datetime) -> int:
    """UTC epoch milliseconds. Naive times are refused: a recommendation's clocks must carry their zone."""
    if moment.tzinfo is None:
        raise DomainError(code="naive_datetime", message="times must carry a timezone")
    return int(moment.astimezone(UTC).timestamp() * 1000)


def utc_ms_to_iso(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, tz=UTC).isoformat().replace("+00:00", "Z")


# ── business result summary ─────────────────────────────────────────────────────────────────────────────────────────

_SUMMARY_FIELDS = ("schemaVersion", "bindingId", "bindingRevision", "market", "sessionDate", "channel", "mode",
                   "outcome", "validity", "publication", "snapshotId", "decisionId", "lastDecisionId", "historyGap",
                   "targetCashWeight", "reasonCodes", "observedAt", "publishedAt", "sourceRunId", "inputManifestId",
                   "recipeId", "recipeDigest", "rankedCount", "selectedCount", "comparisonSnapshotId")


def snapshot_summary(payload: dict) -> dict:
    """The business result summary of a published payload: identity, verdicts, clocks and counts — never the rows.
    Outbox notifications and list views carry this, so a consumer can never mistake a summary for a full snapshot."""
    if not isinstance(payload, dict):
        raise DomainError(code="invalid_payload", message="a snapshot summary describes a payload object")
    summary = {key: payload[key] for key in _SUMMARY_FIELDS if payload.get(key) is not None}
    summary["targetCounts"] = len(payload.get("targets") or [])
    summary["eventCounts"] = len(payload.get("events") or [])
    return summary


# ── binding configuration and immutable revisions ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SignalPin:
    parameter: str
    version_id: str


@dataclass(frozen=True)
class LongOnlyEqualBudget:
    """The budget rule of an equal-weight long-only strategy; enforced by the store on the real publish path."""

    weight_each: float
    cash_weight: float
    kind: str = "long_only_equal"

    def __post_init__(self):
        for name, value in (("weight_each", self.weight_each), ("cash_weight", self.cash_weight)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise DomainError(code="invalid_input", message="budget weights must be finite numbers",
                                  details={"field": name})
        if not 0.0 < float(self.weight_each) <= 1.0:
            raise DomainError(code="invalid_input", message="weightEach must be a fraction in (0, 1]")
        if not 0.0 <= float(self.cash_weight) <= 1.0:
            raise DomainError(code="invalid_input", message="cashWeight must be a fraction in [0, 1]")

    def as_rule(self) -> dict:
        return {"kind": self.kind, "weightEach": float(self.weight_each), "cashWeight": float(self.cash_weight)}


@dataclass(frozen=True)
class BindingConfig:
    """One strategy binding as the user configured it. ``activation`` lives on the binding record, not in a revision:
    a revision is immutable, starting and stopping are not. ``active_revision`` (on the binding row) names the one
    revision allowed to run forward; other revisions are candidates for replay/backfill until explicitly activated."""

    binding_id: str
    object_id: str
    baseline_run_id: str
    source_digest: str
    params_digest: str
    settings_digest: str
    engine_identity: str
    adapter_kind: AdapterKind
    signal_pins: tuple[SignalPin, ...] = ()
    market: str = "CN"
    timezone: str = "Asia/Shanghai"
    adapter_version: int = 1
    channels: frozenset[Channel] = frozenset()
    rolling_policy: str | None = None
    budget: LongOnlyEqualBudget | None = None

    def __post_init__(self):
        try:
            uuid.UUID(self.binding_id)
        except ValueError as error:
            raise DomainError(code="invalid_binding_id", message="bindingId must be a UUID") from error
        if not self.object_id or not self.baseline_run_id:
            raise DomainError(code="invalid_source", message="an object and a baseline run are required")
        missing = [name for name in ("source_digest", "params_digest", "settings_digest", "engine_identity")
                   if not getattr(self, name)]
        if missing:
            raise DomainError(code="invalid_source", message="the frozen baseline evidence is incomplete",
                              details={"missing": missing})
        if self.adapter_version < 1:
            raise DomainError(code="invalid_adapter", message="adapter version must be positive")

    def to_dict(self) -> dict:
        return {
            "bindingId": self.binding_id, "objectId": self.object_id, "baselineRunId": self.baseline_run_id,
            "sourceDigest": self.source_digest, "paramsDigest": self.params_digest,
            "settingsDigest": self.settings_digest, "engineIdentity": self.engine_identity,
            "adapter": {"kind": self.adapter_kind.value, "version": self.adapter_version},
            "signalPins": [{"parameter": pin.parameter, "versionId": pin.version_id} for pin in self.signal_pins],
            "market": self.market, "timezone": self.timezone,
            "channels": sorted(channel.value for channel in self.channels),
            "rollingPolicy": self.rolling_policy,
            "budget": ({"kind": self.budget.kind, "weightEach": float(self.budget.weight_each),
                        "cashWeight": float(self.budget.cash_weight)} if self.budget else None),
        }

    @classmethod
    def from_dict(cls, value: dict) -> BindingConfig:
        pins = tuple(SignalPin(parameter=pin["parameter"], version_id=pin["versionId"])
                     for pin in value.get("signalPins") or [])
        budget_value = value.get("budget")
        budget = None
        if budget_value:
            if budget_value.get("kind") != "long_only_equal":
                raise DomainError(code="invalid_input", message="unknown budget kind",
                                  details={"kind": budget_value.get("kind")})
            budget = LongOnlyEqualBudget(weight_each=budget_value["weightEach"],
                                         cash_weight=budget_value["cashWeight"])
        return cls(
            binding_id=value["bindingId"], object_id=value["objectId"], baseline_run_id=value["baselineRunId"],
            source_digest=value["sourceDigest"], params_digest=value["paramsDigest"],
            settings_digest=value["settingsDigest"], engine_identity=value["engineIdentity"],
            adapter_kind=AdapterKind(value["adapter"]["kind"]), adapter_version=value["adapter"].get("version", 1),
            signal_pins=pins, market=value.get("market", "CN"), timezone=value.get("timezone", "Asia/Shanghai"),
            channels=frozenset(Channel(name) for name in value.get("channels") or []),
            rolling_policy=value.get("rollingPolicy"), budget=budget,
        )

    def digest(self) -> str:
        return content_digest(self.to_dict())


def slot_identity(workspace_id: str, config: BindingConfig, revision: int, session_date: date, channel: Channel,
                  mode: Mode) -> dict:
    """The one business key a day result hangs on; the store's day_slots table carries exactly these columns."""
    return {"workspaceId": workspace_id, "bindingId": config.binding_id, "revision": revision,
            "market": config.market, "sessionDate": session_date.isoformat(), "channel": channel.value,
            "mode": mode.value}


def assert_task_allowed(activation: Activation) -> None:
    """No recommendation task may start unless the binding is explicitly enabled (default is disabled)."""
    if activation is Activation.ENABLED:
        return
    if activation is Activation.DISABLED:
        raise DomainError(code="binding_not_enabled", message="binding is disabled; no task may start")
    raise DomainError(code="binding_paused", message="binding is paused; no task may start")


def assert_run_allowed(activation: Activation, mode: Mode, *, explicit_validation: bool = False) -> None:
    """The per-run-kind gate. Automatic live forward runs need an enabled binding. An explicit manual
    authorization (``explicit_validation=True``) allows one-off forward runs on a paused/disabled binding with the
    auto toggle unchanged, and historical replay/backfill validation on a disabled binding. Automatic schedulers
    never pass the flag."""
    if activation is Activation.ENABLED:
        return
    if mode is Mode.FORWARD:
        if explicit_validation:
            return  # one-off manual run on a verified revision; the auto toggle stays unchanged
        assert_task_allowed(activation)
        return
    if activation is Activation.PAUSED:
        raise DomainError(code="binding_paused", message="binding is paused; no task may start")
    if explicit_validation:
        return
    raise DomainError(code="binding_not_enabled", message="binding is disabled; only an explicitly authorized"
                      " historical validation may run a replay or backfill")


# ── payload validation (G09 subset) ────────────────────────────────────────────────────────────────────────────────

def _finite(value, field_name: str, row_ref: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DomainError(code="invalid_payload", message="a numeric field must be finite",
                          details={"row": row_ref, "field": field_name})
    return float(value)


def validate_combination(payload: dict) -> None:
    """Refuse channel/outcome/mode/validity combinations that do not exist in the contract:
    replay/backfill are historical by definition and never live; forward is current or expired; each channel carries
    its own outcomes; an explicit liquidation is a decided decision with full cash, an empty observation set is
    ``empty``, no evidence is ``no_event``, an execution snapshot is ``updated`` with execution events."""
    try:
        channel, mode = Channel(payload["channel"]), Mode(payload["mode"])
        outcome, validity = Outcome(payload["outcome"]), Validity(payload["validity"])
    except (ValueError, KeyError) as error:
        raise DomainError(code="invalid_combination", message="unknown channel, mode, outcome or validity") from error
    if mode is Mode.FORWARD and validity is Validity.HISTORICAL:
        raise DomainError(code="invalid_combination",
                          message="a forward result is live or expired, never historical",
                          details={"mode": mode.value, "validity": validity.value})
    if mode is not Mode.FORWARD and validity is not Validity.HISTORICAL:
        raise DomainError(code="invalid_combination", message="replay and backfill are historical by definition",
                          details={"mode": mode.value, "validity": validity.value})
    allowed = {Channel.WATCH: {Outcome.SELECTED, Outcome.EMPTY, Outcome.UNSUPPORTED},
               Channel.DECISION: {Outcome.DECIDED, Outcome.NO_EVENT, Outcome.SKIPPED, Outcome.UNSUPPORTED},
               Channel.SIMULATION: {Outcome.UPDATED, Outcome.UNSUPPORTED}}
    if outcome not in allowed[channel]:
        raise DomainError(code="invalid_combination", message="this channel does not carry this outcome",
                          details={"channel": channel.value, "outcome": outcome.value})
    targets = payload.get("targets") or []
    events = payload.get("events") or []
    cash = payload.get("targetCashWeight")
    if cash is not None:
        checked = _finite(cash, "targetCashWeight", "payload")
        if not 0.0 <= checked <= 1.0:
            raise DomainError(code="invalid_payload", message="targetCashWeight must be a fraction in [0, 1]")
    if outcome is Outcome.SELECTED and not targets:
        raise DomainError(code="invalid_combination", message="a selected list is never empty; say ``empty``")
    if outcome is Outcome.EMPTY and targets:
        raise DomainError(code="invalid_combination", message="a proven empty set carries no target rows")
    if outcome is Outcome.NO_EVENT and (targets or events or payload.get("decisionId")):
        raise DomainError(code="invalid_combination", message="no event means no rows, no events, no decision")
    if outcome is Outcome.SKIPPED and (targets or payload.get("decisionId")):
        raise DomainError(code="invalid_combination", message="a skipped attempt decided nothing")
    if outcome is Outcome.DECIDED:
        if not payload.get("decisionId") or payload.get("decisionAt") is None:
            raise DomainError(code="invalid_combination",
                              message="a decision carries its native decision id and time")
        if not targets and cash != 1.0:
            raise DomainError(code="invalid_combination",
                              message="a decision without targets is only an explicit full-cash liquidation")
    if outcome is Outcome.UPDATED and not events:
        raise DomainError(code="invalid_combination", message="an execution snapshot carries its execution events")


def is_live_notification(payload: dict) -> bool:
    """Only a forward, still-current result is a live recommendation; everything else is history or a record."""
    return Mode(payload["mode"]) is Mode.FORWARD and Validity(payload["validity"]) is Validity.CURRENT


def validate_snapshot_payload(payload: dict, *, budget_rule: dict | None = None) -> None:
    """Reject anything that is not a well-formed research snapshot: unknown schema, non-finite numbers, duplicate
    ranks or instruments, weights outside a fraction, a budget that does not add up against the payload's real cash
    weight."""
    if not isinstance(payload, dict) or payload.get("schemaVersion") != SCHEMA_VERSION:
        raise DomainError(code="invalid_payload", message="the payload schemaVersion is not supported",
                              details={"expected": SCHEMA_VERSION})
    missing_fields = [name for name in ("bindingId", "sessionDate", "channel", "mode", "outcome", "validity",
                                        "publication") if not payload.get(name)]
    if missing_fields:
        raise DomainError(code="invalid_payload", message="the payload is missing required fields",
                          details={"missing": missing_fields})
    try:
        Channel(payload["channel"])
        Mode(payload["mode"])
        Outcome(payload["outcome"])
        Validity(payload["validity"])
        Publication(payload["publication"])
    except ValueError as error:
        raise DomainError(code="invalid_payload", message="unknown channel, mode, outcome, validity or publication") \
            from error
    try:
        date.fromisoformat(payload["sessionDate"])
    except ValueError as error:
        raise DomainError(code="invalid_payload", message="sessionDate must be YYYY-MM-DD",
                          details={"sessionDate": payload["sessionDate"]}) from error
    targets = payload.get("targets") or []
    if not isinstance(targets, list):
        raise DomainError(code="invalid_payload", message="targets must be a list")
    seen_instruments, seen_ranks = set(), set()
    weight_total = 0.0
    for row in targets:
        instrument_id = row.get("instrumentId")
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise DomainError(code="invalid_payload", message="instrumentId must be a non-empty string",
                              details={"instrumentId": instrument_id})
        reference = instrument_id
        if reference in seen_instruments:
            raise DomainError(code="invalid_payload", message="duplicate instrument in targets",
                              details={"instrumentId": reference})
        seen_instruments.add(reference)
        rank = row.get("rank")
        if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
            raise DomainError(code="invalid_payload", message="rank must be a positive whole number",
                              details={"instrumentId": reference})
        if rank in seen_ranks:
            raise DomainError(code="invalid_payload", message="duplicate rank in targets", details={"rank": rank})
        seen_ranks.add(rank)
        score = row.get("score")
        if score is not None:
            _finite(score, "score", reference)
        direction = row.get("direction")
        if direction not in (None, "long", "short"):
            raise DomainError(code="invalid_payload", message="direction must be long, short or null",
                              details={"instrumentId": reference})
        weight = row.get("weight")
        if weight is not None:
            checked = _finite(weight, "weight", reference)
            if not 0.0 <= checked <= 1.0:
                raise DomainError(code="invalid_payload", message="weight must be a fraction in [0, 1]",
                                  details={"instrumentId": reference})
            weight_total += checked
        for reason in row.get("reasonCodes") or []:
            try:
                ReasonCode(reason)
            except ValueError as error:
                raise DomainError(code="invalid_payload", message="the payload carries an unknown reason code",
                                  details={"reason": reason}) from error
    validate_combination(payload)
    if budget_rule and budget_rule.get("kind") == "long_only_equal":
        # The budget speaks only to decision + decided with the original strategy's real target rows. A watch list
        # carries ranks and scores, never invented positions or cash; no_event, skipped, empty and simulation days
        # are not position publications and are never blocked by the equal-weight rule.
        if Channel(payload["channel"]) is Channel.DECISION and Outcome(payload["outcome"]) is Outcome.DECIDED:
            cash = payload.get("targetCashWeight")
            if not targets:
                # An explicit original-strategy liquidation follows its own rule: full cash, no position weights.
                if cash is None or isinstance(cash, bool) or not isinstance(cash, (int, float)) \
                        or not math.isfinite(cash) or abs(float(cash) - 1.0) > WEIGHT_TOLERANCE:
                    raise DomainError(code="weight_budget_mismatch",
                                      message="an explicit liquidation carries full cash",
                                      details={"cashWeight": cash})
            else:
                expected_each, expected_cash = budget_rule["weightEach"], budget_rule["cashWeight"]
                if cash is None or isinstance(cash, bool) or not isinstance(cash, (int, float)) \
                        or not math.isfinite(cash):
                    raise DomainError(code="weight_budget_mismatch",
                                      message="a long-only-equal budget needs the payload's real cash weight")
                cash = float(cash)
                for row in targets:
                    if row.get("direction") == "short" and row.get("weight") is not None and row["weight"] > 0:
                        raise DomainError(code="weight_budget_mismatch",
                                          message="a long-only budget carries no short positions",
                                          details={"instrumentId": row["instrumentId"]})
                positive = [row for row in targets if row.get("weight") is not None and row["weight"] > 0]
                for row in positive:
                    if abs(row["weight"] - expected_each) > WEIGHT_TOLERANCE:
                        raise DomainError(code="weight_budget_mismatch",
                                          message="positive weights must equal the configured weight each",
                                          details={"instrumentId": row["instrumentId"]})
                if abs(cash - float(expected_cash)) > WEIGHT_TOLERANCE:
                    raise DomainError(code="weight_budget_mismatch",
                                      message="the payload's real cash weight must equal the configured cash weight",
                                      details={"cashWeight": cash, "configured": expected_cash})
                if abs(weight_total + cash - 1.0) > WEIGHT_TOLERANCE:
                    raise DomainError(code="weight_budget_mismatch",
                                      message="positive weights plus cash must add up to 1",
                                      details={"weightsTotal": weight_total, "cashWeight": cash})


# ── outcome classification and comparison (G10 subset) ─────────────────────────────────────────────────────────────

def classify_decision(attempts: list[dict]) -> dict:
    """From one native run's pre-match acceptance events, the decision view's outcome. A rebalanced event is
    ``decided`` even when its target is all cash: an explicit liquidation is a decision, not an empty set. Skipped
    attempts never decide, and an empty attempt list is ``no_event``, not a liquidation."""
    if not attempts:
        return {"outcome": Outcome.NO_EVENT, "decisionAt": None, "decisionId": None, "explicitCash": False}
    moments = [attempt["tsMs"] for attempt in attempts]
    if len(moments) != len(set(moments)):
        raise DomainError(code="duplicate_event", message="two attempts share one timestamp")
    accepted = [attempt for attempt in attempts if attempt.get("state") == "rebalanced"]
    if accepted:
        last = max(accepted, key=lambda attempt: attempt["tsMs"])
        return {"outcome": Outcome.DECIDED, "decisionAt": last["tsMs"], "decisionId": last.get("decisionId"),
                "explicitCash": last.get("cashWeight") == 1.0}
    skipped = max(attempts, key=lambda attempt: attempt["tsMs"])
    return {"outcome": Outcome.SKIPPED, "decisionAt": None, "decisionId": None,
            "reason": skipped.get("reason"), "explicitCash": False}


# Trusted suspension evidence sources: Baostock's daily ``tradestatus == "0"`` rows persisted by Market and exposed
# through the readonly ``market.read_research(data="suspensions")`` action. Missing rows without this explicit
# evidence remain ``unknown_missing``; the structural checks below stay enforced.
SUSPENSION_EVIDENCE_SOURCES: frozenset[str] = frozenset({"baostock"})


def _suspension_evidence_is_trusted(evidence: dict) -> bool:
    """Suspension evidence must name a registered trusted source, cover an explicit date span and carry a receipt."""
    detail = evidence.get("evidence")
    if not isinstance(detail, dict):
        return False
    if detail.get("source") not in SUSPENSION_EVIDENCE_SOURCES:
        return False
    if not detail.get("from") or not detail.get("to") or not detail.get("receipt"):
        return False
    return True


def classify_coverage(evidence: dict | None) -> CoverageClass:
    """Coverage only from explicit, trusted, structured evidence. ``None`` (no rows, nothing proved) is
    ``unknown_missing``: a missing bar is not a suspension, a holiday is not a gap to fill, ST wording is not a
    status, and a bare ``{"jobId": …}`` is not a trusted suspension receipt."""
    if not evidence:
        return CoverageClass.UNKNOWN_MISSING
    if evidence.get("suspended") is True and _suspension_evidence_is_trusted(evidence):
        return CoverageClass.CONFIRMED_SUSPENDED
    status = evidence.get("status")
    if status == "invalid":
        return CoverageClass.INVALID
    if status == "not_applicable":
        return CoverageClass.NOT_APPLICABLE
    if status == "insufficient_history" or evidence.get("insufficientHistory") is True:
        return CoverageClass.INSUFFICIENT_HISTORY
    if status == "valid":
        return CoverageClass.VALID
    return CoverageClass.UNKNOWN_MISSING


COMPARISON_IDENTITY_KEYS = ("workspaceId", "bindingId", "bindingRevision", "market", "channel", "mode", "recipeId")


def diff_watch(previous: dict | None, current: dict) -> dict:
    """One watch list against the previous comparable snapshot: same workspace, binding revision, channel, recipe and
    mode. The rows come from the payload's ``targets`` — the same contract a published snapshot read back from the
    store carries. A failed or non-current day is refused as a comparison base, never read as an empty set."""
    if current.get("outcome") != Outcome.SELECTED.value or current.get("validity") != Validity.CURRENT.value:
        raise DomainError(code="not_comparable", message="only a current selected list can be a comparison endpoint")
    if previous is None:
        return {"first": True, "added": [], "removed": [], "retained": [], "rankChanges": {}}
    same = {key: value for key, value in previous.items() if key in COMPARISON_IDENTITY_KEYS}
    current_identity = {key: value for key, value in current.items() if key in COMPARISON_IDENTITY_KEYS}
    if same != current_identity:
        raise DomainError(code="comparison_mismatch",
                          message="comparisons stay within one binding revision, channel, recipe and mode")
    if previous.get("outcome") != Outcome.SELECTED.value or previous.get("validity") != Validity.CURRENT.value:
        raise DomainError(code="not_comparable", message="the previous snapshot is not a valid comparison base")
    before = {row["instrumentId"]: row["rank"] for row in previous["targets"]}
    after = {row["instrumentId"]: row["rank"] for row in current["targets"]}
    return {
        "first": False,
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "retained": sorted(before.keys() & after.keys()),
        "rankChanges": {name: before[name] - after[name] for name in before.keys() & after.keys()},
    }
