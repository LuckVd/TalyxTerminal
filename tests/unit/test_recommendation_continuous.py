"""M4: diagnostics must never grant authority to run a strategy or publish a decision."""
from dataclasses import replace

import pytest

from modules.recommendation.backend.continuous import (
    RollingInput,
    continuous_preflight,
    inspect_rolling_inputs,
)
from modules.recommendation.backend.domain import AdapterKind, BindingConfig, DomainError, SignalPin


@pytest.fixture
def config():
    return BindingConfig('deac5b30-0f11-493a-a4f6-b5d9d2aa10ac', 'object', 'run', 'source', 'params',
                         'settings', 'engine', AdapterKind.RANKED_TARGETS, signal_pins=(SignalPin('factor', 'old'),),
                         rolling_policy='monthly')


def test_preflight_never_submits_or_returns_targets(config):
    for source in (None, config, replace(config, signal_pins=())):
        report = continuous_preflight(source, session_date='2026-12-01')
        assert report['status'] == report['jobState'] == 'blocked'
        assert not report['published'] and not report['supported'] and 'targets' not in report
        assert 'capability_missing' in report['blockingCodes']
        assert all(r['message'] and r['nextStep'] and r['evidence'] for r in report['reasons'])
    assert 'no_verified_rolling_signal_version' in continuous_preflight(config)['blockingCodes']
    assert 'no_verified_rolling_signal_version' not in report['blockingCodes']
    with pytest.raises(DomainError, match='session'):
        continuous_preflight(config, session_date='2026-11-31')


@pytest.fixture
def signal():
    return RollingInput(parameter='factor', baseline_version='old', version='independent', policy='monthly',
                        label='2026-11-30', sim_available_at='2026-12-01T15:00:00+08:00',
                        recorded_at='2026-12-01T17:34:00+08:00', published_at='2026-12-01T18:50:00+08:00',
                        recipe_digest='f' * 64, digest_before='a' * 64, digest_after='a' * 64,
                        coverage_id='coverage', revision='revision-1', auto_update=False)


def inspect(config, signal, **updates):
    args = dict(inputs=(signal,), anchors={'factor': '2026-11-30'}, recipes={'factor': 'f' * 64},
                session_date='2026-12-01', close_at='2026-12-01T15:00:00+08:00',
                observed_at='2026-12-01T18:00:00+08:00', sealed_at='2026-12-01T19:00:00+08:00',
                visible_at='2026-12-01T19:01:00+08:00', next_open='2026-12-02T09:30:00+08:00')
    return inspect_rolling_inputs(config, **{**args, **updates})


def test_late_version_is_not_a_live_decision(config, signal):
    a = inspect(config, signal)
    b = inspect(config, signal, observed_at='2026-12-01T18:02:00+08:00')
    assert a['inputFingerprint'] == b['inputFingerprint'] and not a['published']
    assert a['inputFingerprint'] != inspect(config, replace(signal, revision='revision-2'))['inputFingerprint']
    assert inspect(config, signal, visible_at='2026-12-02T09:30:00+08:00')['validity'] == 'expired'
    assert inspect(config, signal, received_at='2026-12-02T09:30:00+08:00')['earliestExecutionAt'] is None
    with pytest.raises(DomainError) as error:
        inspect(config, replace(signal, published_at='2026-12-09T02:06:07.154Z'))
    assert error.value.code == 'signal_stale'


@pytest.mark.parametrize('changes,code', [
    ({'version': 'old'}, 'no_verified_rolling_signal_version'),
    ({'baseline_version': 'another'}, 'source_changed'),
    ({'recipe_digest': 'b' * 64}, 'source_changed'),
    ({'auto_update': True}, 'no_verified_rolling_signal_version'),
    ({'digest_after': 'b' * 64}, 'input_revision_changed'),
    ({'recorded_at': '2026-12-01T19:00:00.000000001+08:00'}, 'signal_stale'),
    ({'sim_available_at': '2026-12-01T15:00:00.000000001+08:00'}, 'signal_stale'),
    ({'label': '2026-11-27'}, 'signal_stale'),
    ({'coverage_id': ''}, 'coverage_unexplained'),
])
def test_rolling_gate(config, signal, changes, code):
    with pytest.raises(DomainError) as error:
        inspect(config, replace(signal, **changes))
    assert error.value.code == code


def test_rolling_gate_requires_exact_unique_parameters(config, signal):
    for inputs in ((), (signal, signal), (replace(signal, parameter='other'),)):
        with pytest.raises(DomainError):
            inspect(config, signal, inputs=inputs)
    for changes in ({'next_open': None}, {'next_open': '2026-12-01T09:30:00+08:00'},
                    {'anchors': {}}, {'sealed_at': '2026-12-01T19:00:00'},
                    {'visible_at': '2026-12-01T18:59:00+08:00'}):
        with pytest.raises(DomainError):
            inspect(config, signal, **changes)
