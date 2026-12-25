import numpy as np
import pytest

from src.math_engine import MathEngine
from src.services.club_forecast_candidate import ClubForecastCandidate, ClubGoalsCandidate, GoalRates, score_outcome
from src.services.prediction import CLUB_MODEL_VERSION, PredictionService
from src.services.prediction_cache import cached_prediction


@pytest.fixture
def fixture_inputs():
    at = '2026-11-30T07:00Z'
    return {
        'odds': dict(home=2.34, draw=3.465, away=2.925, over25=1.68, under25=2.12,
                     source='odds_api', observed_at=at),
        'elo': dict(home_rating=1612, away_rating=1580, source='clubelo', observed_at=at),
        'observed_at': at, 'context': dict(stage='league', commence_time='2026-12-01T20:00Z'),
        'candidate_form': (0.6, .4, 5, 5),
    }


def test_ucl_application_calibrates_dated_elo_without_changing_the_tip():
    from src.math_engine import CLUB_DC_RHO

    engine = MathEngine.__new__(MathEngine)
    inputs = dict(odds=None, elo=dict(home_rating=1730, away_rating=1810, source='clubelo',
                                     observed_at='2026-12-07T13:00Z'),
                  observed_at='2026-12-07T13:05Z', context=dict(stage='league', commence_time='2026-12-08T20:00Z'))
    baseline = cached_prediction(PredictionService(engine), 'ucl2026', **inputs)
    calibrated_grid_baseline = cached_prediction(PredictionService(engine, club_rho=CLUB_DC_RHO), 'ucl2026', **inputs)
    application = PredictionService.for_competition(engine, 'ucl2026')
    candidate = cached_prediction(application, 'ucl2026', **inputs)

    assert candidate['model_version'] != baseline['model_version']
    assert candidate['probabilities'] != baseline['probabilities']
    assert max(candidate['probabilities'], key=candidate['probabilities'].get) == max(
        baseline['probabilities'], key=baseline['probabilities'].get)
    assert candidate['model_tip'] == calibrated_grid_baseline['model_tip']
    for changed in (
        dict(elo=dict(inputs['elo'], source='elo')),
        dict(observed_at='2026-12-08T19:55Z'),
        dict(context=dict(inputs['context'], stage='final')),
    ):
        assert cached_prediction(application, 'ucl2026', **(inputs | changed))['model_version'] == CLUB_MODEL_VERSION


def test_epl_application_uses_saved_goal_model_for_provider_team_names():
    from src.services.prediction import CLUB_GOALS_ONLY_VERSION, CLUB_MARKET_ONLY_VERSION, is_application_club_model

    engine = MathEngine.__new__(MathEngine)
    service = PredictionService.for_competition(engine, 'epl2026')
    inputs = dict(odds=None, elo=dict(home_rating=1980, away_rating=1720, source='clubelo',
                                     observed_at='2026-12-07T13:00Z'),
                  observed_at='2026-12-07T13:05Z', context=dict(stage='league', commence_time='2026-12-12T20:00Z'),
                  candidate_teams=('Man City', 'Brighton'))

    with_model = cached_prediction(service, 'epl2026', **inputs)
    assert with_model['model_version'] == CLUB_GOALS_ONLY_VERSION
    assert is_application_club_model(with_model['model_version'], 'epl2026')
    expected = ClubGoalsCandidate.load().probabilities('Manchester City', 'Brighton & Hove Albion')
    np.testing.assert_allclose(list(with_model['probabilities'].values()), expected)
    assert cached_prediction(service, 'epl2026', **(inputs | dict(candidate_teams=('Man City', 'Unknown'))))[
        'model_version'] == CLUB_MODEL_VERSION
    assert cached_prediction(service, 'epl2026', **(inputs | dict(odds=dict(home=1.5, draw=4, away=6, over25=1.9, under25=2.))))[
        'model_version'] == CLUB_MARKET_ONLY_VERSION


