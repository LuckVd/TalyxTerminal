"""The ranked-targets history adapter (M2-B): one verified evidence pass becomes one replay history record per
accepted decision section.

The adapter is chosen by evidence type (``ranked_targets``), never by strategy number: everything it maps comes
from the run's own verified material — full ranking rows (never a paginated top summary), the positive targets the
ranking and the ledger agreed on, the explicit zero targets and cash as separate facts, and the simulation facts
kept apart from the decision. It consumes only the extraction that ``evidence.consume_materials`` attached to a
*fully passed* verification (workspace ownership proven, complete expectations, every check green); it derives
nothing from orders, fills or positions, and it invents no ordering rule — the run's frozen order is recorded as
it was verified.

What M2-B is not: this adapter records *history* (``mode=replay``, ``validity=historical``). It never claims a
live signal, never notifies, never schedules, and never writes a forward pointer. The per-day forward ``extract``
of the ``Adapter`` protocol (adapters/__init__.py) arrives with the forward runner; the history adapter consumes a
whole verified run instead of one session.
"""
from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

from ..domain import (
    SCHEMA_VERSION,
    AdapterKind,
    Channel,
    Mode,
    Outcome,
    Publication,
    Validity,
)
from ..providers.evidence import ORDER_FACT_KEYS

REASON_CODE_RANKED = "ranked_lowest_published_score"  # the frozen contract's own target reason, kept verbatim


class RankedHistoryAdapter:
    """The ranked-targets adapter, version 1: generic over any verified run of this evidence type."""

    kind = AdapterKind.RANKED_TARGETS
    version = 1

    def session_date(self, section: dict, timezone: str) -> date:
        """The section's exchange-local trading day (the decision instant is 15:00 in the market zone)."""
        return datetime_of_ms(section["decisionAtMs"], timezone).date()

    def payload(self, section: dict, channel: Channel, *, identity: dict) -> dict:
        """The store payload for one section and one channel. ``identity`` carries the binding facts
        (bindingId/bindingRevision/market/sourceRunId/adapterVersion/observedAt). Ranking, decision and simulation
        stay separate: the decision payload carries the full ranking plus the agreed positive targets and cash;
        the simulation payload carries the ledger's own order events — never a derivation of targets."""
        base = {
            "schemaVersion": SCHEMA_VERSION,
            "bindingId": identity["bindingId"],
            "bindingRevision": identity["bindingRevision"],
            "market": identity["market"],
            "sessionDate": self.session_date(section, identity["timezone"]).isoformat(),
            "mode": Mode.REPLAY.value,
            "validity": Validity.HISTORICAL.value,
            "publication": Publication.RESEARCH_ONLY.value,
            "decisionId": section["decisionId"],
            "decisionAt": section["decisionAt"],
            "sourceRunId": identity["sourceRunId"],
            "reasonCodes": [],
            "replay": {"sourceRunId": identity["sourceRunId"], "decisionAtNs": section["decisionAtNs"],
                       "adapter": {"kind": self.kind.value, "version": identity["adapterVersion"]}},
            "observedAt": identity["observedAt"],
        }
        if channel is Channel.DECISION:
            return {**base,
                    "channel": Channel.DECISION.value,
                    "outcome": Outcome.DECIDED.value,
                    "targets": [{"instrumentId": target["instrumentId"], "rank": target["rank"],
                                 "score": target["signalValue"], "weight": target["targetWeight"],
                                 "direction": "long", "reasonCodes": []}
                                for target in section["targets"]],
                    "targetCashWeight": section["targetCashWeight"],
                    "cashSource": section.get("cashSource"),
                    "explicitZeroTargetSymbols": section["explicitZeroTargetSymbols"],
                    "coverage": section["coverage"],
                    "ranking": [{"instrumentId": row["instrumentId"], "nativeInstrument": row["nativeInstrument"],
                                 "symbol": row["symbol"], "rank": row["rank"], "score": row["score"],
                                 "weight": row["weight"], "selected": row["selected"]}
                                for row in section["ranking"]],
                    "events": [{"eventKey": section["decisionId"], "kind": "decision",
                                "tsMs": section["decisionAtMs"],
                                "payload": {"state": "rebalanced", "version": section["decisionVersion"]}}]}
        if channel is Channel.SIMULATION:
            simulation = section["simulation"]
            return {**base,
                    "channel": Channel.SIMULATION.value,
                    "outcome": Outcome.UPDATED.value,
                    "simulation": {"ordersCount": simulation["ordersCount"],
                                   "orderStatusCounts": simulation["orderStatusCounts"],
                                   "orders": simulation.get("orders") or [],
                                   "unfilled": simulation["unfilled"],
                                   "actualWeights": simulation.get("actualWeights") or {},
                                   "executionTimes": simulation.get("executionTimes")
                                   or {"orderAt": "unknown", "fillAt": "unknown",
                                       "evidence": "ledger_row_instant_only"},
                                   "explicitZeroTargetSymbols": section["explicitZeroTargetSymbols"]},
                    "events": [{"eventKey": f"{section['decisionId']}-order-{index}", "kind": "order",
                                "tsMs": section["decisionAtMs"],
                                "payload": {**{key: order[key] for key in ORDER_FACT_KEYS
                                               if key in order},
                                            "orderAt": None, "orderAtKnown": False,
                                            "timeAnchor": "ledger_row_instant"}}
                               for index, order in enumerate(simulation.get("orders") or [])]}
        raise ValueError(f"the ranked adapter carries no {channel} channel")


def datetime_of_ms(milliseconds: int, timezone: str):
    from datetime import datetime

    return datetime.fromtimestamp(int(milliseconds) / 1000, tz=ZoneInfo(timezone))


def sections_of(extraction: dict | None) -> list[dict]:
    """The accepted sections of a passed extraction, in decision order (a convenience for callers that already
    hold the extraction)."""
    if not extraction:
        return []
    return list(extraction.get("sections") or [])


def identity_of(config, revision: int, *, source_run_id: str, timezone: str, observed_at: str) -> dict:
    """The binding identity block the payload builders need (kept apart from business rows)."""
    return {"bindingId": config.binding_id, "bindingRevision": revision, "market": config.market,
            "sourceRunId": source_run_id, "adapterVersion": config.adapter_version, "timezone": timezone,
            "observedAt": observed_at}
