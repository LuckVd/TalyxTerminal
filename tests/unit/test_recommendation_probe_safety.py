"""M2-A.2 probe-level tests: the workspace-ownership proof over ``quant.list_runs``, and the diagnostic safety
boundary — with a fake generated client, no platform, no production anything.

The ownership proof is the minimal conservative source rule: only a completed run of the named object that the
caller's *own trusted workspace* produced is accepted, proven by paging the public ``list_runs`` action with
``scope="workspace"`` (never ``scope="all"``) to the last page. Every anomaly (non-terminating cursor, non-list
page, duplicated run, missing fields, a run that lives in another workspace) is a stable refusal, and a refusal
stops before ``read_run_materials`` — the fake client asserts that.
"""
from __future__ import annotations

import hashlib
import json

import pytest
from talyx_sdk import ContractError

from modules.recommendation.backend.entry import PROBE_MODES, _mode_of
from modules.recommendation.backend.providers.quant_probe import OwnershipRefused, QuantProbe
from tests.unit.recommendation_evidence_fixture import (
    OBJECT_ID,
    RUN_ID,
    build_synthetic_run,
    materials_manifest_v035,
)

OTHER_RUN = "run-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
TRUSTED = "ws-trusted-1"


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


def prove(probe: QuantProbe):
    return probe.prove_ownership(OBJECT_ID, RUN_ID)


class FakeQuantClient:
    """A generated-client stand-in: scripted ``list_runs`` pages and a materials reader that must never be
    reached after a failed ownership proof."""

    def __init__(self, pages: list[dict] | dict | None = None, *, error: Exception | None = None):
        self.pages = pages if isinstance(pages, list) else ([pages] if pages else [])
        self.error = error
        self.list_runs_calls: list[dict] = []
        self.materials_calls: list[str] = []
        self.library_calls: list[dict] = []
        self.materials: dict | None = None

    async def list_runs(self, payload: dict, *, workspace: str | None = None) -> dict:
        self.list_runs_calls.append(payload)
        if self.error is not None:
            raise self.error
        cursor = payload.get("cursor")
        for page in self.pages:
            if page.get("_cursor_in") == cursor:
                return {key: value for key, value in page.items() if not key.startswith("_")}
        return {"items": [], "nextCursor": None, "total": 0}

    async def read_run(self, payload: dict, *, workspace: str | None = None) -> dict:
        if payload.get("part") == "materials":
            self.materials_calls.append(payload.get("runId"))
            if self.materials is None:
                raise AssertionError("read_run(part='materials') must not be called in this scenario")
            if self.materials.get("part") == "materials" and "data" in self.materials:
                return self.materials
            return {"runId": payload.get("runId"), "part": "materials", "data": self.materials}
        return {"data": {}}

    async def read_run_table(self, payload: dict, *, workspace: str | None = None) -> dict:
        return {"columns": [], "total": 0, "nextCursor": None, "rows": []}

    async def read_library(self, payload: dict, *, workspace: str | None = None) -> dict:
        self.library_calls.append(payload)
        return {"item": {"name": payload.get("name")}, "selectedVersion": {"versionId": payload.get("versionId")}}

    async def read_library_values(self, payload: dict, *, workspace: str | None = None) -> dict:
        return {"meta": {}, "rows": []}


def run_row(run_id: str, *, workspace: str | None = None, state: str = "completed") -> dict:
    row = {"runId": run_id, "number": 1, "state": state, "runKind": "single"}
    if workspace is not None:
        row["workspaceId"] = workspace
    return row


def probe_with(client: FakeQuantClient) -> QuantProbe:
    probe = QuantProbe(None, workspace=TRUSTED)
    probe.client = client
    return probe


def test_ownership_is_proven_by_paging_the_own_workspace(tmp_path):
    fixture = build_synthetic_run(tmp_path / "quant", workspace_id=TRUSTED)
    client = FakeQuantClient([
        {"_cursor_in": None, "items": [run_row(OTHER_RUN)], "nextCursor": "1", "total": 2},
        {"_cursor_in": "1", "items": [run_row(RUN_ID)], "nextCursor": None, "total": 2},
    ])
    client.materials = materials_manifest_v035(fixture)
    probe = probe_with(client)
    ownership = asyncio_run(prove(probe))
    assert ownership["verified"] is True and ownership["pages"] == 2
    assert ownership["runWorkspaceId"] == TRUSTED
    for payload in client.list_runs_calls:
        assert payload["scope"] == "workspace" and payload["state"] == "completed"
        assert payload["objectId"] == OBJECT_ID
        assert "all" not in json.dumps(payload)
    # the verification then runs with the proof folded in: content passes, so the verdict may finally be "passed"
    report = asyncio_run(probe.verify(RUN_ID, expectations=fixture.expectations, object_id=OBJECT_ID))
    assert report["verdict"] == "passed"
    assert report["authorization"]["workspaceOwnership"]["verified"] is True
    assert report["authorization"]["useAuthorization"]["code"] == "use_authorization_not_claimed"


