"""End-to-end Quant Signal reuse in the daily recommendation framework.

GET /quant/signals → POST /recipes/from-quant → preview → replay validation → enable → forward
(with match scores, TopN, day-over-day changes and a tentative list/backfill target) → detect a newer
Quant version → POST /recipes/{id}/sync-quant upgrades the binding revision while preserving history.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime

from fastapi.testclient import TestClient

from modules.recommendation.backend import desk as desk_module
from modules.recommendation.backend.desk import Desk
from modules.recommendation.backend.desk_store import DeskStore
from modules.recommendation.backend.domain import Activation
from tests.unit.recommendation_fakes import WORKSPACE, FakeClock
from tests.unit.test_recommendation_forward import (
    _calendar_sessions_for,
    _FakeForwardSource,
    _trading_days,
)

N = 120
DAYS = _trading_days(date(2026, 10, 1), 40)
DAY1 = DAYS[35]
DAY2 = DAYS[36]
SESSIONS = _calendar_sessions_for(DAYS)


def _rows(day_iso: str, *, version: int, missing_last: bool = False) -> list[dict]:
    rows = []
    for i in range(N):
        score = float(N - i)
        if day_iso == DAY2:
            if i == 0:
                score = N - 1 - 0.5
            elif i == 1:
                score = N - 1 + 0.5
            elif i == 5:
                score = float(N + 10)  # enters the top five, pushing #4 out
        if missing_last and i == N - 1:
            rows.append({
                "instrumentId": f"CN:{i:06d}", "symbol": f"{i:06d}.SH", "name": f"Stock {i}",
                "rawScore": None, "score": None, "eligible": False,
                "exclusionCode": "missing_bar_on_session", "exclusionReason": "No local bar.",
            })
            continue
        rows.append({
            "instrumentId": f"CN:{i:06d}", "symbol": f"{i:06d}.SH", "name": f"Stock {i}",
            "rawScore": score * 0.123, "score": score, "eligible": True,
            "exclusionCode": None, "exclusionReason": None,
        })
    return rows


class _FakeQuantProvider:
    def __init__(self):
        self.version = 1
        self.project_digest = "a" * 64
        self.settings = {
            "mode": "formula", "formula": "CSRank($close / Ref($close, 20) - 1)",
            "data": {"index": {"symbol": "000905.SH"}},
            "run": {"filters": {"halted": True, "newListingDays": 60}},
            "params": {},
        }
        self.score_calls: list[tuple[str, str | None]] = []

    async def read_signal(self, object_id: str) -> dict:
        return {
            "objectId": object_id, "name": "Quant Momentum", "kind": "signal", "mode": "formula",
            "version": self.version, "projectDigest": self.project_digest,
            "settings": self.settings, "formula": self.settings["formula"], "codeSource": None,
            "entry": "signal.py", "settingsDigest": "b" * 64, "universeKind": "index",
            "indexSymbol": "000905.SH", "symbols": [], "universe": "000905.SH",
            "market": "CN", "calendarId": "XSHG", "timezone": "Asia/Shanghai",
        }

    async def list_signals(self, bound_recipes=None) -> list[dict]:
        bound = next((r for r in (bound_recipes or []) if r.quant_object_id == "sig_momentum"), None)
        return [{
            "objectId": "sig_momentum", "name": "Quant Momentum", "mode": "formula",
            "version": self.version, "projectDigest": self.project_digest,
            "universe": "000905.SH", "calendarId": "XSHG", "timezone": "Asia/Shanghai",
            "boundRecipeId": bound.recipe_id if bound else None,
            "hasUpdate": bool(bound and (bound.quant_version != self.version
                                         or bound.quant_project_digest != self.project_digest)),
        }]

    async def score(self, recipe, session_date: date) -> dict:
        day_iso = session_date.isoformat()
        self.score_calls.append((day_iso, recipe.quant_project_digest))
        missing = day_iso == DAY2
        rows = _rows(day_iso, version=recipe.quant_version, missing_last=missing)
        scored = sum(1 for row in rows if row["eligible"])
        missing_stocks = [{
            "instrumentId": f"CN:{N - 1:06d}", "symbol": f"{N - 1:06d}.SH", "name": f"Stock {N - 1}",
            "fields": ["bars"], "reasons": [{"code": "missing_bar_on_session", "field": "bars"}],
            "coverageClass": "unknown_missing",
        }] if missing else []
        return {
            "objectId": "sig_momentum", "name": "Quant Momentum", "mode": "formula",
            "version": recipe.quant_version, "projectDigest": recipe.quant_project_digest,
            "settingsDigest": recipe.quant_settings_digest or "b" * 64,
            "sessionDate": day_iso, "dataCutoffAt": f"{day_iso}T15:00:00+08:00",
            "calendarId": "XSHG", "timezone": "Asia/Shanghai", "universe": "000905.SH",
            "universeCount": N, "scoredCount": scored, "excludedCount": N - scored,
            "rows": rows, "missingStocks": missing_stocks,
            "inputDigest": f"input-{day_iso}-v{recipe.quant_version}-{recipe.quant_project_digest[:6]}",
        }


def _client(monkeypatch, tmp_path):
    clock = FakeClock(int(datetime.fromtimestamp(
        datetime.fromisoformat(DAY2 + "T10:00:00+08:00").timestamp(), tz=UTC).timestamp() * 1000))
    store = DeskStore(tmp_path / "desk.sqlite3", now=clock)
    store.open_desk()
    provider = _FakeQuantProvider()
    source = _FakeForwardSource(sessions=SESSIONS, downloads=[])
    desk = Desk(None, store)
    desk.source = lambda ws: source  # type: ignore[assignment]
    desk.quant_provider = lambda ws: provider  # type: ignore[assignment]
    app = desk_module.routes(desk)
    return TestClient(app), store, desk, provider, {"x-talyx-workspace": WORKSPACE}


def _run_job(store: DeskStore, desk: Desk) -> dict:
    claimed = store.claim()
    assert claimed is not None
    asyncio.run(desk.execute(*claimed))
    return store.job(WORKSPACE, claimed[1]["id"])


def test_quant_signal_bind_preview_replay_forward_tentative_sync(tmp_path):
    client, store, desk, provider, headers = _client(None, tmp_path)
    try:
        listed = client.get("/quant/signals", headers=headers)
        assert listed.status_code == 200, listed.text
        items = listed.json()["items"]
        assert [(i["objectId"], i["mode"], i["version"], i["hasUpdate"]) for i in items] == [
            ("sig_momentum", "formula", 1, False),
        ]

        created = client.post("/recipes/from-quant", headers=headers, json={
            "quantObjectId": "sig_momentum", "name": "我的 Quant 动量", "topN": 5, "direction": "desc",
        })
        assert created.status_code == 200, created.text
        recipe = created.json()
        rid = recipe["recipeId"]
        binding = recipe["bindingId"]
        assert recipe["sourceKind"] == "quant_signal"
        assert recipe["ranking"]["topN"] == 5 and recipe["ranking"]["direction"] == "desc"
        assert recipe["quant"]["objectId"] == "sig_momentum"
        assert recipe["quant"]["version"] == 1
        assert recipe["quant"]["frozenSpec"]["formula"] == "CSRank($close / Ref($close, 20) - 1)"
        assert recipe["bindingRevision"] == 1
        state = store.get_binding(WORKSPACE, binding)
        assert state["activation"] == Activation.DISABLED.value
        assert state["activeRevision"] is None

        preview = client.post("/recipes/preview", headers=headers, json={
            "quantObjectId": "sig_momentum", "name": "Preview", "topN": 5, "direction": "desc",
            "sessionDate": DAY1,
        })
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["status"] == "ready"
        payload = body["payload"]
        assert payload["recipeId"] == rid or payload["recipeId"].startswith("quant-")
        assert len(payload["targets"]) == 5
        assert payload["targets"][0]["matchScore"] == 100.0
        assert "Quant" in payload["targets"][0]["matchReason"]
        assert "原始分" in payload["targets"][0]["matchReason"]
        assert payload["targets"][0]["rawValue"] is not None
        expected_rank5 = round(100 * (N - 5) / (N - 1), 1)
        assert payload["targets"][4]["matchScore"] == expected_rank5

        # Replay trial verifies the revision and publishes history snapshot.
        replay = client.post("/runs", headers=headers, json={
            "recipeId": rid, "mode": "replay", "requestId": "req-replay", "sessionDate": DAY1,
        })
        assert replay.status_code == 200, replay.text
        job1 = _run_job(store, desk)
        assert job1["state"] == "succeeded", job1
        snap1 = store.get_snapshot(WORKSPACE, job1["result"]["snapshotId"])
        assert snap1["payload"]["sessionDate"] == DAY1
        assert [row["rank"] for row in snap1["payload"]["targets"]] == [1, 2, 3, 4, 5]
        assert snap1["payload"]["targets"][0]["instrumentId"] == f"CN:{0:06d}"
        assert snap1["payload"]["tentative"] is False

        enabled = client.post(f"/bindings/{binding}/enable", headers=headers, json={"revision": 1})
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["activation"] == Activation.ENABLED.value

        forward1 = client.post("/runs", headers=headers, json={
            "recipeId": rid, "mode": "forward", "requestId": "req-forward-1", "sessionDate": DAY1,
        })
        assert forward1.status_code == 200, forward1.text
        fjob1 = _run_job(store, desk)
        assert fjob1["state"] == "succeeded" and fjob1["result"]["tentative"] is False
        forward = client.post("/runs", headers=headers, json={
            "recipeId": rid, "mode": "forward", "requestId": "req-forward", "sessionDate": DAY2,
        })
        assert forward.status_code == 200, forward.text
        job2 = _run_job(store, desk)
        assert job2["state"] == "succeeded", job2
        result2 = job2["result"]
        assert result2["tentative"] is True
        assert result2["missingStocks"][0]["symbol"] == f"{N - 1:06d}.SH"
        snap2 = store.get_snapshot(WORKSPACE, result2["snapshotId"])
        payload2 = snap2["payload"]
        assert payload2["tentative"] is True and payload2["evidenceStatus"] == "tentative"
        assert payload2["sessionDate"] == DAY2
        assert payload2["completeCount"] == N - 1 and payload2["missingLimit"] == 1
        # TopN changes: #5 enters, #4 leaves, #0/#1 swap ranks.
        targets2 = {row["instrumentId"]: row for row in payload2["targets"]}
        assert f"CN:{5:06d}" in targets2 and f"CN:{4:06d}" not in targets2
        assert targets2[f"CN:{5:06d}"]["previousRank"] == 6
        assert targets2[f"CN:{5:06d}"]["rankChange"] == 5
        assert targets2[f"CN:{0:06d}"]["rankChange"] == -2
        assert targets2[f"CN:{1:06d}"]["previousRank"] == 2
        assert payload2["diff"]["enteredCount"] == 1 and payload2["diff"]["exitedCount"] == 1
        assert all(row["matchScore"] is not None for row in payload2["targets"])
        assert payload2["nextBackfillAt"]
        backfill = store.get_backfill(WORKSPACE, binding, 1, DAY2)
        assert backfill is not None and backfill["state"] == "pending"
        assert backfill["missingStocks"][0]["symbol"] == f"{N - 1:06d}.SH"

        # Edit the Quant draft -> the bound strategy reports hasUpdate.
        provider.version = 2
        provider.project_digest = "c" * 64
        provider.settings = {**provider.settings, "formula": "CSRank($close)"}
        listed2 = client.get("/quant/signals", headers=headers)
        item = listed2.json()["items"][0]
        assert item["hasUpdate"] is True and item["boundRecipeId"] == rid
        dash = client.get("/dashboard", headers=headers)
        assert dash.status_code == 200
        dash_recipe = next(r for r in dash.json()["recipes"] if r["recipeId"] == rid)
        assert dash_recipe["hasUpdate"] is True and dash_recipe["sourceKind"] == "quant_signal"

        before_cfg = store.get_revision_config(WORKSPACE, binding, 1)
        snapshots_before = store.query_history(WORKSPACE, binding_id=binding, channel="watch")
        synced = client.post(f"/recipes/{rid}/sync-quant", headers=headers, json={})
        assert synced.status_code == 200, synced.text
        upgrade = synced.json()
        assert upgrade["bindingRevision"] == 2 and upgrade["previousRevision"] == 1
        assert upgrade["recipeVersion"] == "1.1.0"
        assert upgrade["quant"]["version"] == 2
        assert upgrade["quant"]["projectDigest"] == "c" * 64
        assert upgrade["quant"]["frozenSpec"]["formula"] == "CSRank($close)"
        after_cfg = store.get_revision_config(WORKSPACE, binding, 2)
        assert after_cfg["config"]["paramsDigest"] != before_cfg["config"]["paramsDigest"]
        assert store.get_revision_config(WORKSPACE, binding, 1)["config"]["paramsDigest"] == \
            before_cfg["config"]["paramsDigest"]
        assert after_cfg["verifiedAtMs"] is None
        state = store.get_binding(WORKSPACE, binding)
        assert state["currentRevision"] == 2 and state["activeRevision"] == 1
        # Old published history remains intact.
        assert [s["snapshotId"] for s in store.query_history(WORKSPACE, binding_id=binding, channel="watch")] == \
            [s["snapshotId"] for s in snapshots_before]
        listed3 = client.get("/quant/signals", headers=headers)
        assert listed3.json()["items"][0]["hasUpdate"] is False
    finally:
        store.close()
