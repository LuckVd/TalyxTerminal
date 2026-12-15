"""Read-only insights: stock lookup accepts codes/names and dashboard suggests a safe replay date."""
from __future__ import annotations

from datetime import date

from modules.recommendation.backend.desk import Desk
from modules.recommendation.backend.desk import dashboard as desk_dashboard
from modules.recommendation.backend.desk_store import DeskStore, watch_config
from modules.recommendation.backend.domain import (
    Activation,
    Channel,
    Mode,
    Outcome,
    Publication,
    request_key,
)
from modules.recommendation.backend.insights import instrument_history
from modules.recommendation.backend.recipes import LOWVOL_DAILY_V1
from modules.recommendation.backend.store import Store
from tests.unit.recommendation_fakes import (
    WORKSPACE as WS,
)
from tests.unit.recommendation_fakes import (
    FakeClock,
    activating_a_binding,
    binding_config,
    validating_attempt,
)

TARGETS = [
    {"instrumentId": "vi2_supor000000000000000000000001", "symbol": "002032.SZ", "name": "苏泊尔",
     "rank": 1, "score": -2.0, "direction": "long", "reasonCodes": []},
    {"instrumentId": "vi2_maotai00000000000000000000002", "symbol": "600519.SH", "name": "贵州茅台",
     "rank": 2, "score": -1.8, "direction": "long", "reasonCodes": []},
]


def _publish_watch(store: Store, binding_id: str, day: date, targets: list[dict], *, mode: str = "replay") -> str:
    slot = store.ensure_slot(WS, binding_id, 1, "CN", day, Channel.WATCH, Mode(mode))
    key = request_key("slot", {"binding": binding_id, "day": day.isoformat(), "mode": mode})
    manifest_id, _ = store.save_manifest(WS, slot, key, {"inputs": [day.isoformat()]})
    attempt = validating_attempt(store, WS, slot, key)
    lease = store.acquire_lease(WS, slot, owner="worker-test", ttl_ms=10_000, explicit_validation=True)
    body = {
        "schemaVersion": 2,
        "bindingId": binding_id,
        "bindingRevision": 1,
        "market": "CN",
        "sessionDate": day.isoformat(),
        "channel": "watch",
        "mode": mode,
        "outcome": Outcome.SELECTED.value,
        "validity": "historical" if mode != "forward" else "current",
        "publication": Publication.RESEARCH_ONLY.value,
        "targets": targets,
        "events": [],
        "reasonCodes": [],
    }
    return store.publish_snapshot(WS, slot, lease.token, attempt, key, body, manifest_id=manifest_id,
                                  explicit_validation=True)


def _history(store: Store, query: str, day: str = "2026-12-10") -> dict:
    return instrument_history(store, WS, instrument_id=query, date_from=day, date_to=day,
                              market="CN", channel="watch", mode="replay")


def test_instrument_history_matches_internal_id_symbol_code_and_name(tmp_path):
    store = Store(tmp_path / "insights.sqlite3", now=FakeClock())
    store.migrate()
    config = binding_config(channels=frozenset({Channel.WATCH}))
    store.create_binding(WS, config)
    activating_a_binding(store, WS, config.binding_id, activation="enabled")
    _publish_watch(store, config.binding_id, date(2026, 12, 10), TARGETS)

    expected_iid = TARGETS[0]["instrumentId"]
    for query in (
        expected_iid,
        "002032.SZ",
        "002032.sz",
        "002032",
        "苏泊尔",
        "苏泊",
    ):
        result = _history(store, query)
        assert result["instrumentId"] == expected_iid, query
        day = result["days"][0]
        assert day["status"] == "selected" and day["votes"] == 1, (query, day)
        assert day["sources"][0]["recipeId"] is None  # plain synthetic watch payload

    # Exact name wins over substring when several names could match.
    by_name = _history(store, "贵州茅台")
    assert by_name["instrumentId"] == TARGETS[1]["instrumentId"]
    assert by_name["days"][0]["votes"] == 1

    # Unknown input stays a valid empty-calendar response, never an error.
    missing = _history(store, "不存在的股票")
    assert missing["days"][0]["status"] == "not_selected"
    assert missing["days"][0]["votes"] == 0 and missing["days"][0]["sources"] == []


def test_dashboard_suggested_replay_date_prefers_latest_watch_snapshot_and_falls_back_to_today(tmp_path):
    store = DeskStore(tmp_path / "desk-date.sqlite3", now=FakeClock())
    store.open_desk()
    desk = Desk(None, store)

    empty = desk_dashboard(desk, WS)
    assert empty["suggestedReplayDate"] == empty["today"]

    binding = watch_config(WS, LOWVOL_DAILY_V1).binding_id
    config = watch_config(WS, LOWVOL_DAILY_V1)
    store.create_binding(WS, config)
    store.record_revision_validation(WS, binding, 1, {"parity": "passed", "kind": "unit"})
    store.activate_revision(WS, binding, 1, expected_active_revision=None)
    store.set_activation(WS, binding, 1, Activation.ENABLED)
    _publish_watch(store, binding, date(2026, 12, 10), TARGETS)
    _publish_watch(store, binding, date(2026, 12, 11), TARGETS)

    after = desk_dashboard(desk, WS)
    assert after["suggestedReplayDate"] == "2026-12-11"
    # The probe is strictly read-only: no jobs or attempts are created by reading the dashboard.
    assert after["jobs"] == []
