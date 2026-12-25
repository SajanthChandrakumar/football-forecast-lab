"""Comprehensive unit and regression tests for the upgraded Engine v2 improvements."""
import json
from pathlib import Path

import numpy as np
import pytest

from src.math_engine import CLUB_DC_RHO, LEGACY_DC_RHO, MathEngine
from src.services.club_forecast_candidate import ClubGoalsCandidate, GOALS_MODEL_PATH
from src.services.epl_goal_training import fit_goal_rates
from src.services.prediction import (
    CLUB_GOALS_NATIVE_LEGACY_VERSION,
    CLUB_GOALS_NATIVE_VERSION,
    CLUB_GOALS_ONLY_LEGACY_VERSION,
    CLUB_GOALS_ONLY_VERSION,
    CLUB_MARKET_GOAL_SHAPE_LEGACY_VERSION,
    CLUB_MARKET_GOAL_SHAPE_VERSION,
    CLUB_MARKET_ONLY_LEGACY_VERSION,
    CLUB_MARKET_ONLY_VERSION,
    PredictionService,
    is_application_club_model,
)
from src.services.prediction_cache import cached_prediction


def test_power_margin_removal_corrects_favorite_longshot_bias():
    # Typical asymmetric football odds with ~5% overround.
    mult = MathEngine.remove_margin(1.30, 5.50, 10.00)
    power = MathEngine.remove_margin_power(1.30, 5.50, 10.00)

    assert sum(power.values()) == pytest.approx(1.0, abs=1e-12)
    assert all(0.0 < p < 1.0 for p in power.values())
    # Power method assigns strictly higher probability to the heavy favorite and
    # strictly lower probability to the heavy longshot than multiplicative scaling.
    assert power["home"] > mult["home"]
    assert power["away"] < mult["away"]
    # Outcome ordering is preserved.
    assert power["home"] > power["draw"] > power["away"]


def test_power_margin_removal_handles_zero_margin_fair_odds():
    # Fair odds with exact 1.0 overround fall back cleanly without solver failure.
    fair = MathEngine.remove_margin_power(2.0, 4.0, 4.0)
    assert fair == pytest.approx({"home": 0.5, "draw": 0.25, "away": 0.25})


def test_club_v2_uses_calibrated_rho_zero_and_power_margin():
    engine = MathEngine.__new__(MathEngine)
    at = "2026-12-07T13:00Z"
    inputs = dict(
        odds=dict(home=1.40, draw=4.80, away=8.50, over25=1.75, under25=2.10, source="odds_api", observed_at=at),
        elo=dict(home_rating=1900, away_rating=1650, source="clubelo", observed_at=at),
        observed_at=at,
        context=dict(stage="league", commence_time="2026-12-12T15:00Z", home_team="Arsenal", away_team="Everton"),
        candidate_teams=("Arsenal", "Everton"),
    )
    app = PredictionService.for_competition(engine, "epl2026")
    legacy = PredictionService(engine)

    v2_pred = cached_prediction(app, "epl2026", **inputs)
    v1_pred = cached_prediction(legacy, "epl2026", **inputs)

    assert v2_pred["model_version"] == CLUB_MARKET_ONLY_VERSION
    expected_probs = MathEngine.remove_margin_power(1.40, 4.80, 8.50)
    assert v2_pred["probabilities"] == pytest.approx(expected_probs, abs=1e-12)
    assert v2_pred["probabilities"] != v1_pred["probabilities"]
    # Check WC2026 retains legacy behavior untouched.
    wc_service = PredictionService.for_competition(engine, "wc2026")
    assert wc_service.club_power_margin is False
    assert wc_service.club_rho == LEGACY_DC_RHO


def test_epl_goals_only_uses_native_goal_matrix_even_when_clubelo_is_present():
    """Regression test: quote-free EPL with ClubElo must use team-specific goal rates,
    not reweight the uncalibrated Elo score matrix."""
    engine = MathEngine.__new__(MathEngine)
    service = PredictionService.for_competition(engine, "epl2026")
    base_inputs = dict(
        odds=None,
        observed_at="2026-12-07T13:05Z",
        context=dict(stage="league", commence_time="2026-12-12T20:00Z"),
        candidate_teams=("Man City", "Brighton"),
    )
    with_elo = cached_prediction(
        service,
        "epl2026",
        elo=dict(home_rating=1980, away_rating=1720, source="clubelo", observed_at="2026-12-07T13:00Z"),
        **base_inputs,
    )
    without_elo = cached_prediction(service, "epl2026", elo=None, **base_inputs)

    assert with_elo["model_version"] == CLUB_GOALS_ONLY_VERSION
    assert without_elo["model_version"] == CLUB_GOALS_NATIVE_VERSION
    np.testing.assert_allclose(
        list(with_elo["probabilities"].values()),
        list(without_elo["probabilities"].values()),
        rtol=1e-12,
        atol=1e-12,
    )
    assert with_elo["xg_home"] == pytest.approx(without_elo["xg_home"], abs=1e-12)
    assert with_elo["xg_away"] == pytest.approx(without_elo["xg_away"], abs=1e-12)
    assert with_elo["model_tip"] == without_elo["model_tip"]
    np.testing.assert_allclose(
        with_elo["score_matrix_df"].to_numpy(),
        without_elo["score_matrix_df"].to_numpy(),
        rtol=1e-12,
        atol=1e-12,
    )


