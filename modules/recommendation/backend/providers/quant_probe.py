"""The M2-A read-only evidence probe: the recommendation module's real calls over Quant's generated public
client, reference-driven evidence consumption, and the workspace-ownership proof (M2-A.2).

Rules this probe keeps (v1 §2.2, §1.3-2; M2-A.1 problems E/H; M2-A.2 problems F/G): only declared public read
actions (``effects=read``) are called through the generated client ``modules/quant/public/python/client.py`` —
never MCP, never a private route, never a direct backend import; the only files it opens are the absolute paths
``quant.read_run(part="materials")`` returned for the run (its frozen artifacts, by reference), and it never joins Quant's
private directories or enumerates beyond those references. File and parquet access never runs on the event loop:
reference descriptions and the evidence consumer both go through ``asyncio.to_thread``. It ships metadata, small
samples and the verification report — never a whole table.

Workspace ownership (M2-A.2 problem F) is proven with the public ``quant.list_runs`` action, ``scope="workspace"``
(never ``scope="all"``), filtered to the named object and ``state="completed"``, following the real pagination to
the last page: only a completed run of the named object that the caller's *own trusted workspace* produced is
accepted, and materials are read only after that proof (and cross-checked against ``materials.workspaceId`` and
``materials.objectId`` when present). The proof establishes ownership — it is not an
authorization for any other use of the run, and the answer says so.

Diagnostic answers carry no traceback, no OS path, no internal exception detail and no credential (M2-A.2
problem G): every failure becomes a stable code; the run's convenience pointers (``materials.data``) are reduced
to the fact that they exist, never their path values.

M2-B replaces this probe with the real provider implementation; it exists so the channel, the ownership proof and
the consumption rules are verified end to end, and it is registered only when the isolated-diagnostic flag is set
(entry.py).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from modules.quant.public.python.client import QuantClient

from .evidence import consume_materials, expectations_of, normalize_run_materials

_TABLE_PAGE_ROWS = 5  # a small page proves the pagination contract without moving the whole table
_OWNERSHIP_PAGE_ROWS = 100  # the list_runs page size of the ownership proof
_MAX_OWNERSHIP_PAGES = 500  # a hard stop: real pagination must terminate, a stuck cursor is an anomaly


def _safe_code(error: BaseException) -> str:
    """A stable code for an answer: the controlled contract code when there is one, else the exception type name.
    Exception text is never echoed (pyarrow/OS errors embed machine paths, and details may embed internals)."""
    code = getattr(error, "code", None)
    return str(code) if code else type(error).__name__


def _safe_data_pointer(data: Any) -> dict | None:
    """The run record's convenience pointers are absolute machine paths of Quant's own directory — they are never
    echoed to a caller. Only the fact that they exist goes out."""
    if data is None:
        return None
    if isinstance(data, dict):
        return {"keys": sorted(str(key) for key in data)}
    return {"present": True}


def _read_handoff_json(file_ref: dict[str, Any]) -> dict[str, Any]:
    """Read a handed-over JSON FileRef on a worker thread, verifying its sha256 digest without leaking OS paths."""
    path = file_ref.get("path")
    if not isinstance(path, str) or not path or not os.path.isfile(path):
        raise ContractError("materials_handoff_unavailable", t("Handed-over run materials file is unavailable."))
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        raise ContractError("materials_handoff_unreadable", t("Handed-over run materials file could not be read.")) from None
    expected_sha = file_ref.get("sha256")
    if isinstance(expected_sha, str) and expected_sha:
        if hashlib.sha256(raw).hexdigest() != expected_sha:
            raise ContractError("conflict", t("Handed-over run materials digest did not match."))
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ContractError("materials_handoff_unreadable", t("Handed-over run materials JSON is invalid.")) from None
    if not isinstance(parsed, dict):
        raise ContractError("materials_handoff_unreadable", t("Handed-over run materials payload is not an object."))
    return parsed


async def read_run_materials(client: QuantClient, run_id: str, *, workspace: str | None = None) -> dict[str, Any]:
    """Read a run's frozen materials via Quant v0.3.5 ``quant.read_run(part="materials")`` and normalize its
    manifest into the canonical materials shape (supporting inline responses and FileRef handoffs)."""
    response = await client.read_run({"runId": run_id, "part": "materials"}, workspace=workspace)
    if not isinstance(response, dict):
        raise ContractError("materials_invalid", t("Run materials response is not an object."))
    if response.get("part") == "materials" and "data" in response:
        if response.get("runId") is not None and response.get("runId") != run_id:
            raise ContractError("run_identity_mismatch", t("Run materials envelope runId did not match."))
        data = response["data"]
    else:
        data = response
    if isinstance(data, dict) and isinstance(data.get("file"), dict) and "runId" not in data:
        data = await asyncio.to_thread(_read_handoff_json, data["file"])
    return normalize_run_materials(data)


class OwnershipRefused(Exception):
    """The workspace-ownership proof failed: the formal consumption path stops here — no materials are read."""

    def __init__(self, code: str, ownership: dict):
        super().__init__(code)
        self.code = code
        self.ownership = ownership


class QuantProbe:
    """One read-only evidence sweep against Quant, as the recommendation module would drive it."""

    def __init__(self, ctx, workspace: str | None = None):
        self.ctx = ctx
        self.workspace = workspace
        self.client = QuantClient(ctx)

    async def _call(self, action: str, payload: dict) -> Any:
        """Every call goes through the generated client's own method — never a raw capability name."""
        methods = {
            "quant.read_run": self.client.read_run,
            "quant.read_run_table": self.client.read_run_table,
            "quant.read_library": self.client.read_library,
            "quant.read_library_values": self.client.read_library_values,
        }
        return await methods[action](payload, workspace=self.workspace)

    async def read_materials(self, run_id: str) -> dict[str, Any]:
        """Read and normalize one run's frozen materials via ``quant.read_run(part="materials")``."""
        return await read_run_materials(self.client, run_id, workspace=self.workspace)

    def verify_materials_owner(self, materials: Any, object_id: str, run_id: str,
                               ownership: dict) -> dict | None:
        """Cross-check v0.3.5 ``materials.workspaceId`` / ``materials.objectId`` against the trusted context."""
        if not isinstance(materials, dict):
            return None
        pages = int(ownership.get("pages") or 0) if isinstance(ownership, dict) else 0
        if "workspaceId" in materials:
            mat_ws = materials.get("workspaceId")
            if not isinstance(mat_ws, str) or not mat_ws or mat_ws != self.workspace:
                return self._refusal(object_id, run_id, "source_workspace_mismatch", pages=pages)
        if "objectId" in materials:
            mat_obj = materials.get("objectId")
            if not isinstance(mat_obj, str) or not mat_obj or mat_obj != object_id:
                return self._refusal(object_id, run_id, "run_object_mismatch", pages=pages)
        return None

    async def evidence(self, run_id: str, *, library_version: str | None = None,
                       object_id: str | None = None) -> dict:
        """Run the read-only sweep: materials, run summary and order statistics, the first page of the orders
        table, and (optionally) a library version's public metadata. With an ``objectId`` the workspace-ownership
        proof runs first and a failed proof stops the sweep before any material is read. Everything returned is
        what the public contract declares; file bodies stay in Quant's directory and are described, not copied."""
        ownership = None
        if object_id is not None:
            ownership = await self.prove_ownership(object_id, run_id)
            if not ownership.get("verified"):
                raise OwnershipRefused(ownership.get("code") or "source_workspace_unproven", ownership)
        materials = await self.read_materials(run_id)
        if object_id is not None:
            refusal = self.verify_materials_owner(materials, object_id, run_id, ownership)
            if refusal is not None:
                raise OwnershipRefused(refusal["code"], refusal)
        references = await asyncio.to_thread(describe_references, materials.get("paths") or {})
        summary = await self._call("quant.read_run", {"runId": run_id, "part": "summary"})
        try:
            order_stats = (await self._call("quant.read_run", {"runId": run_id, "part": "orders"})).get("data") or {}
        except Exception as error:  # noqa: BLE001 - diagnostic probe records missing report section as code
            order_stats = {"error": _safe_code(error)}
        orders_page = await self._call("quant.read_run_table", {"runId": run_id, "table": "orders",
                                                                "limit": _TABLE_PAGE_ROWS})
        rebalances_page = await self._call("quant.read_run_table", {"runId": run_id, "table": "rebalances",
                                                                    "limit": _TABLE_PAGE_ROWS})
        library = None
        if library_version:
            item_name = _library_item_of(materials, library_version)
            query = {"name": item_name} if item_name else {"versionId": library_version}
            library = await self._call("quant.read_library", query)
        extras = await self._extras(run_id, library_version)
        return {
            "materials": {
                "kind": materials.get("kind"), "object": materials.get("object"),
                "runId": materials.get("runId"), "number": materials.get("number"),
                "state": materials.get("state"), "dataTo": materials.get("dataTo"),
                "settingsKeys": sorted((materials.get("settings") or {}).keys()),
                "data": _safe_data_pointer(materials.get("data")),
            },
            "references": references,
            "run": {"state": summary.get("state"), "metrics": summary.get("metrics"),
                    "tested": summary.get("tested"), "symbols": summary.get("symbols")},
            "orderStats": order_stats,
            "ordersPage": {"columns": orders_page.get("columns"), "total": orders_page.get("total"),
                           "nextCursor": orders_page.get("nextCursor"), "rows": orders_page.get("rows")},
            "rebalancesPage": {"columns": rebalances_page.get("columns"), "total": rebalances_page.get("total"),
                               "nextCursor": rebalances_page.get("nextCursor"), "rows": rebalances_page.get("rows")},
            "library": library,
            "extras": extras,
        }

    async def verify(self, run_id: str, *, expectations=None, object_id: str | None = None) -> dict:
        """The evidence-consumption pass: with an ``objectId``, workspace ownership is proven first (a failed proof
        refuses the whole answer — no material is read, no reference is returned); then one
        ``read_run(part="materials")`` call and the module's reference-driven verification over exactly the
        references it returned. The heavy read work runs on a worker thread; the answer carries the verdict,
        per-check results, golden numbers and digests — no table bodies."""
        ownership = None
        if object_id is not None:
            ownership = await self.prove_ownership(object_id, run_id)
            if not ownership.get("verified"):
                raise OwnershipRefused(ownership.get("code") or "source_workspace_unproven", ownership)
        materials = await self.read_materials(run_id)
        if object_id is not None:
            refusal = self.verify_materials_owner(materials, object_id, run_id, ownership)
            if refusal is not None:
                raise OwnershipRefused(refusal["code"], refusal)
        resolved = expectations_of(expectations)
        report = await asyncio.to_thread(consume_materials, materials, resolved,
                                         request_run_id=run_id, ownership=ownership)
        report["returnedReferences"] = sorted((materials.get("paths") or {}).keys())
        return report

    # ── workspace ownership: the minimal conservative source rule (M2-A.2 problem F) ────────────────────────────

    async def prove_ownership(self, object_id: str, run_id: str) -> dict:
        """Only a completed run of the named object that this module's *own trusted workspace* produced is
        accepted. The proof pages the public ``quant.list_runs`` action with ``scope="workspace"``,
        ``objectId=<selected object>`` and ``state="completed"`` until the last page, then requires exactly one
        matching row whose ``workspaceId`` equals the trusted context. Failure codes are stable and reveal no
        other workspace's data: a run that lives elsewhere and a run that does not exist are both
        ``run_not_in_workspace`` — which is exactly the conservative behaviour the source rule needs."""
        trusted = self.workspace
        if not trusted:
            return self._refusal(object_id, run_id, "workspace_context_missing", pages=0)
        found, pages, cursor = [], 0, None
        while True:
            payload: dict[str, Any] = {"objectId": object_id, "scope": "workspace", "state": "completed",
                                       "limit": _OWNERSHIP_PAGE_ROWS}
            if cursor is not None:
                payload["cursor"] = cursor
            try:
                page = await self.client.list_runs(payload, workspace=trusted)
            except ContractError as error:
                return self._refusal(object_id, run_id, "list_runs_query_failed", pages=pages,
                                     query=_safe_code(error))
            rows = page.get("items") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                return self._refusal(object_id, run_id, "list_runs_pagination_invalid", pages=pages)
            pages += 1
            found.extend(row for row in rows if isinstance(row, dict) and row.get("runId") == run_id)
            cursor = page.get("nextCursor") if isinstance(page, dict) else None
            if cursor in (None, ""):
                break
            if not isinstance(cursor, str):
                return self._refusal(object_id, run_id, "list_runs_pagination_invalid", pages=pages)
            if pages >= _MAX_OWNERSHIP_PAGES:
                return self._refusal(object_id, run_id, "list_runs_page_limit_exceeded", pages=pages)
        if len(found) > 1:
            return self._refusal(object_id, run_id, "list_runs_duplicate_run", pages=pages)
        if not found:
            # distinguish, inside this workspace only, a not-yet-completed run from an absent one — still without
            # ever touching scope=all or another workspace's data
            other = await self._locate_run_in_workspace(object_id, run_id)
            return self._refusal(object_id, run_id, "run_not_completed" if other else "run_not_in_workspace",
                                 pages=pages, state=other.get("state") if other else None)
        row = found[0]
        if row.get("state") != "completed":
            return self._refusal(object_id, run_id, "run_not_completed", pages=pages, state=row.get("state"))
        if "workspaceId" in row:
            run_workspace = row.get("workspaceId")
            if not isinstance(run_workspace, str) or not run_workspace:
                return self._refusal(object_id, run_id, "list_runs_field_missing", pages=pages)
            if run_workspace != trusted:
                return self._refusal(object_id, run_id, "source_workspace_mismatch", pages=pages)
        else:
            # Quant v0.3.5 RunListItem omits workspaceId (server-side scoped by scope="workspace" on ctx.workspace()).
            # Still validate the required v0.3.5 RunListItem shape so malformed rows are refused cleanly.
            number = row.get("number")
            run_kind = row.get("runKind")
            if (not isinstance(number, int) or isinstance(number, bool)
                    or not isinstance(run_kind, str) or not run_kind):
                return self._refusal(object_id, run_id, "list_runs_field_missing", pages=pages)
            run_workspace = trusted
        return {"verified": True, "code": None, "objectId": object_id, "runId": run_id,
                "scope": "workspace", "stateFilter": "completed", "runWorkspaceId": run_workspace,
                "pages": pages,
                "note": "quant.list_runs(scope=workspace, objectId, state=completed) 逐页核验：该已完成 run 由当前"  # i18n: ignore
                        "可信工作区产生。该证明只覆盖工作区归属，不等于任何其他用途授权。"}

    async def _locate_run_in_workspace(self, object_id: str, run_id: str) -> dict | None:
        cursor, pages = None, 0
        while pages < _MAX_OWNERSHIP_PAGES:
            payload: dict[str, Any] = {"objectId": object_id, "scope": "workspace", "limit": _OWNERSHIP_PAGE_ROWS}
            if cursor is not None:
                payload["cursor"] = cursor
            try:
                page = await self.client.list_runs(payload, workspace=self.workspace)
            except ContractError:
                return None
            rows = page.get("items") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                return None
            pages += 1
            for row in rows:
                if isinstance(row, dict) and row.get("runId") == run_id:
                    return row
            cursor = page.get("nextCursor") if isinstance(page, dict) else None
            if cursor in (None, "") or not isinstance(cursor, str):
                return None
        return None

    def _refusal(self, object_id: str, run_id: str, code: str, *, pages: int, **detail) -> dict:
        ownership = {"verified": False, "code": code, "objectId": object_id, "runId": run_id,
                     "scope": "workspace", "stateFilter": "completed", "pages": pages,
                     "note": "来源规则：仅接受当前可信工作区自己产生的、明确选中对象下的已完成历史运行"  # i18n: ignore
                             "（quant.list_runs scope=workspace 逐页证明）。"}
        ownership.update({key: value for key, value in detail.items() if value is not None})
        return ownership

    async def _extras(self, run_id: str, library_version: str | None) -> dict:
        """The remaining declared evidence kinds, each answered exactly as the contract declares it: the frozen
        source (paged code), the run's own record of its input versions, the pinned version's published values
        (the read that carries ``meta.publishedAt``), and the whole-table file channel (known to fail on this
        table — recorded as a finding code, never worked around and never quoted)."""
        extras: dict = {}
        try:
            code = await self._call("quant.read_run", {"runId": run_id, "part": "code"})
            code_data = code.get("data") or {}
            files = code_data.get("files") or []
            raw_next = code.get("nextCursor") if code.get("nextCursor") is not None else code_data.get("nextOffset")
            extras["frozenCode"] = {"files": [item.get("file") for item in files],
                                    "bytes": sum(len(item.get("text") or "") for item in files),
                                    "nextCursor": str(raw_next) if raw_next is not None else None}
        except Exception as error:  # noqa: BLE001 - a probe records the failure as a stable code
            extras["frozenCode"] = {"error": _safe_code(error)}
        try:
            extras["inputVersions"] = await self._call("quant.read_run", {"runId": run_id,
                                                                          "part": "inputVersions"})
        except Exception as error:  # noqa: BLE001
            extras["inputVersions"] = {"error": _safe_code(error)}
        if library_version:
            try:
                values = await self._call("quant.read_library_values", {"versionId": library_version,
                                                                        "start": "2026-12-01",
                                                                        "end": "2026-12-01", "limit": 3})
                extras["libraryValues"] = {"meta": values.get("meta"), "rows": len(values.get("rows") or []),
                                           "firstRow": (values.get("rows") or [None])[0]}
            except Exception as error:  # noqa: BLE001
                extras["libraryValues"] = {"error": _safe_code(error)}
            try:
                file_channel = await self._call("quant.read_run_table", {"runId": run_id,
                                                                         "table": "rebalances",
                                                                         "format": "file"})
                extras["tableFileChannel"] = {"ok": True, "keys": sorted(file_channel.keys())}
            except Exception as error:  # noqa: BLE001
                extras["tableFileChannel"] = {"ok": False, "error": _safe_code(error)}
        return extras


