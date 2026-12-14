"""M2-A.2: the recommendation module consumes its evidence from the references the public contract returned —
proven on the real multi-process platform over a fully synthetic, isolated seed — and proves the run's *workspace
ownership* through the public ``quant.list_runs`` action before reading materials (problem F).

What changed in M2-A.1: this test no longer touches production at all. No production SQLite is opened, no
production run directory is copied, no production path is joined — the earlier rounds did that, and their
archived evidence (``docs/strategy-recommendation-m2a-report.md`` and ``output/recommendation-m2a/``) stays
untouched. The isolated Quant data directory is seeded with a synthetic #8-shaped run
(``tests/unit/recommendation_evidence_fixture``), the real Market + Quant + Recommendation modules each run in
their own process, and the Recommendation module reads the run through the generated public client only. The
verification happens *inside the recommendation module*, over exactly the references ``read_run_materials``
returned — the test never re-joins the seeded directory to "check" the answers, so the H scenario (a file on
disk but not returned) cannot be masked.

What changed in M2-A.2: the seeded run record now belongs to the workspace the test opens, so the ownership rule
— *only a completed run of the named object that the caller's own trusted workspace produced* — can be exercised
in both directions on a real platform: the owning workspace proves ownership (and, with content checks passing,
the verdict is finally ``passed``); the other workspace is refused at the ownership stage with no material read
at all. The same ``list_runs`` query is also answered through the *user caller* and must agree with the module
caller (recorded, not assumed). The probe's ``mode`` is whitelisted (an unknown mode answers ``invalid_mode``),
and the route stays unregistered without the diagnostic flag (problem H/G).

The real #8 golden chain is **not** re-claimed here: without an approved real evidence channel it stays
unverified (the consumer's registered ``pilot8`` baseline refuses this synthetic run, which the test asserts).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path

from tests.platform.harness import route, run, running, write_contract
from tests.unit.recommendation_evidence_fixture import (
    FORMER_CODE,
    OBJECT_ID,
    RUN_ID,
    WEIGHT_EACH,
    build_synthetic_run,
)

REPO = Path(__file__).resolve().parents[2]
PROBE_FLAG = "TALYX_RECOMMENDATION_PROBE"


def sanitize_proxy_env() -> None:
    """This machine's ``no_proxy`` carries ``[::1]``, which httpx cannot parse (the environment artifact the M1.2
    full-suite runs already documented). Dropping that one entry keeps localhost direct and unblocks the test's
    HTTP client; module-to-module calls themselves go over the platform's pipes, not HTTP. The change is made in
    this test process only and restored afterwards, so no other test inherits it."""
    saved = {name: os.environ.get(name) for name in ("no_proxy", "NO_PROXY")}
    for name, value in saved.items():
        if value and "[::1]" in value:
            os.environ[name] = ",".join(part for part in value.split(",") if part != "[::1]")
    return saved


def restore_proxy_env(saved: dict) -> None:
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def seed_isolated_quant(data_dir: Path) -> dict:
    """The isolated seed, recorded for the archive: which synthetic records and files were placed, and nothing
    from production. The run directory was already generated in place by the fixture builder."""
    quant_dir = data_dir / "modules" / "quant"
    run_root = quant_dir / "runs" / RUN_ID
    fixture = json.loads((data_dir / "m2a1-fixture.json").read_text(encoding="utf-8"))

    records = sqlite3.connect(quant_dir / "work-records.sqlite3")
    records.execute("CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, content TEXT, PRIMARY KEY(kind, id))")
    records.execute("INSERT OR REPLACE INTO records VALUES ('qobject', ?, ?)",
                    (OBJECT_ID, json.dumps(fixture["objectRecord"], ensure_ascii=False)))
    records.execute("INSERT OR REPLACE INTO records VALUES ('qrun', ?, ?)",
                    (RUN_ID, json.dumps(fixture["runRecord"], ensure_ascii=False)))
    records.commit()
    records.close()

    manifest = {
        "kind": "synthetic-isolated-seed",
        "productionReads": 0,
        "productionCopies": 0,
        "runId": RUN_ID,
        "objectId": OBJECT_ID,
        "runDirectory": {"relative": f"runs/{RUN_ID}",
                         "files": sorted(str(path.relative_to(run_root)) for path in run_root.rglob("*")
                                         if path.is_file())},
        "recordsRows": ["qobject/" + OBJECT_ID, "qrun/" + RUN_ID],
    }
    (data_dir / "m2a1-seed-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                                      encoding="utf-8")
    return manifest


def _link_real_modules(root: Path) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    links = []
    for name in ("market", "quant", "recommendation"):
        link = root / name
        link.symlink_to(REPO / "modules" / name, target_is_directory=True)
        links.append(link)
    return links


def test_m2a2_the_module_proves_ownership_then_consumes_evidence(tmp_path):
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        os.environ[PROBE_FLAG] = "1"
        data_dir = tmp_path / "data"
        quant_dir = data_dir / "modules" / "quant"
        links = _link_real_modules(tmp_path / "modules")
        try:
            async with running(tmp_path, official_root=tmp_path / "modules",
                               wait=("market", "quant", "recommendation"), data_dir=data_dir) as platform:
                workspace = await platform.workspace()
                other = await platform.workspace("research")

                # the seeded run belongs to the workspace this test opened, so the ownership rule can be
                # exercised in both directions on the real platform
                fixture = build_synthetic_run(quant_dir, workspace_id=workspace)
                (data_dir / "m2a1-fixture.json").write_text(json.dumps(
                    {"objectRecord": fixture.object_record, "runRecord": fixture.run_record}, ensure_ascii=False),
                    encoding="utf-8")
                seed_isolated_quant(data_dir)

                # 1) the owning workspace proves ownership, then consumes: content passes → verdict "passed"
                answer = await route(platform, "recommendation", "POST", "/probe/quant", workspace,
                                     {"runId": RUN_ID, "objectId": OBJECT_ID, "mode": "verify",
                                      "expectations": fixture.expectations})

                # 2) another workspace is refused at the ownership stage — no material read at all
                other_answer = await route(platform, "recommendation", "POST", "/probe/quant", other,
                                           {"runId": RUN_ID, "objectId": OBJECT_ID, "mode": "verify",
                                            "expectations": fixture.expectations})

                # 3) the diagnostic path without an objectId stays available and stays capped at degraded —
                #    reading a run is not an authorization, and the answer says so
                diagnostic = await route(platform, "recommendation", "POST", "/probe/quant", workspace,
                                         {"runId": RUN_ID, "mode": "verify"})

                # 4) the user caller sees exactly what the module caller sees (recorded, not assumed)
                user_owned = await platform.call("quant.list_runs",
                                                 {"objectId": OBJECT_ID, "scope": "workspace",
                                                  "state": "completed"}, workspace=workspace)
                user_other = await platform.call("quant.list_runs",
                                                 {"objectId": OBJECT_ID, "scope": "workspace",
                                                  "state": "completed"}, workspace=other)

                # 5) an unknown mode is refused by the gate, never reinterpreted
                bad_mode = await route(platform, "recommendation", "POST", "/probe/quant", workspace,
                                       {"runId": RUN_ID, "mode": "replay"})

                # 6) the registered real baseline refuses to bless a different (synthetic) run
                pilot = await route(platform, "recommendation", "POST", "/probe/quant", workspace,
                                    {"runId": RUN_ID, "mode": "verify",
                                     "expectations": "pilot8-csi500-lowvol-monthly"})

                # 7) M2-A.3 problem 5: an inline dict that carries the registered name plus its own keys is an
                #    impersonation attempt — refused with a stable code, no verification answer at all
                impersonation = await route(platform, "recommendation", "POST", "/probe/quant", workspace,
                                            {"runId": RUN_ID, "objectId": OBJECT_ID, "mode": "verify",
                                             "expectations": {"name": "pilot8-csi500-lowvol-monthly",
                                                              "decisions": 2, "rankingRows": 40}})

                # 8) M2-A.3 problem 5: a name-only selection resolves to the registered set — and the registered
                #    set refuses this synthetic run on identity, reporting itself as the registered source
                named = await route(platform, "recommendation", "POST", "/probe/quant", workspace,
                                    {"runId": RUN_ID, "mode": "verify",
                                     "expectations": {"name": "pilot8-csi500-lowvol-monthly"}})
                return (answer, other_answer, diagnostic, user_owned, user_other, bad_mode, pilot, impersonation,
                        named, workspace, other)
        finally:
            os.environ.pop(PROBE_FLAG, None)
            restore_proxy_env(saved_proxy)
            for link in links:
                os.unlink(link)

    (answer, other_answer, diagnostic, user_owned, user_other, bad_mode, pilot, impersonation, named,
     workspace, other) = run(scenario())

    # ── the owning workspace: ownership proven, content verified, verdict "passed" ───────────────────────────────
    assert answer["workspace"] == workspace
    report = answer["verification"]
    assert report["runId"] == RUN_ID and report["state"] == "completed"
    failed = [entry for entry in report["checks"] if entry["status"] == "failed"]
    assert failed == [], failed
    assert report["verdict"] == "passed"   # content passed AND workspace ownership proven by list_runs
    ownership = report["authorization"]["workspaceOwnership"]
    assert ownership["verified"] is True and ownership["scope"] == "workspace"
    assert ownership["stateFilter"] == "completed" and ownership["runWorkspaceId"] == workspace
    assert report["authorization"]["useAuthorization"]["code"] == "use_authorization_not_claimed"
    assert report["expectations"] == "synthetic-smoke"

    gold = report["gold"]
    assert gold["decisions"] == 2 and gold["acceptedEvents"] == 2 and gold["rankingRows"] == 40
    assert gold["positiveTargets"] == 36 and gold["rankingSections"] == 2
    assert gold["firstDecision"].startswith("2019-01-11T07:00")
    assert gold["lastDecision"].startswith("2019-05-06T07:00")
    assert gold["membersAtExample"] == 20 and gold["rankedAtExample"] == 20
    assert gold["exampleOrders"] == 3 and gold["signalsRows"] == 46 and gold["signalLinkedRows"] == 40
    assert gold["memberIntervals"] == 24 and gold["exclusionsInline"] == 2

    returned, consumed = set(report["returnedReferences"]), set(report["consumedReferences"])
    assert len(returned) > 10                      # the run's frozen artifacts came back by reference
    assert consumed <= returned                    # only returned references were consumed
    assert "scratch/placeholder.json" not in consumed  # an unconsumed returned file stays unconsumed
    assert set(report["digests"]) == consumed
    assert report["digests"][next(iter(consumed))]
    assert str(tmp_path) not in json.dumps(report)     # no machine path in the answer

    # ── the other workspace: refused at ownership, nothing consumed ───────────────────────────────────────────────
    assert other_answer["workspace"] == other and other != workspace
    assert other_answer["error"]["code"] in {"run_not_in_workspace", "source_workspace_mismatch"}
    assert other_answer["error"]["stage"] == "ownership"
    assert "verification" not in other_answer and "returnedReferences" not in other_answer
    assert other_answer["ownership"]["verified"] is False
    assert other_answer["ownership"]["scope"] == "workspace"

    # ── the diagnostic path without objectId: degraded, authorization explicitly unproven ─────────────────────────
    assert diagnostic["workspace"] == workspace
    diagnostic_report = diagnostic["verification"]
    assert diagnostic_report["verdict"] == "degraded"
    assert diagnostic_report["authorization"]["workspaceOwnership"]["verified"] is False
    assert diagnostic_report["authorization"]["workspaceOwnership"]["code"] == "source_workspace_unproven"
    structural_failures = [entry for entry in diagnostic_report["checks"]
                           if entry["status"] == "failed"]
    assert structural_failures == []
    assert diagnostic_report["phases"]["content"]["notRun"] > 0   # no expectations → content checks not run

    # ── caller consistency: the user caller and the module caller see the same list_runs answer ──────────────────
    owned_ids = [row["runId"] for row in user_owned["items"]]
    other_ids = [row["runId"] for row in user_other["items"]]
    assert RUN_ID in owned_ids and owned_ids == [RUN_ID]          # owning workspace: exactly the seeded run
    assert other_ids == []                                        # other workspace: nothing
    assert user_owned["total"] == 1 and user_other["total"] == 0
    assert report["authorization"]["workspaceOwnership"]["pages"] >= 1

    # ── the gate: an unknown mode is refused before any call happens ──────────────────────────────────────────────
    assert bad_mode["error"]["code"] == "invalid_mode" and bad_mode["error"]["field"] == "mode"

    # ── the registered real baseline refuses the synthetic run ───────────────────────────────────────────────────
    assert pilot["verification"]["verdict"] == "rejected"
    assert any(entry.get("code") == "run_identity_mismatch" for entry in pilot["verification"]["checks"])
    assert pilot["workspace"] == workspace

    # ── M2-A.3 problem 5: impersonation refused; name-only binding behaves as the registered set ────────────────
    assert impersonation["workspace"] == workspace
    assert "verification" not in impersonation
    assert impersonation["error"]["code"] == "expectations_refused" and impersonation["error"]["stage"] == "probe"
    assert named["verification"]["verdict"] == "rejected"
    assert named["verification"]["expectations"] == "pilot8-csi500-lowvol-monthly"
    assert named["verification"]["expectationSet"]["source"] == "registered"
    assert named["verification"]["expectationSet"]["complete"] is True


def test_the_probe_route_is_not_registered_by_default(tmp_path):
    saved_proxy = sanitize_proxy_env()
    assert os.environ.get(PROBE_FLAG) != "1"

    async def scenario():
        links = _link_real_modules(tmp_path / "modules")
        try:
            async with running(tmp_path, official_root=tmp_path / "modules",
                               wait=("market", "quant", "recommendation")) as platform:
                await platform.workspace()
                routes = platform.process("recommendation").ready_info["routes"]
                import httpx
                async with httpx.AsyncClient(timeout=30) as client:
                    response = await client.post(f"http://127.0.0.1:{routes['port']}/probe/quant",
                                                 json={"runId": RUN_ID},
                                                 headers={"x-talyx-route-secret": routes["secret"],
                                                          "x-talyx-workspace": "workspace"})
                assert response.status_code == 404  # the gate is the registration itself
        finally:
            restore_proxy_env(saved_proxy)
            for link in links:
                os.unlink(link)

    run(scenario())


_M2B4_DRIVER_ENTRY = '''"""Isolated 3-process test driver for M2-B.4 formal QuantEvidenceSource + async recorder."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from talyx_sdk.declare import Model, Module
from talyx_sdk.process import Call, Context