def test_epl_goal_training_v2_weights_xg_more_and_applies_adaptive_promoted_prior():
    # Two seasons of synthetic data: EstablishedA & EstablishedB played in 2025/26,
    # PromotedC enters in 2026/27 with a single 1-1 draw.
    prior_season = [
        dict(date="2025-10-01", home="EstablishedA", away="EstablishedB", goals=[2, 1], xg=[1.8, 1.0]),
        dict(date="2026-02-01", home="EstablishedB", away="EstablishedA", goals=[1, 1], xg=[1.2, 1.3]),
    ]
    early_current = [
        dict(date="2026-08-20", home="PromotedC", away="EstablishedA", goals=[1, 1], xg=[1.1, 1.1]),
    ]
    # With promoted prior enabled, newly promoted PromotedC starts below average attack & worse defense.
    with_prior = fit_goal_rates(prior_season + early_current, "2026-08-25", promoted_prior=0.16)
    no_prior = fit_goal_rates(prior_season + early_current, "2026-08-25", promoted_prior=0.0)
    assert with_prior.attack["PromotedC"] < no_prior.attack["PromotedC"]
    assert with_prior.weakness["PromotedC"] > no_prior.weakness["PromotedC"]

    # After accumulating many neutral results, the adaptive promoted prior decays away.
    many_games = [
        dict(date=f"2026-09-{day:02d}", home="PromotedC", away="EstablishedA", goals=[1, 1], xg=[1.2, 1.2])
        for day in range(1, 21)
    ]
    late_with_prior = fit_goal_rates(prior_season + early_current + many_games, "2026-09-25", promoted_prior=0.16)
    late_no_prior = fit_goal_rates(prior_season + early_current + many_games, "2026-09-25", promoted_prior=0.0)
    early_gap = abs(with_prior.attack["PromotedC"] - no_prior.attack["PromotedC"])
    late_gap = abs(late_with_prior.attack["PromotedC"] - late_no_prior.attack["PromotedC"])
    assert late_gap < early_gap * 0.25


def test_packaged_epl_v2_artifact_matches_strict_pre_nov30_fit():
    seed = json.loads((Path(__file__).parent / "src/models/epl_training_dec06.json").read_text())
    packaged = ClubGoalsCandidate.load(GOALS_MODEL_PATH, competition="epl2026")
    raw = json.loads(GOALS_MODEL_PATH.read_text())
    assert raw["version"] == "prediction-epl-elo-xg-v2"
    assert raw["last_training_date"] == "2026-11-29"

    refit = fit_goal_rates(seed["rows"], "2026-11-30")
    assert packaged.rates.attack.keys() == refit.attack.keys()
    for team in ("Arsenal", "Liverpool", "Manchester City", "Coventry City", "Hull City"):
        np.testing.assert_allclose(packaged.rates(team, "Everton"), refit(team, "Everton"), rtol=1e-9, atol=1e-9)


def test_is_application_club_model_recognizes_both_v1_and_v2_versions():
    for v in (
        CLUB_MARKET_ONLY_VERSION,
        CLUB_MARKET_ONLY_LEGACY_VERSION,
        CLUB_MARKET_GOAL_SHAPE_VERSION,
        CLUB_MARKET_GOAL_SHAPE_LEGACY_VERSION,
        CLUB_GOALS_ONLY_VERSION,
        CLUB_GOALS_ONLY_LEGACY_VERSION,
        CLUB_GOALS_NATIVE_VERSION,
        CLUB_GOALS_NATIVE_LEGACY_VERSION,
    ):
        assert is_application_club_model(v, "epl2026")
    assert is_application_club_model(CLUB_MARKET_ONLY_VERSION, "ucl2026")
    assert is_application_club_model(CLUB_MARKET_ONLY_LEGACY_VERSION, "ucl2026")