def test_epl_application_can_predict_when_both_external_sources_are_unavailable():
    engine = MathEngine.__new__(MathEngine)
    service = PredictionService.for_competition(engine, 'epl2026')
    inputs = dict(odds=None, elo={'status': 'failed'}, observed_at='2026-12-07T13:05Z',
                  context=dict(stage='league', commence_time='2026-12-12T20:00Z'),
                  candidate_teams=('Man City', 'Brighton'))

    result = cached_prediction(service, 'epl2026', **inputs)
    assert result['source_mode'] == 'team-strength'
    assert result['source'] == 'goals_and_xg'
    assert result['status'] == 'fresh'
    assert result['input_provenance']['team_strength']['model_sha256'] == ClubGoalsCandidate.load().fingerprint
    expected = ClubGoalsCandidate.load().probabilities('Manchester City', 'Brighton & Hove Albion')
    np.testing.assert_allclose(list(result['probabilities'].values()), expected)
    assert score_outcome(result['model_tip']) == int(np.argmax(expected))
    for override in (dict(observed_at='2026-12-12T19:46Z'), dict(observed_at='2026-11-30T09:00Z'),
                     dict(candidate_teams=('Manchester City', 'Unknown')), dict(context=dict(inputs['context'], stage='final'))):
        assert cached_prediction(service, 'epl2026', **(inputs | override))['model_tip'] is None


def test_epl_application_uses_team_goal_shape_only_when_direct_total_is_absent():
    engine = MathEngine.__new__(MathEngine)
    baseline = PredictionService(engine, club_market_only=True)
    application = PredictionService.for_competition(engine, 'epl2026')
    at = '2026-12-07T13:05Z'
    pre_match = dict(odds=dict(home=1.5, draw=4.2, away=6., observed_at=at), elo=None, observed_at=at,
                     context=dict(stage='league', commence_time='2026-12-12T20:00Z',
                                  home_team='Man City', away_team='Brighton'))
    original = cached_prediction(baseline, 'epl2026', **pre_match)
    candidate = cached_prediction(application, 'epl2026', **pre_match)
    assert candidate['model_version'] != original['model_version']
    assert candidate['probabilities'] == original['probabilities']
    assert candidate['matrix'] != original['matrix']
    assert score_outcome(candidate['model_tip']) == score_outcome(original['model_tip'])
    assert candidate['input_provenance']['team_strength']['model_sha256'] == ClubGoalsCandidate.load().fingerprint

    with_total = pre_match | dict(odds=dict(pre_match['odds'], over25=2., under25=1.9))
    assert cached_prediction(application, 'epl2026', **with_total)['matrix'] == cached_prediction(
        baseline, 'epl2026', **with_total)['matrix']


def test_ucl_application_has_a_goal_model_when_quotations_and_elo_are_missing():
    engine = MathEngine.__new__(MathEngine)
    service = PredictionService.for_competition(engine, 'ucl2026')
    inputs = dict(odds=None, elo=None, observed_at='2026-12-08T12:00Z',
                  context=dict(stage='league', commence_time='2026-12-08T20:00Z'),
                  candidate_teams=('Bayern Munich', 'Arsenal'))
    result = cached_prediction(service, 'ucl2026', **inputs)
    assert result['source_mode'] == 'team-strength'
    assert result['source'] == 'past_goals'
    assert result['model_tip'] is not None
    assert sum(result['probabilities'].values()) == pytest.approx(1.)
    assert result['input_provenance']['team_strength']['model_sha256']
    assert cached_prediction(service, 'ucl2026', **(inputs | dict(candidate_teams=('Bayern Munich', 'Unknown'))))[
        'model_tip'] is None


def test_candidate_uses_normal_score_grid_and_cache_does_not_hide_activation(fixture_inputs):
    engine = MathEngine.__new__(MathEngine)
    original = PredictionService(engine)
    model = ClubForecastCandidate.load()
    candidate = PredictionService(engine, club_candidate=model)
    baseline = cached_prediction(original, 'epl2026', **fixture_inputs)
    result = cached_prediction(candidate, 'epl2026', **fixture_inputs)
    assert baseline['model_version'] == CLUB_MODEL_VERSION
    assert result['model_version'] == model.version
    p = list(result['probabilities'].values())
    matrix = result['score_matrix_df'].to_numpy()
    np.testing.assert_allclose([np.tril(matrix, -1).sum(), np.diag(matrix).sum(), np.triu(matrix, 1).sum()], p)
    assert score_outcome(result['model_tip']) == np.argmax(p)
    assert cached_prediction(original, 'epl2026', **fixture_inputs)['probabilities'] == baseline['probabilities']


