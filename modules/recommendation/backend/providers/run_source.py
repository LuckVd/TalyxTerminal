"""The formal M2-B recording source: workspace ownership proven with the public list_runs proof, then the run's
materials read through the public contract — the chain the formal history recording runs on.

The recorder (``backend/history.py``) accepts evidence only through the source protocol: ``record_run_history_async``
awaits :meth:`QuantEvidenceSource.collect` on the event loop that owns the ``ModuleProcess`` pipe (the same async
boundary ``entry.py`` and ``quant_probe.py`` keep — never ``asyncio.run``), and moves Parquet consumption and the
atomic SQLite batch write onto worker threads via ``asyncio.to_thread``. Nothing here accepts a pre-built ownership
dictionary: the proof is produced by paging Quant's public ``quant.list_runs`` action (``scope=workspace``, the
selected object, ``state=completed``) exactly as the M2-A diagnostic does, and a failed proof stops the chain before
any material is read. Synthetic tests implement the synchronous protocol over isolated seeds
(``tests/unit/recommendation_fakes.py``); there is no path that hands the recorder a fabricated proof.
"""
from __future__ import annotations

from .quant_probe import QuantProbe


class QuantEvidenceSource:
    """One trusted workspace's formal evidence source over Quant's generated public client."""

    def __init__(self, ctx, workspace: str):
        self.workspace = workspace
        self._probe = QuantProbe(ctx, workspace=workspace)

    async def collect(self, object_id: str, run_id: str) -> dict:
        """Run the workspace-ownership proof and, only after it verifies, read the run's materials on the
        event loop that owns ``ctx``."""
        ownership = await self._probe.prove_ownership(object_id, run_id)
        if not ownership.get("verified"):
            return {"ownership": ownership, "materials": None}
        materials = await self._probe.read_materials(run_id)
        refusal = self._probe.verify_materials_owner(materials, object_id, run_id, ownership)
        if refusal is not None:
            return {"ownership": refusal, "materials": None}
        return {"ownership": ownership, "materials": materials}