from modules.recommendation.backend import history as history_module
from modules.recommendation.backend.domain import BindingConfig, DomainError
from modules.recommendation.backend.history import query_history
from modules.recommendation.backend.providers.evidence import GoldenExpectations
from modules.recommendation.backend.providers.run_source import QuantEvidenceSource
from modules.recommendation.backend.store import Store

module = Module("rec_m2b4_driver")
CTX: Context | None = None
STORE: Store | None = None


class Empty(Model):
    pass


class RecordInput(Model):
    bindingConfig: dict[str, Any]
    requestRunId: str
    expectations: dict[str, Any]


@module.on_start
async def start(ctx: Context) -> None:
    global CTX, STORE
    CTX = ctx
    directories = await ctx.platform.storage()
    candidate = Store(Path(directories["dataDir"]) / "recommendation.sqlite3")
    await asyncio.to_thread(candidate.migrate)
    STORE = candidate


def _slot_count(workspace: str) -> int:
    return int(STORE._conn().execute(
        "SELECT COUNT(*) AS n FROM day_slots WHERE workspace_id=?", (workspace,)
    ).fetchone()["n"])


def _inspect_workspace(workspace: str) -> dict[str, Any]:
    rows = query_history(STORE, workspace)
    explicit_zeros = []
    for row in rows:
        if row["channel"] == "decision":
            payload = STORE.get_snapshot(workspace, row["snapshotId"])["payload"]
            explicit_zeros.append(payload["explicitZeroTargetSymbols"])
    return {"historyCount": len(rows), "channels": sorted({row["channel"] for row in rows}),
            "slotCount": _slot_count(workspace), "explicitZeros": explicit_zeros}