def test_materials_workspace_and_object_mismatch_refuses_even_after_list_runs(tmp_path):
    fixture = build_synthetic_run(tmp_path / "quant", workspace_id="ws-other")
    client = FakeQuantClient([{"_cursor_in": None, "items": [run_row(RUN_ID)], "nextCursor": None, "total": 1}])
    client.materials = materials_manifest_v035(fixture)
    probe = probe_with(client)
    with pytest.raises(OwnershipRefused) as refusal:
        asyncio_run(probe.verify(RUN_ID, expectations=fixture.expectations, object_id=OBJECT_ID))
    assert refusal.value.code == "source_workspace_mismatch"

    fixture_owned = build_synthetic_run(tmp_path / "quant2", workspace_id=TRUSTED)
    manifest = materials_manifest_v035(fixture_owned)
    manifest["data"]["objectId"] = "other-object-id"
    client.materials = manifest
    with pytest.raises(OwnershipRefused) as obj_refusal:
        asyncio_run(probe.verify(RUN_ID, expectations=fixture_owned.expectations, object_id=OBJECT_ID))
    assert obj_refusal.value.code == "run_object_mismatch"


def test_materials_handoff_file_ref_is_verified_and_read_without_path_leaks(tmp_path):
    fixture = build_synthetic_run(tmp_path / "quant", workspace_id=TRUSTED)
    manifest_data = materials_manifest_v035(fixture)["data"]
    handoff_file = tmp_path / "secret-handoff-materials.json"
    raw = json.dumps(manifest_data, ensure_ascii=False).encode("utf-8")
    handoff_file.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    client = FakeQuantClient([{"_cursor_in": None, "items": [run_row(RUN_ID)], "nextCursor": None, "total": 1}])
    client.materials = {"runId": RUN_ID, "part": "materials",
                        "data": {"file": {"path": str(handoff_file), "sha256": sha, "bytes": len(raw)}}}
    report = asyncio_run(probe_with(client).verify(RUN_ID, expectations=fixture.expectations, object_id=OBJECT_ID))
    assert report["verdict"] == "passed"
    assert str(tmp_path) not in json.dumps(report)

    # Tampered sha256 refuses cleanly with no OS path leaked.
    client.materials = {"runId": RUN_ID, "part": "materials",
                        "data": {"file": {"path": str(handoff_file), "sha256": "0" * 64, "bytes": len(raw)}}}
    with pytest.raises(ContractError) as exc:
        asyncio_run(probe_with(client).verify(RUN_ID, expectations=fixture.expectations, object_id=OBJECT_ID))
    assert exc.value.code == "conflict"
    assert str(tmp_path) not in str(exc.value)


def test_ownership_refuses_a_run_of_another_workspace_without_reading_materials():
    client = FakeQuantClient([{"_cursor_in": None, "items": [], "nextCursor": None, "total": 0}])
    probe = probe_with(client)
    with pytest.raises(OwnershipRefused) as refusal:
        asyncio_run(probe.verify(RUN_ID, object_id=OBJECT_ID))
    assert refusal.value.code in {"run_not_in_workspace", "source_workspace_mismatch"}
    assert client.materials_calls == []          # no material read on the refused path


def test_ownership_refuses_an_object_mismatch_or_absent_run():
    client = FakeQuantClient([{"_cursor_in": None, "items": [], "nextCursor": None, "total": 0}])
    probe = probe_with(client)
    ownership = asyncio_run(prove(probe))
    assert ownership["verified"] is False and ownership["code"] == "run_not_in_workspace"


def test_ownership_refuses_a_not_yet_completed_run():
    async def scripted(payload, *, workspace=None):
        if payload.get("state") == "completed":
            return {"items": [], "nextCursor": None, "total": 0}
        return {"items": [run_row(RUN_ID, state="running")], "nextCursor": None, "total": 1}

    client = FakeQuantClient()
    client.list_runs = scripted
    probe = probe_with(client)
    ownership = asyncio_run(prove(probe))
    assert ownership["code"] == "run_not_completed" and ownership["state"] == "running"


