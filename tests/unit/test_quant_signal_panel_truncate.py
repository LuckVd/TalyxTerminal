"""Regression tests for SignalPanel.truncate() when the panel carries delisted or stale symbols."""
from __future__ import annotations

import numpy as np

from modules.quant.native.signal_engine.panel import SignalPanel
from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

MAX_INT64 = np.iinfo(np.int64).max
PRICE_FIELDS = (
    "open", "high", "low", "close", "raw_open", "raw_high", "raw_low", "raw_close",
    "volume", "raw_volume",
)


def _panel_with_halt(bars, info, raw: SignalPanel, halt_from: dict[str, int]) -> SignalPanel:
    """Rebuild `raw` with the named columns no longer trading from the given bar on."""
    fields = {name: values.copy() for name, values in raw.fields.items()}
    for col, start in halt_from.items():
        j = raw.columns.index(col)
        for name in PRICE_FIELDS:
            fields[name][start:, j] = np.nan
    return SignalPanel(
        labels=raw.labels,
        columns=raw.columns,
        fields=fields,
        member=np.ones(raw.shape, dtype=bool),
        info=info,
        open_times=raw.open_times,
        close_times=raw.close_times,
        bar_opens=raw.bar_opens,
        bar_closes=raw.bar_closes,
        session_days=raw.session_days,
        adjustment=raw.adjustment,
    )


def test_truncate_drops_delisted_symbol_whose_last_bar_lies_beyond_the_cut():
    bars, info = _make_bars_and_info(
        n_days=80, cols=["LIVE", "DELIST"], delisted_at={"DELIST": "2022-04-12"},
    )
    panel = SignalPanel.from_bars(bars, info)
    assert panel.delisted_last_bar["DELIST"] >= 50

    truncated = panel.truncate(50)

    labels, _, _ = truncated.forward_returns()
    assert labels.shape == truncated.shape
    assert "DELIST" not in truncated.delisted_last_bar


def test_truncate_does_not_leak_a_delisting_that_happens_after_the_cut():
    bars, info = _make_bars_and_info(
        n_days=80, cols=["LIVE", "HALTED"], delisted_at={"HALTED": "2022-04-12"},
    )
    raw = SignalPanel.from_bars(bars, info)
    panel = _panel_with_halt(bars, info, raw, halt_from={"HALTED": 59})
    assert panel.delisted_last_bar["HALTED"] == 58

    cut = 60
    cutoff_ms = int(panel.close_times[cut - 1])
    truncated = panel.truncate(cut)

    assert "HALTED" not in truncated.delisted_last_bar
    labels, _, settlement = truncated.forward_returns()
    realized = settlement[settlement != MAX_INT64]
    assert (realized <= cutoff_ms).all()

    # A delisting scheduled after the cut must leave the truncated prefix untouched.
    plain_bars, plain_info = _make_bars_and_info(n_days=80, cols=["LIVE", "HALTED"])
    plain_raw = SignalPanel.from_bars(plain_bars, plain_info)
    plain = _panel_with_halt(plain_bars, plain_info, plain_raw, halt_from={"HALTED": 59})
    expected_labels, _, expected_settlement = plain.truncate(cut).forward_returns()
    assert np.allclose(labels, expected_labels, equal_nan=True, atol=1e-12)
    assert (settlement == expected_settlement).all()


def test_truncate_keeps_only_stale_removals_inside_the_prefix():
    bars, info = _make_bars_and_info(n_days=120, cols=["LIVE", "STALE"])
    raw = SignalPanel.from_bars(bars, info)
    panel = _panel_with_halt(bars, info, raw, halt_from={"STALE": 60})
    start = panel.stale_removed["STALE"]
    assert 60 < start < 120

    kept = panel.truncate(start + 5)
    assert kept.stale_removed == {"STALE": start}

    dropped = panel.truncate(start - 5)
    assert "STALE" not in dropped.stale_removed