@module.action(effects=["write"])
async def record_formal(input: RecordInput, call: Call) -> dict[str, Any]:
    """Run the formal QuantEvidenceSource + record_run_history_async inside a real ModuleProcess."""
    workspace = call.workspace_id
    config = BindingConfig.from_dict(input.bindingConfig)
    await asyncio.to_thread(STORE.create_binding, workspace, config)

    source = QuantEvidenceSource(CTX, workspace=workspace)
    materials_reads = 0
    real_read_run = source._probe.client.read_run

    async def counted_read_run(payload: dict, *, workspace: str | None = None):
        nonlocal materials_reads
        if payload.get("part") == "materials":
            materials_reads += 1
        return await real_read_run(payload, workspace=workspace)

    source._probe.client.read_run = counted_read_run
    record_async = getattr(history_module, "record_run_history_async", None)
    if record_async is None:
        return {"ok": False, "error": {"code": "record_run_history_async_missing"},
                "materialsReads": materials_reads}
    try:
        result = await asyncio.wait_for(
            record_async(STORE, workspace_id=workspace, binding_id=config.binding_id, revision=1,
                         source=source, expectations=GoldenExpectations.from_dict(input.expectations),
                         request_run_id=input.requestRunId),
            timeout=20.0,
        )
    except DomainError as refused:
        snapshot = await asyncio.to_thread(_inspect_workspace, workspace)
        return {"ok": False, "error": {"code": refused.code, "details": refused.details},
                "materialsReads": materials_reads, **snapshot}
    snapshot = await asyncio.to_thread(_inspect_workspace, workspace)
    return {"ok": True, "result": result, "materialsReads": materials_reads, **snapshot}