def test_market_mode_uses_quote_tendency_and_isolates_cached_forecasts(fixture_inputs):
    engine = MathEngine.__new__(MathEngine)
    fixture_inputs['elo'].update(home_rating=1300, away_rating=1700)
    baseline = cached_prediction(PredictionService(engine), 'epl2026', **fixture_inputs)
    service = PredictionService(engine, club_market_first=True)
    actual = cached_prediction(service, 'epl2026', **fixture_inputs)
    prices = [fixture_inputs['odds'][side] for side in ('home', 'draw', 'away')]
    expected = engine.remove_margin(*prices)
    assert actual['model_version'] != baseline['model_version']
    assert actual['probabilities'] == expected
    assert actual['probabilities'] != baseline['probabilities']
    assert score_outcome(actual['model_tip']) == 0
    grid = actual['score_matrix_df'].to_numpy()
    np.testing.assert_allclose([np.tril(grid, -1).sum(), grid.trace(), np.triu(grid, 1).sum()],
                               list(expected.values()))


def test_market_only_mode_uses_the_same_grid_without_any_elo_and_separate_cache(fixture_inputs):
    engine = MathEngine.__new__(MathEngine)
    fixture_inputs['elo'].update(home_rating=1300, away_rating=1700)
    mixed = cached_prediction(PredictionService(engine, club_market_first=True), 'epl2026', **fixture_inputs)
    service = PredictionService(engine, club_market_only=True)
    pure = cached_prediction(service, 'epl2026', **fixture_inputs)
    without_elo = cached_prediction(service, 'epl2026', **{**fixture_inputs, 'elo': None})
    after_decision = {**fixture_inputs['elo'], 'observed_at': '2026-11-30T08:00Z'}
    late_elo = cached_prediction(service, 'epl2026', **{**fixture_inputs, 'elo': after_decision})
    assert pure['model_version'] != mixed['model_version']
    assert pure['model_version'] == without_elo['model_version'] == late_elo['model_version']
    assert pure['source_mode'] == 'odds-only'
    assert pure['source_inputs']['elo'] is None
    prices = [fixture_inputs['odds'][side] for side in ('home', 'draw', 'away')]
    assert pure['probabilities'] == engine.remove_margin_power(*prices) == without_elo['probabilities']
    assert pure['probabilities'] != mixed['probabilities']
    assert pure['regulation_matrix'] == without_elo['regulation_matrix'] == late_elo['regulation_matrix']
    assert pure['regulation_matrix'] != mixed['regulation_matrix']
    assert pure['model_tip'] == without_elo['model_tip']


@pytest.mark.parametrize('overrides', (
    {'odds': None},
    {'observed_at': '2026-12-01T19:46Z'},
    {'context': {'stage': 'final', 'commence_time': '2026-12-01T20:00Z'}},
))
def test_market_only_mode_respects_the_same_forecast_deadline_and_league_scope(fixture_inputs, overrides):
    engine = MathEngine.__new__(MathEngine)
    inputs = {**fixture_inputs, **overrides}
    original = PredictionService(engine).predict(competition='epl2026', **inputs)
    candidate = PredictionService(engine, club_market_only=True).predict(competition='epl2026', **inputs)
    assert candidate['model_version'] == original['model_version']
    assert candidate['regulation_matrix'] == original['regulation_matrix']
    assert candidate['model_tip'] == original['model_tip']


@pytest.mark.parametrize('change', ('late_quote', 'late_elo', 'knockout', 'world_cup', 'no_odds'))
def test_market_mode_falls_back_outside_eligible_league_inputs(fixture_inputs, change):
    engine = MathEngine.__new__(MathEngine)
    competition = 'epl2026'
    if change == 'late_quote':
        fixture_inputs['odds']['observed_at'] = '2026-11-30T08:00Z'
    elif change == 'late_elo':
        fixture_inputs['elo']['observed_at'] = '2026-11-30T08:00Z'
    elif change == 'knockout':
        fixture_inputs['context']['stage'] = 'final'
    elif change == 'world_cup':
        competition = 'wc2026'
    elif change == 'no_odds':
        fixture_inputs['odds'] = None
    result = PredictionService(engine, club_market_first=True).predict(competition=competition, **fixture_inputs)
    reference = PredictionService(engine).predict(competition=competition, **fixture_inputs)
    assert result['model_version'] == reference['model_version']
    assert result['probabilities'] == reference['probabilities']
    assert result['model_tip'] == reference['model_tip']


