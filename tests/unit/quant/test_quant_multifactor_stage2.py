"""QAC-1214 Stage 2 fixes: corporate actions, buffered slots and LightGBM passthrough."""
from __future__ import annotations

import sys
import types
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np

from modules.quant.native.signal_engine import generators as GEN
from scripts import quant_multifactor_study as STUDY

SH = ZoneInfo("Asia/Shanghai")


def _ms(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=SH).timestamp() * 1000)


def test_ms_to_day_and_corporate_actions_explicit_wins_over_factor():
    # Explicit cash + stock dividend and the same-day factor row must not square split ratio.
    rows = [
        {"kind": "cash_dividend", "exDate": str(_ms(2024, 1, 3) * 1_000_000), "amount": "0.30",
         "knownAt": str(_ms(2024, 1, 3) * 1_000_000)},
        {"kind": "stock_dividend", "exDate": str(_ms(2024, 1, 3) * 1_000_000), "ratio": "1.4",
         "knownAt": str(_ms(2024, 1, 3) * 1_000_000)},
        {"kind": "factor", "exDate": str(_ms(2024, 1, 3) * 1_000_000), "ratio": "1.4",
         "dividendFactor": "0.95", "knownAt": str(_ms(2024, 1, 3) * 1_000_000)},
        # Factor-only fallback: ratio -> split_ratio, dividendFactor -> dividend_factor.
        {"kind": "factor", "exDate": str(_ms(2024, 1, 4) * 1_000_000), "ratio": "2.0",
         "dividendFactor": "0.98", "knownAt": str(_ms(2024, 1, 4) * 1_000_000)},
    ]
    assert STUDY._ms_to_day(_ms(2024, 1, 3)) == "2024-01-03"
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    session_ords = np.array([date.fromisoformat(d).toordinal() for d in days], dtype=np.int32)
    open_ms = np.array([_ms(2024, 1, 2, 9, 30), _ms(2024, 1, 3, 9, 30),
                        _ms(2024, 1, 4, 9, 30), _ms(2024, 1, 5, 9, 30)], dtype=np.int64)
    actions, split_events = STUDY._parse_corporate_actions(
        rows, session_ords=session_ords, open_times_ms=open_ms, symbol_idx=7,
    )
    assert len(actions) == 2
    first, second = actions
    assert first.symbol_idx == 7 and first.ex_date == "2024-01-03"
    assert first.split_ratio == 1.4  # not 1.4 * 1.4 from the same-day factor row
    assert first.cash_dividend == 0.3 and first.dividend_factor == 1.0
    assert first.ex_session_id == session_ords[1]
    assert first.ex_time_ns == int(open_ms[1]) * 1_000_000
    assert second.ex_date == "2024-01-04"
    assert second.split_ratio == 2.0 and second.cash_dividend == 0.0 and second.dividend_factor == 0.98
    assert split_events == [
        ("2024-01-03", _ms(2024, 1, 3), 1.4),
        ("2024-01-04", _ms(2024, 1, 4), 2.0),
    ]


def test_corporate_action_session_shift_after_known_at_and_ms_day():
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"]
    session_ords = np.array([date.fromisoformat(d).toordinal() for d in days], dtype=np.int32)
    open_ms = np.array([_ms(2024, 1, 2, 9, 30), _ms(2024, 1, 3, 9, 30), _ms(2024, 1, 4, 9, 30),
                        _ms(2024, 1, 5, 9, 30), _ms(2024, 1, 8, 9, 30)], dtype=np.int64)
    # Ex-date Jan 4 but disclosed Jan 5 at 10:00 (after the 09:30 open) -> shifts to Jan 8.
    rows = [{"kind": "cash_dividend", "exDate": str(_ms(2024, 1, 4) * 1_000_000), "amount": "0.50",
             "knownAt": str(_ms(2024, 1, 5, 10, 0) * 1_000_000)}]
    actions, _ = STUDY._parse_corporate_actions(rows, session_ords=session_ords, open_times_ms=open_ms)
    assert len(actions) == 1
    act = actions[0]
    assert act.ex_date == "2024-01-04"
    assert act.ex_session_id == session_ords[4]  # 2024-01-08
    assert act.ex_time_ns == int(open_ms[4]) * 1_000_000
    assert act.cash_dividend == 0.5