def _library_item_of(materials: dict, version_id: str) -> str | None:
    """The library item a pinned version belongs to, from the run's frozen settings or bindings."""
    settings = materials.get("settings") or {}
    candidates = [
        ((settings.get("inputs") or {}).get("library") or {}),
        (settings.get("libraryInputs") or {}),
        (materials.get("bindings") or {}),
    ]
    for mapping in candidates:
        if not isinstance(mapping, dict):
            continue
        for pin in mapping.values():
            if isinstance(pin, dict) and pin.get("versionId") == version_id:
                name = pin.get("name") or pin.get("itemName")
                if isinstance(name, str) and name:
                    return name
    return None


def describe_references(paths: dict) -> dict:
    """One line per returned reference: size and, for parquet, its row count from file metadata alone. Only the
    paths the materials response returned are touched — anything else under Quant's tree stays unread. Runs on a
    worker thread (M2-A.1 problem H): never on the event loop."""
    import os

    import pyarrow.parquet as parquet

    files = {}
    for name in sorted(paths):
        path = str(paths[name])
        entry: dict = {"exists": os.path.exists(path)}
        if entry["exists"]:
            entry["bytes"] = os.path.getsize(path)
            if path.endswith(".parquet"):
                try:
                    entry["rows"] = parquet.ParquetFile(path).metadata.num_rows
                except Exception as error:  # a file the contract returned but that cannot be opened is a finding
                    entry["parquetError"] = type(error).__name__
        files[name] = entry
    return {"count": len(paths), "files": files}
