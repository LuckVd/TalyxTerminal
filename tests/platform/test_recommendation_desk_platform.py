"""The real module behind the panel: its routes, its queue and its scheduler, on the test Market."""
from __future__ import annotations

import os

import httpx

from tests.platform.harness import REPO, prepare, run, running, until
from tests.platform.test_recommendation_m2a import sanitize_proxy_env


def test_dashboard_run_replay_and_gates(tmp_path, monkeypatch):
    """The real Market fixture and the real recommendation module (linked into the test root); Quant is not
    needed for a replay and is not started."""
    sanitize_proxy_env()
    root = prepare(tmp_path / "modules", ("market",))
    link = root / "recommendation"
    link.symlink_to(REPO / "modules" / "recommendation", target_is_directory=True)

    async def scenario():
        async with running(tmp_path, official_root=root, only={"market", "recommendation"},
                           wait=("market", "recommendation")) as platform:
            workspace = await platform.workspace("desk")
            routes = platform.process("recommendation").ready_info["routes"]
            async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
                async def call(method, path, body=None, ws=workspace):
                    return await client.request(method, f"http://127.0.0.1:{routes['port']}{path}", json=body,
                                                headers={"x-talyx-route-secret": routes["secret"],
                                                         "x-talyx-workspace": ws})

                first = await call("GET", "/dashboard")
                assert first.status_code == 200, first.text
                data = first.json()
                recipe = next(r for r in data["recipes"] if r["recipeId"] == "lowvol-daily-v1")
                assert recipe["bindingId"] and data["bindings"] == [] and data["jobs"] == []
                assert data["continuous"]["status"] == "blocked" and data["notifications"] is False
                assert "payload" not in first.text

                # A live run before any successful replay is refused; the queue stays empty.
                refused = await call("POST", "/runs", {"recipeId": "lowvol-daily-v1", "mode": "forward",
                                                       "requestId": "r0"})
                assert refused.status_code == 409 and refused.json()["error"]["code"] == "revision_unverified"
                refused = await call("POST", f"/bindings/{recipe['bindingId']}/enable", {"revision": 1})
                assert refused.status_code == 409 and refused.json()["error"]["code"] == "revision_unverified"
                stranger = await call("GET", "/dashboard", ws="")
                assert stranger.status_code == 400 and stranger.json()["error"]["code"] == "workspace_required"

                # A historical replay runs against the test Market, which has neither research data nor a CSI 500:
                # the job ends without a snapshot and without a traceback or a machine path in its result.
                started = await call("POST", "/runs", {"recipeId": "lowvol-daily-v1", "mode": "replay",
                                                       "sessionDate": "2026-06-10", "requestId": "r1"})
                assert started.status_code == 200, started.text
                job = started.json()
                assert job["state"] == "queued" and job["bindingId"] == recipe["bindingId"] and job["cancellable"]
                again = await call("POST", "/runs", {"recipeId": "lowvol-daily-v1", "mode": "replay",
                                                     "sessionDate": "2026-06-10", "requestId": "r1"})
                assert again.json()["id"] == job["id"]
                # The runner wakes at once: a second job for the same binding is refused while the first runs
                # (job_busy) and accepted once it has ended — either order is correct.
                other = await call("POST", "/runs", {"recipeId": "lowvol-daily-v1", "mode": "replay",
                                                     "sessionDate": "2026-06-10", "requestId": "r2"})
                assert other.status_code in {200, 409}
                if other.status_code == 409:
                    assert other.json()["error"]["code"] == "job_busy"
                ids = {job["id"]} | ({other.json()["id"]} if other.status_code == 200 else set())

                async def jobs():
                    return (await call("GET", "/dashboard")).json()["jobs"]
                rows = await until(jobs, lambda rows: {r["id"] for r in rows} >= ids and all(
                    r["state"] in {"blocked", "failed", "succeeded"} for r in rows if r["id"] in ids), seconds=180)
                done = next(r for r in rows if r["id"] == job["id"])
                assert done["state"] in {"blocked", "failed"}, done
                assert done["result"].get("blockingCodes") or done["result"].get("errorCode"), done
                assert done["finishedAtMs"] and not done["cancellable"] and "snapshotId" not in done["result"]
                assert "/opt/" not in str(done) and "Traceback" not in str(done)
                after = (await call("GET", "/dashboard")).json()
                assert after["bindings"][0]["bindingId"] == recipe["bindingId"] and not after["bindings"][0]["verified"]

                # A finished job takes no cancel (a cancel while reading is covered by the unit tests).
                queued = await call("POST", "/runs", {"recipeId": "lowvol-daily-v1", "mode": "replay",
                                                      "sessionDate": "2026-06-11", "requestId": "r3"})
                assert queued.status_code == 200
                third = await until(jobs, lambda rows: any(r["id"] == queued.json()["id"] and r["finishedAtMs"]
                                                           for r in rows), seconds=180)
                cancelled = await call("POST", f"/runs/{queued.json()['id']}/cancel", {})
                assert cancelled.status_code == 409 and cancelled.json()["error"]["code"] == "not_cancellable"
                assert all(r["state"] != "cancelled" for r in third)

                notices = await call("POST", "/notifications", {"enabled": True})
                assert notices.json() == {"notifications": True}
                snapshot = await call("GET", "/snapshots/none")
                assert snapshot.status_code == 404 and snapshot.json()["error"]["code"] == "not_found"
                resonance = await call("GET", "/resonance?sessionDate=2026-06-10")
                assert resonance.status_code == 200 and resonance.json()["market"] == "CN"
                history = await call("GET", "/instruments/vi2_x/history?dateFrom=2026-06-01&dateTo=2026-06-10")
                assert history.status_code == 200 and history.json()["days"]

    try:
        run(scenario())
    finally:
        os.unlink(link)
