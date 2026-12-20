"""Regression guards for the read-only research panel shared by the style studies (``scripts/style_study_panel.py``)."""

from __future__ import annotations

import numpy as np

from scripts.style_study_panel import (
    COMPOSITE_KINDS,
    ZSCORE_DDOF,
    CandidateSpec,
    ReadOnlyMarketPanel,
)


def _minimal_panel(n: int = 12) -> ReadOnlyMarketPanel:
    """A panel shell with the arrays ``compute_scores_on_dates`` touches, one session, ``n`` instruments."""
    panel = object.__new__(ReadOnlyMarketPanel)
    panel.iids = [f"vi2_{i:04d}" for i in range(n)]
    panel.symbols = [f"{600000 + i:06d}.SH" for i in range(n)]
    panel.dates = ["2026-12-18"]
    panel.close_ns = np.asarray([0], dtype=np.int64)
    panel.is_member = np.ones((1, n), dtype=bool)
    panel.raw_close = np.full((1, n), 10.0)
    panel.raw_volume = np.full((1, n), 1e6)
    panel.priced_days_cum = np.full((1, n), 500, dtype=np.int32)
    panel.listed_dates = [None] * n
    panel.industry_id = np.zeros((1, n), dtype=np.int32)
    panel.industry_names = ["银行"]
    panel.log_size = np.full(
        (1, n), 24.0
    )  # flat size: neutralization must not eat the synthetic signal
    return panel


def test_composite_rank_direction_is_not_inverted_by_component_signs(monkeypatch):
    """Route-B review 2026-12-20: the composite loop named its component sign ``sign``, shadowing the rank-direction
    sign, so every ``desc`` composite silently ranked its *worst* names first (the first route-B run was inverted)."""
    panel = _minimal_panel()
    n = len(panel.iids)
    component_a = np.linspace(-1.0, 1.0, n)[None, :]  # EP-like: higher = cheaper
    component_b = np.linspace(1.0, -1.0, n)[None, :]  # BP-like: higher = cheaper, opposite ordering
    monkeypatch.setattr(panel, "_compute_raw_panel", lambda spec: (component_a, component_b))
    assert COMPOSITE_KINDS["value_composite"] == ((0, 1.0), (1, 1.0))
    # Both legs equally weighted cancel out here, so give the first leg the say through the weights; the expected
    # order is then unambiguous.
    spec_w = CandidateSpec(
        "x",
        "x",
        "000300.SH",
        "value_composite",
        "desc",
        3,
        0,
        "t",
        "",
        {"weights": (1.0, 0.0)},
        "candidate",
    )
    scores, top = panel.compute_scores_on_dates(spec_w, [0])[0]
    assert top == [n - 1, n - 2, n - 3]  # highest component_a first
    spec_asc = CandidateSpec(
        "x",
        "x",
        "000300.SH",
        "value_composite",
        "asc",
        3,
        0,
        "t",
        "",
        {"weights": (1.0, 0.0)},
        "candidate",
    )
    _, top_asc = panel.compute_scores_on_dates(spec_asc, [0])[0]
    assert top_asc == [0, 1, 2]
    # the low-vol composite keeps its historical semantics: both legs enter with a minus sign
    assert COMPOSITE_KINDS["lowvol_lowturn_composite"] == ((0, -1.0), (1, -1.0))
    assert ZSCORE_DDOF == 1