def test_ownership_refuses_pagination_anomalies(monkeypatch):
    client = FakeQuantClient([{"_cursor_in": None, "items": [run_row(RUN_ID)], "nextCursor": "1", "total": 1},
                              {"_cursor_in": "1", "items": [run_row(RUN_ID)], "nextCursor": "1", "total": 1}])
    ownership = asyncio_run(prove(probe_with(client)))
    assert ownership["code"] == "list_runs_page_limit_exceeded"

    client = FakeQuantClient([{"_cursor_in": None, "items": [], "nextCursor": 5, "total": 0}])
    ownership = asyncio_run(prove(probe_with(client)))
    assert ownership["code"] == "list_runs_pagination_invalid"

    client = FakeQuantClient([{"_cursor_in": None, "items": "not-a-list", "nextCursor": None, "total": 0}])
    ownership = asyncio_run(prove(probe_with(client)))
    assert ownership["code"] == "list_runs_pagination_invalid"

    client = FakeQuantClient([{"_cursor_in": None, "items": [run_row(RUN_ID), run_row(RUN_ID)],
                               "nextCursor": None, "total": 2}])
    ownership = asyncio_run(prove(probe_with(client)))
    assert ownership["code"] == "list_runs_duplicate_run"


def test_ownership_refuses_a_row_with_missing_fields():
    client = FakeQuantClient([{"_cursor_in": None, "items": [{"runId": RUN_ID, "state": "completed"}],
                               "nextCursor": None, "total": 1}])
    ownership = asyncio_run(prove(probe_with(client)))
    assert ownership["code"] == "list_runs_field_missing"


def test_ownership_maps_a_contract_error_to_a_stable_code():
    client = FakeQuantClient(error=ContractError("not_found", "object 2a2a… does not exist"))
    ownership = asyncio_run(prove(probe_with(client)))
    assert ownership["code"] == "list_runs_query_failed" and ownership["query"] == "not_found"


def test_probe_error_answers_carry_no_exception_text_or_paths():
    import asyncio

    async def failing(*args, **kwargs):
        raise RuntimeError("boom at C:\\secret\\path\\x.parquet")

    probe = probe_with(FakeQuantClient())
    probe.client.read_run = failing
    extras = asyncio.run(probe._extras(RUN_ID, "ver-x"))
    assert extras["frozenCode"] == {"error": "RuntimeError"}
    assert "secret" not in json.dumps(extras)
    probe.client.read_run_table = failing
    extras = asyncio.run(probe._extras(RUN_ID, "ver-x"))
    assert extras["tableFileChannel"] == {"ok": False, "error": "RuntimeError"}
    assert "secret" not in json.dumps(extras)          # the old code echoed str(error) and details here


def test_materials_data_pointers_are_never_echoed():
    import asyncio

    client = FakeQuantClient()
    probe = probe_with(client)
    client.materials = {"objectKind": "strategy", "runId": RUN_ID, "state": "completed",
                        "barsPath": "/home/user/data/store/modules/quant/runs/x/bars.parquet",
                        "infoPath": "/home/user/data/store/modules/quant/runs/x/info.json",
                        "runDirectory": "/home/user/data/store/modules/quant/runs/x",
                        "files": []}
    answer = asyncio.run(probe.evidence(RUN_ID, library_version="ver-abc"))
    assert answer["materials"]["data"] == {"keys": ["barsPath", "infoPath"]}
    assert "/home" not in json.dumps(answer["materials"])
    assert client.library_calls == [{"versionId": "ver-abc"}]
    client.materials = {"objectKind": "strategy", "runId": RUN_ID, "state": "completed", "files": []}
    assert asyncio.run(probe.evidence(RUN_ID))["materials"]["data"] is None


def test_the_mode_whitelist_refuses_unknown_modes():
    assert PROBE_MODES == ("evidence", "verify")
    assert _mode_of("verify", None) == ("verify", None)
    assert _mode_of("evidence", None) == ("evidence", None)
    assert _mode_of(None, {"decisions": 2}) == ("verify", None)      # expectations imply verify
    assert _mode_of(None, None) == ("evidence", None)
    mode, problem = _mode_of("replay", None)
    assert mode == "evidence" and problem == "invalid_mode"
    mode, problem = _mode_of({"verify": True}, None)
    assert problem == "invalid_mode"
