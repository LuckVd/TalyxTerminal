"""Adapter contracts: how one native evidence shape becomes one output view. Adapters are chosen by evidence type
(``ranked_targets``, ``timing``, ``exposure``), never by strategy number. M1 defines the protocol; the real ranked
adapter arrives with M2, the derived daily recipe with M3, timing/exposure with M5."""
from __future__ import annotations

from datetime import date
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Adapter(Protocol):
    """One adapter extracts pre-match events and current state from native evidence, and observes a derived ranking."""

    def extract(self, evidence: Any, session: date, cutoff: str) -> list[dict]:
        """Pre-match events for the session, each with its native key, kind and timestamps."""
        ...

    def observe(self, derived_evidence: Any, session: date) -> list[dict]:
        """Ranked rows of a derived recipe's cross section (watch), with rank, score and no invented positions."""
        ...
