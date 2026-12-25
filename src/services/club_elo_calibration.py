"""Calibrate ClubElo probabilities while retaining the selected result and score tip."""
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
from scipy.special import expit

from src.services.club_forecast_candidate import reweight


@dataclass(frozen=True)
class EloParameters:
    home: float
    scale: float
    draw_intercept: float
    draw_slope: float

    def probabilities(self, home, away):
        gap = (np.asarray(home, dtype=float) - np.asarray(away, dtype=float) + self.home) / 100.
        draw = expit(self.draw_intercept - self.draw_slope * np.abs(gap))
        home = (1. - draw) * expit(self.scale * gap)
        return np.stack((home, draw, 1. - draw - home), axis=-1)


UCL_ELO_VERSION = 'prediction-ucl-elo-calibrated-v1'
UCL_ELO_AVAILABLE_AT = datetime(2026, 12, 4, tzinfo=timezone.utc)
# Frozen from the 2024-06-02 training cutoff in the dated ClubElo backtest.
UCL_ELO_PARAMETERS = EloParameters(home=53.58251886846319, scale=0.8790555842864232,
                                  draw_intercept=-0.7896465063682623, draw_slope=0.3582302495991676)
UCL_ELO_REFIT_VERSION = 'prediction-ucl-elo-calibrated-v2'
UCL_ELO_REFIT_AVAILABLE_AT = datetime(2026, 12, 8, 12, 35, tzinfo=timezone.utc)
UCL_ELO_VERSIONS = (UCL_ELO_VERSION, UCL_ELO_REFIT_VERSION)
# Refit on 322 verified UCL fixtures through 2025-12-10. See the engine lab's dated calibration report.
UCL_ELO_REFIT_PARAMETERS = EloParameters(home=59.524646820397436, scale=0.7576663021307486,
                                        draw_intercept=-0.9841924022867308, draw_slope=0.35491411595142486)


def _max_share(base_gaps, target_gaps):
    outranked = target_gaps < 0.
    crossings = base_gaps[outranked] / (base_gaps[outranked] - target_gaps[outranked])
    return min(1., .99 * min(crossings, default=2.))


def preserve_tips(engine, matrix, baseline, target):
    before = engine.calculate_expected_points_vectorized(matrix, top_n=36)
    after = engine.calculate_expected_points_vectorized(reweight(matrix, target), top_n=36)
    baseline_points = before['xP'].to_numpy()
    target_points = after.set_index('Tipp').loc[before['Tipp'], 'xP'].to_numpy()
    top_score, winner = before.iloc[0]['Tipp'], baseline.argmax()
    share = min(_max_share(baseline[winner] - baseline, target[winner] - target),
                _max_share(baseline_points[0] - baseline_points, target_points[0] - target_points))
    adjusted = baseline + share * (target - baseline)
    recalculated = engine.calculate_expected_points_vectorized(reweight(matrix, adjusted), top_n=1)
    if adjusted.argmax() != winner or recalculated.iloc[0]['Tipp'] != top_score:
        return baseline, 0., top_score
    return adjusted, share, top_score