def test_lightgbm_max_depth_and_reg_lambda_passthrough(monkeypatch):
    captured: dict[str, object] = {}

    class _FakeModel:
        feature_importances_ = np.array([0.6, 0.4])

        def __init__(self, **params):
            captured.update(params)

        def fit(self, x, y):
            captured["x_shape"] = x.shape
            captured["y_shape"] = y.shape
            return self

    fake = types.ModuleType("lightgbm")
    fake.LGBMRegressor = _FakeModel
    monkeypatch.setitem(sys.modules, "lightgbm", fake)
    x = np.random.default_rng(0).normal(size=(20, 2))
    y = np.random.default_rng(1).normal(size=20)
    model, imp = GEN._fit_tabular_estimator(
        "lightgbm", x, y, hyperparams={"max_depth": 3, "reg_lambda": 5.0, "num_leaves": 7}, seed=42,
    )
    assert isinstance(model, _FakeModel)
    assert captured["max_depth"] == 3 and captured["reg_lambda"] == 5.0
    assert captured["num_leaves"] == 7 and captured["random_state"] == 42
    assert captured["x_shape"] == (20, 2)
    assert np.allclose(imp, [0.6, 0.4])

    captured.clear()
    GEN._fit_tabular_estimator("lightgbm", x, y, hyperparams={"num_leaves": 7}, seed=7)
    assert "max_depth" not in captured and "reg_lambda" not in captured


class _FakeSignals:
    def __init__(self, scores, exposure=None):
        self.scores = scores
        self.exposure = exposure

    def cross_section(self, name, field=None):
        return self.exposure if name == "exposure" else self.scores


class _FakePortfolio:
    def __init__(self, held):
        self.held = dict(held)

    def positions(self):
        return dict(self.held)

    def position_qty(self, symbol):
        return float(self.held.get(symbol, 0.0))


class _FakeBroker:
    def __init__(self):
        self.calls = []

    def rebalance_weights(self, targets, **kwargs):
        self.calls.append((dict(targets), dict(kwargs)))


class _FakeCtx:
    def __init__(self, scores, held=None, bar_index=0):
        self.bar_index = bar_index
        self.signals = _FakeSignals(scores)
        self.portfolio = _FakePortfolio(held or {})
        self.broker = _FakeBroker()
        self._engine = types.SimpleNamespace(_warmup_mode=False)


def test_buffered_signal_strategy_fixed_slots_and_hysteresis():
    strat = STUDY.BufferedSignalStrategy(top_n=3, buffer=2, rebalance_every=10, invest=0.95)
    scores = {"A": 5.0, "B": 4.0, "C": 3.0, "D": 2.0, "E": 1.0, "F": 0.5}
    strat.on_start(None)
    ctx = _FakeCtx(scores, held={}, bar_index=0)
    strat.on_bars(ctx, {})
    targets, meta = ctx.broker.calls[-1]
    assert len(targets) == 3 and set(targets) == {"A", "B", "C"}
    assert all(abs(w - 0.95 / 3) < 1e-12 for w in targets.values())
    assert meta.get("close_missing") is True

    # Held B (rank 2) and D (rank 4, inside Top 5 buffer): retain both, fill one slot with A.
    strat.on_start(None)
    ctx = _FakeCtx(scores, held={"B": 1.0, "D": 1.0}, bar_index=0)
    strat.on_bars(ctx, {})
    targets, _ = ctx.broker.calls[-1]
    assert set(targets) == {"B", "D", "A"} and len(targets) == 3

    # Held D/E inside Top 5, F outside Top 5: drop F, retain D/E, fill only one slot with A.
    strat.on_start(None)
    ctx = _FakeCtx(scores, held={"D": 1.0, "E": 1.0, "F": 1.0}, bar_index=0)
    strat.on_bars(ctx, {})
    targets, _ = ctx.broker.calls[-1]
    assert set(targets) == {"D", "E", "A"} and "F" not in targets and len(targets) == 3

    # Held A/B/C all in Top 3: never inflate beyond top_n using buffer ranks D/E.
    strat.on_start(None)
    ctx = _FakeCtx(scores, held={"A": 1.0, "B": 1.0, "C": 1.0}, bar_index=0)
    strat.on_bars(ctx, {})
    targets, _ = ctx.broker.calls[-1]
    assert set(targets) == {"A", "B", "C"} and len(targets) == 3

    # Rebalance interval: first due at bar 1, then bars 2..10 are idle, bar 11 rebalances.
    stratum = STUDY.BufferedSignalStrategy(top_n=3, buffer=2, rebalance_every=10, invest=0.95)
    stratum.on_start(None)
    ctx = _FakeCtx(scores, held={"A": 1.0, "B": 1.0, "C": 1.0}, bar_index=1)
    stratum.on_bars(ctx, {})
    assert len(ctx.broker.calls) == 1
    ctx.bar_index = 5
    stratum.on_bars(ctx, {})
    assert len(ctx.broker.calls) == 1
    ctx.bar_index = 11
    stratum.on_bars(ctx, {})
    assert len(ctx.broker.calls) == 2