@pytest.mark.parametrize('change', ('no_form', 'late_source', 'knockout', 'missing_odds', 'missing_clock', 'before_training'))
def test_explicit_candidate_does_not_apply_outside_its_data_contract(fixture_inputs, change):
    engine = MathEngine.__new__(MathEngine)
    one = PredictionService(engine, club_candidate=ClubForecastCandidate.load())
    if change == 'no_form':
        fixture_inputs.pop('candidate_form')
    elif change == 'late_source':
        fixture_inputs['elo']['observed_at'] = '2026-11-30T08:00Z'
    elif change == 'knockout':
        fixture_inputs['context']['stage'] = 'final'
    elif change == 'missing_odds':
        fixture_inputs['odds'] = None
    elif change == 'missing_clock':
        fixture_inputs['elo'].pop('observed_at')
    else:
        before = '2026-11-01T14:00Z'
        fixture_inputs['observed_at'] = fixture_inputs['odds']['observed_at'] = fixture_inputs['elo']['observed_at'] = before
    result = one.predict(competition='ucl2026', **fixture_inputs)
    reference = PredictionService(engine).predict(competition='ucl2026', **fixture_inputs)
    assert result['model_version'] == CLUB_MODEL_VERSION
    assert result['model_tip'] == reference['model_tip']
    assert result['probabilities'] == reference['probabilities']


def test_elo_only_candidate_uses_both_teams_and_the_existing_score_grid(fixture_inputs):
    import datetime

    engine = MathEngine.__new__(MathEngine)
    candidate = ClubGoalsCandidate(
        GoalRates(.2, .1, {'Arsenal': .35, 'Chelsea': -.05}, {'Arsenal': -.3, 'Chelsea': .05}, {}),
        datetime.datetime.fromisoformat('2026-11-30T09:00Z'), 'goals-test',
    )
    inputs = dict(fixture_inputs, odds=None, observed_at='2026-11-30T10:00Z',
                  candidate_teams=('Arsenal', 'Chelsea'))
    reference = cached_prediction(PredictionService(engine), 'epl2026', **inputs)
    service = PredictionService(engine, club_goals_candidate=candidate)
    result = cached_prediction(service, 'epl2026', **inputs)
    expected = .5 * (np.array(list(reference['probabilities'].values())) + candidate.probabilities(*inputs['candidate_teams']))
    assert result['model_version'] == candidate.version
    assert result['input_provenance']['team_strength']['model_sha256'] == candidate.fingerprint
    np.testing.assert_allclose(list(result['probabilities'].values()), expected)
    grid = result['score_matrix_df'].to_numpy()
    np.testing.assert_allclose([np.tril(grid, -1).sum(), grid.trace(), np.triu(grid, 1).sum()], expected)
    assert score_outcome(result['model_tip']) == expected.argmax()
    for override in (
        {'candidate_teams': ('Arsenal', 'Unknown')},
        {'candidate_teams': ('Arsenal', 'Arsenal')},
        {'observed_at': '2026-11-30T08:00Z'},
        {'observed_at': '2026-12-01T19:46Z'},
        {'odds': fixture_inputs['odds']},
        {'elo': {**inputs['elo'], 'source': 'unverified'}},
        {'elo': {**inputs['elo'], 'observed_at': '2026-11-30T11:00Z'}},
    ):
        modified = {**inputs, **override}
        actual = cached_prediction(service, 'epl2026', **modified)
        assert actual['model_version'] == CLUB_MODEL_VERSION


def test_goals_only_candidate_has_its_own_version_and_respects_the_same_input_guard(fixture_inputs):
    from datetime import datetime

    engine = MathEngine.__new__(MathEngine)
    candidate = ClubGoalsCandidate(
        GoalRates(.2, .1, {'Arsenal': .35, 'Chelsea': -.05}, {'Arsenal': -.3, 'Chelsea': .05}, {}),
        datetime.fromisoformat('2026-11-30T09:00Z'), 'goals-only-test',
    )
    model = PredictionService(engine, club_goals_candidate=candidate, club_goals_only=True)
    blend = PredictionService(engine, club_goals_candidate=candidate)
    inputs = dict(fixture_inputs, odds=None, observed_at='2026-11-30T10:00Z',
                  candidate_teams=('Arsenal', 'Chelsea'))
    previous = cached_prediction(blend, 'epl2026', **inputs)
    result = cached_prediction(model, 'epl2026', **inputs)
    assert result['model_version'] != previous['model_version']
    assert result['probabilities'] != previous['probabilities']
    np.testing.assert_allclose(list(result['probabilities'].values()), candidate.probabilities(*inputs['candidate_teams']))
    assert score_outcome(result['model_tip']) == np.argmax(list(result['probabilities'].values()))
    with_market = cached_prediction(model, 'epl2026', **{**inputs, 'odds': fixture_inputs['odds']})
    assert with_market['model_version'] == CLUB_MODEL_VERSION
