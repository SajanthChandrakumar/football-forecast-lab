"""Regression checks for the production copy of the native EPL learner."""
import json
from pathlib import Path

import numpy as np
import pytest

from src.services.club_forecast_candidate import GoalRates
from src.services.epl_goal_training import fit_goal_rates


ROWS = [
    dict(date='2026-10-01', home='Arsenal', away='Chelsea', goals=[3, 1], xg=[2.2, .8]),
    dict(date='2026-10-15', home='Chelsea', away='Arsenal', goals=[0, 2], xg=[.5, 1.7]),
    dict(date='2026-11-01', home='Arsenal', away='Liverpool', goals=[1, 1], xg=[1.1, 1.5]),
    dict(date='2026-11-20', home='Liverpool', away='Chelsea', goals=[2, 0], xg=[1.8, .4]),
]


def assert_rates_equal(actual, expected):
    assert isinstance(actual, GoalRates)
    assert actual.attack.keys() == expected.attack.keys()
    for home in expected.attack:
        for away in expected.attack:
            np.testing.assert_allclose(actual(home, away), expected(home, away), rtol=1e-10, atol=1e-10)
    assert actual.hosting == expected.hosting


def test_excludes_target_day_and_future_results():
    expected = fit_goal_rates(ROWS, '2026-12-06')
    poisoned = ROWS + [dict(date=day, home='Future team', away='Arsenal', goals=[999, 0], xg=[999., 0.])
                       for day in ('2026-12-06', '2026-12-07')]
    assert_rates_equal(fit_goal_rates(poisoned, '2026-12-06'), expected)
    assert ROWS[0]['goals'] == [3, 1]


@pytest.mark.parametrize('field,value', [
    ('goals', [1.5, 0]), ('goals', [-1, 0]), ('goals', [True, 0]),
    ('goals', ['1', 0]), ('goals', [1]), ('xg', [float('nan'), 1]),
    ('xg', [1, float('inf')]), ('xg', [-.1, 0]), ('xg', [1]),
    ('date', '2026-11-99'), ('home', ''), ('away', 'Arsenal'),
])
def test_invalid_observation_is_rejected(field, value):
    with pytest.raises(ValueError):
        fit_goal_rates([dict(ROWS[0], **{field: value})], '2026-12-06')


def test_no_completed_rows_is_rejected():
    with pytest.raises(ValueError):
        fit_goal_rates(ROWS, '2026-01-01')


def test_native_equivalence():
    fit_rates = pytest.importorskip('experiments.engine.chance_quality').fit_rates
    assert_rates_equal(fit_goal_rates(ROWS, '2026-12-06'),
                       fit_rates(ROWS, '2026-12-06', chance_weight=.5, half_life=180, team_ridge=3.))


def test_public_bootstrap_schema_and_fixture_ids():
    path = Path(__file__).parent / 'src/models/epl_training_dec06.json'
    seed = json.loads(path.read_text())
    assert seed['version'] == 'epl-training-v1'
    assert seed['competition'] == 'epl2026'
    assert len(seed['rows']) == 3940
    current = [r for r in seed['rows'] if 'id' in r]
    assert len(current) == len({r['id'] for r in current}) == 140
    assert all(r['kickoff'][:10] == r['date'] for r in current)
    assert seed['source_sha256']
    rates = fit_goal_rates(seed['rows'], '2026-12-07')
    assert len(rates.attack) == 35


def test_public_bootstrap_native_equivalence():
    fit_rates = pytest.importorskip('experiments.engine.chance_quality').fit_rates
    path = Path(__file__).parent / 'src/models/epl_training_dec06.json'
    seed = json.loads(path.read_text())
    assert_rates_equal(fit_goal_rates(seed['rows'], '2026-12-07'),
                       fit_rates(seed['rows'], '2026-12-07', chance_weight=.5))


def test_public_bootstrap_preserves_current_fixture_identity():
    root = Path(__file__).parent
    seed = json.loads((root / 'src/models/epl_training_dec06.json').read_text())
    source_path = root / 'experiments/engine/data/fpl-live-20261208/goal-dispersion-20261208.json'
    if not source_path.is_file():
        pytest.skip('Optional laboratory source data is not packaged')
    source = json.loads(source_path.read_text())
    current = {r['id']: r for r in source['predictions'] if r['season'] == '2026-27'}
    saved = {r['id']: r for r in seed['rows'] if 'id' in r}
    assert saved.keys() == current.keys()
    for event_id, original in current.items():
        assert saved[event_id].get('kickoff') == original['kickoff']
