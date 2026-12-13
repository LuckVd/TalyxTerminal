"""Provider contracts: the only doors to Quant, Market and the clock. M1 fixes the shapes; real generated-client
implementations arrive with M2, and tests use fakes that live in the tests directory.

M1.1: the generated module clients are async (``await QuantClient(ctx).read_run(...)``), so these ports are async
too — a synchronous protocol would not be implementable by the real SDK. The store behind a runner stays
synchronous and is called through ``asyncio.to_thread``; blocking database work never runs on the event loop.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol, runtime_checkable

from ..domain import AdapterKind, Channel


@dataclass(frozen=True)
class Capabilities:
    """What the frozen baseline actually supports, per channel, with the evidence each verdict rests on."""

    adapter_kind: AdapterKind
    channels: dict[str, str] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FrozenEvidence:
    """A baseline run as immutable facts: identity, digests and the pointers needed to re-read its native evidence."""

    run_id: str
    object_id: str
    source_digest: str
    params_digest: str
    settings_digest: str
    engine_identity: str
    signal_pins: tuple[dict, ...] = ()
    capabilities: Capabilities | None = None
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CoverageRow:
    instrument_id: str
    coverage_class: str
    evidence: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ReadinessReceipt:
    """One market-day readiness verdict: calendar proof, per-instrument coverage and every blocking reason."""

    market: str
    session_date: date
    calendar_evidence: str
    covered_until: str | None
    coverage: tuple[CoverageRow, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    task_receipts: tuple[dict, ...] = ()


@runtime_checkable
class QuantPort(Protocol):
    """Quant as recommendation may use it: only declared public actions, never user objects."""

    async def describe(self, source_run_id: str) -> FrozenEvidence: ...

    async def prepare(self, binding: dict, receipt: ReadinessReceipt, cutoff: str) -> dict: ...

    async def submit(self, manifest: dict, correlation_key: str) -> dict: ...

    async def lookup(self, correlation_key: str | None = None, job_ref: str | None = None) -> dict: ...

    async def evidence(self, run_id: str, kinds: list[str]) -> Any: ...


@runtime_checkable
class MarketPort(Protocol):
    """Market as recommendation may use it: read-only queries with fill disabled."""

    async def inspect(self, market: str, session_date: date, required_inputs: list[dict],
                      cutoff: str) -> ReadinessReceipt: ...


@runtime_checkable
class Clock(Protocol):
    """The server's trusted clock; the frontend never supplies time. ``now_ms`` is a pure wall-clock read;
    ``today`` answers from a trading calendar, which is an SDK call, so it is async."""

    def now_ms(self) -> int: ...

    async def today(self, market: str) -> date: ...


def channel_supported(capabilities: Capabilities, channel: Channel) -> bool:
    return capabilities.channels.get(channel.value) in {"verified", "supported"}


def adapter_identity(kind: AdapterKind, version: int) -> dict:
    """The adapter's semantic identity, part of every requestKey."""
    return {"kind": kind.value, "version": version}