@module.action(effects=["read"])
async def inspect_history(input: Empty, call: Call) -> dict[str, Any]:
    """Inspect persisted history rows for the caller workspace."""
    return await asyncio.to_thread(_inspect_workspace, call.workspace_id)
'''


def _prepare_m2b4_driver(modules_root: Path) -> Path:
    driver_dir = modules_root / "rec_m2b4_driver"
    (driver_dir / "backend").mkdir(parents=True, exist_ok=True)
    (driver_dir / "__init__.py").write_text("", encoding="utf-8")
    (driver_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (driver_dir / "talyx.module.json").write_text(json.dumps({
        "manifestVersion": 5,
        "id": "rec_m2b4_driver",
        "name": "M2B4 Driver",
        "version": "0.1.0",
        "description": "Isolated platform test driver for QuantEvidenceSource and record_run_history_async.",
        "entries": {"backend": "backend.entry"},
        "requires": {"quant": {}, "market": {}},
    }), encoding="utf-8")
    (driver_dir / "backend" / "entry.py").write_text(_M2B4_DRIVER_ENTRY, encoding="utf-8")
    return driver_dir


def test_m2b4_formal_quant_source_and_async_recorder_on_three_process_platform(tmp_path):
    """M2-B.4 P0-2 isolated 3-process platform test (Market + Quant + real ModuleProcess driver running the formal
    ``QuantEvidenceSource`` + ``record_run_history_async`` + ``Store``):
    - owning workspace proves ownership via real ``quant.list_runs``, reads materials via real
      ``quant.read_run_materials``, consumes Parquet and writes the atomic SQLite batch off-loop (no
      ``RuntimeError``, no deadlock);
    - foreign workspace is refused at ownership before any ``read_run_materials`` call and writes zero rows."""
    saved_proxy = sanitize_proxy_env()

    async def scenario():
        data_dir = tmp_path / "data"
        quant_dir = data_dir / "modules" / "quant"
        modules_root = tmp_path / "modules"
        modules_root.mkdir(parents=True, exist_ok=True)
        links = []
        added_sys_path = False
        try:
            for name in ("market", "quant"):
                link = modules_root / name
                link.symlink_to(REPO / "modules" / name, target_is_directory=True)
                links.append(link)
            driver_dir = _prepare_m2b4_driver(modules_root)
            if str(modules_root) not in sys.path:
                sys.path.insert(0, str(modules_root))
                added_sys_path = True
            write_contract(driver_dir)

            async with running(tmp_path, official_root=modules_root,
                               wait=("market", "quant", "rec_m2b4_driver"), data_dir=data_dir) as platform:
                workspace = await platform.workspace()
                other = await platform.workspace("research")

                fixture = build_synthetic_run(quant_dir, workspace_id=workspace)
                (data_dir / "m2a1-fixture.json").write_text(json.dumps(
                    {"objectRecord": fixture.object_record, "runRecord": fixture.run_record}, ensure_ascii=False),
                    encoding="utf-8")
                seed_isolated_quant(data_dir)

                def binding_payload() -> dict:
                    return {
                        "bindingId": str(uuid.uuid4()),
                        "objectId": OBJECT_ID,
                        "baselineRunId": RUN_ID,
                        "sourceDigest": "d" * 64,
                        "paramsDigest": fixture.expectations["paramsDigest"],
                        "settingsDigest": "s" * 64,
                        "engineIdentity": "synthetic-engine-1",
                        "adapter": {"kind": "ranked_targets", "version": 1},
                        "signalPins": [],
                        "market": "CN",
                        "timezone": "Asia/Shanghai",
                        "channels": ["decision", "simulation"],
                        "rollingPolicy": None,
                        "budget": {"kind": "long_only_equal", "weightEach": WEIGHT_EACH, "cashWeight": 0.145},
                    }

                owner_answer = await platform.call(
                    "rec_m2b4_driver.record_formal",
                    {"bindingConfig": binding_payload(), "requestRunId": RUN_ID,
                     "expectations": fixture.expectations},
                    workspace=workspace,
                )
                other_answer = await platform.call(
                    "rec_m2b4_driver.record_formal",
                    {"bindingConfig": binding_payload(), "requestRunId": RUN_ID,
                     "expectations": fixture.expectations},
                    workspace=other,
                )
                owner_after = await platform.call("rec_m2b4_driver.inspect_history", {}, workspace=workspace)
                other_after = await platform.call("rec_m2b4_driver.inspect_history", {}, workspace=other)
                return owner_answer, other_answer, owner_after, other_after, workspace, other
        finally:
            restore_proxy_env(saved_proxy)
            for link in links:
                os.unlink(link)
            if added_sys_path and str(modules_root) in sys.path:
                sys.path.remove(str(modules_root))
            for loaded in [key for key in sys.modules
                           if key == "rec_m2b4_driver" or key.startswith("rec_m2b4_driver.")]:
                del sys.modules[loaded]

    owner_answer, other_answer, owner_after, other_after, workspace, other = run(scenario())

    assert workspace != other
    assert owner_answer["ok"] is True, owner_answer
    assert owner_answer["result"]["verdict"] == "passed"
    assert owner_answer["materialsReads"] == 1
    assert owner_answer["historyCount"] == 4
    assert owner_answer["slotCount"] == 4
    assert owner_answer["channels"] == ["decision", "simulation"]
    assert all(FORMER_CODE in zeros for zeros in owner_answer["explicitZeros"])

    assert other_answer["ok"] is False, other_answer
    assert other_answer["error"]["code"] == "evidence_not_verified"
    assert other_answer["error"]["details"]["stage"] == "ownership"
    assert other_answer["materialsReads"] == 0           # stopped before any read_run_materials call
    assert other_answer["historyCount"] == 0
    assert other_answer["slotCount"] == 0                # zero writes to SQLite

    assert owner_after["historyCount"] == 4 and owner_after["slotCount"] == 4
    assert other_after["historyCount"] == 0 and other_after["slotCount"] == 0
