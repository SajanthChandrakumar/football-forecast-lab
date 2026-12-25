"""Portable inference and score reweighting for the experimental club model."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.special import expit, softmax
from scipy.stats import skellam

from src.constants import TEAM_MAPPING

FEATURES = (
    'market_home_vs_away', 'market_draw_vs_away', 'has_odds', 'elo_logit',
    'has_elo', 'points_diff', 'goals_diff', 'form_games_home', 'form_games_away',
    'is_world_cup', 'is_champions_league',
)
VERSION = 'prediction-club-stage-v1'
MODEL_PATH = Path(__file__).resolve().parents[1] / 'models' / 'club_two_stage_nov08.json'
GOALS_MODEL_PATH = MODEL_PATH.with_name('epl_elo_xg_v2.json')
LEGACY_GOALS_MODEL_PATH = MODEL_PATH.with_name('epl_elo_xg_dec01.json')
UCL_GOALS_MODEL_PATH = MODEL_PATH.with_name('ucl_goals_dec07.json')
UCL_GOALS_MODEL_VERSION = 'prediction-ucl-goals-v1'
EPL_GOALS_MODEL_VERSIONS = ('prediction-epl-elo-xg-v1', 'prediction-epl-elo-xg-v2')


def features(comp, odds, elo, form):
    if comp not in ('wc2026', 'epl2026', 'ucl2026'):
        raise ValueError('Unknown competition')
    if odds is None:
        market = [0., 0., 0.]
    else:
        if len(odds) != 3 or not all(math.isfinite(v) and v > 1 for v in odds):
            raise ValueError('Expected three decimal odds above 1')
        market = [math.log(odds[2] / odds[0]), math.log(odds[2] / odds[1]), 1.]
    if elo is not None and not 0 < elo < 1:
        raise ValueError('Expected Elo home share between zero and one')
    pts, gd, nh, na = form
    if not all(math.isfinite(v) for v in form) or not all(v == int(v) and 0 <= v <= 5 for v in (nh, na)):
        raise ValueError('Expected finite form values and counts from 0 through 5')
    return market + [math.log(elo / (1 - elo)) if elo is not None else 0., float(elo is not None),
                     pts if nh and na else 0., gd if nh and na else 0., nh, na,
                     float(comp == 'wc2026'), float(comp == 'ucl2026')]


def outcome_grid(matrix):
    h = np.array(matrix.index, dtype=int)[:, None]
    a = np.array(matrix.columns, dtype=int)[None, :]
    return np.where(h > a, 0, np.where(h == a, 1, 2))


def reweight(matrix, probabilities):
    grid = matrix.to_numpy(dtype=float)
    bins = outcome_grid(matrix)
    if not np.isfinite(grid).all() or (grid < 0).any() or not np.isclose(grid.sum(), 1., atol=1e-6):
        raise ValueError('Invalid score grid')
    totals = np.bincount(bins.ravel(), weights=grid.ravel(), minlength=3)
    if (totals <= 0).any():
        raise ValueError('Cannot redistribute into an empty outcome')
    target = np.asarray(probabilities, dtype=float)
    if target.shape != (3,) or not np.isfinite(target).all() or (target < 0).any() or not np.isclose(target.sum(), 1.):
        raise ValueError('Expected 1X2 probabilities')
    return pd.DataFrame(grid * (target / totals)[bins], index=matrix.index, columns=matrix.columns)


def score_outcome(score):
    home, away = map(int, score.split(':'))
    return 0 if home > away else 2 if away > home else 1


@dataclass(frozen=True)
class ClubForecastCandidate:
    draw: tuple[float, ...]
    home: tuple[float, ...]
    inverse_temperature: float
    training_completed_at: datetime
    fingerprint: str
    version = VERSION

    @classmethod
    def load(cls, path=MODEL_PATH):
        content = Path(path).read_bytes()
        model = json.loads(content)
        if model['version'] != VERSION or tuple(model['features']) != FEATURES:
            raise ValueError('Unexpected club candidate schema')
        draw, home = (tuple(float(v) for v in model[key]) for key in ('draw', 'home'))
        scale = float(model['inverse_temperature'])
        if (len(draw) != len(FEATURES) + 1 or len(home) != len(draw)
            or not all(math.isfinite(v) for v in (*draw, *home, scale)) or scale <= 0):
            raise ValueError('Invalid club candidate weights')
        trained_until = datetime.fromisoformat(model['trained_until'])
        if trained_until.utcoffset() is None:
            raise ValueError('Club candidate training date requires a timezone')
        return cls(draw, home, scale, trained_until + timedelta(hours=4), hashlib.sha256(content).hexdigest())

    def probabilities(self, competition, odds, elo_share, form):
        inputs = [1., *features(competition, odds, elo_share, form)]
        draw, home = map(float, expit(np.asarray([self.draw, self.home]) @ inputs))
        p = np.array([(1 - draw) * home, draw, (1 - draw) * (1 - home)])
        return softmax(np.log(np.maximum(p, np.finfo(float).tiny)) * self.inverse_temperature).tolist()


@dataclass(frozen=True)
class GoalRates:
    base_home: float
    base_away: float
    attack: dict[str, float]
    weakness: dict[str, float]
    hosting: dict[str, float]

    def __call__(self, home, away):
        effect = self.hosting.get(home, 0.)
        return (
            float(np.exp(self.base_home + self.attack.get(home, 0.) + self.weakness.get(away, 0.) + effect)),
            float(np.exp(self.base_away + self.attack.get(away, 0.) + self.weakness.get(home, 0.) - effect)),
        )


@dataclass(frozen=True)
class ClubGoalsCandidate:
    rates: GoalRates
    available_at: datetime
    fingerprint: str
    competition: str = 'epl2026'
    version = 'prediction-epl-elo-xg-v1'

    @classmethod
    def load(cls, path=GOALS_MODEL_PATH, *, competition='epl2026'):
        content = Path(path).read_bytes()
        model = json.loads(content)
        allowed = EPL_GOALS_MODEL_VERSIONS if competition == 'epl2026' else (UCL_GOALS_MODEL_VERSION,)
        if model['version'] not in allowed or model['competition'] != competition:
            raise ValueError('Unexpected goal model schema')
        rates = GoalRates(**model['rates'])
        if (not rates.attack or rates.attack.keys() != rates.weakness.keys() or rates.hosting.keys() - rates.attack.keys()
            or not all(math.isfinite(value) for value in (
                rates.base_home, rates.base_away, *rates.attack.values(), *rates.weakness.values(), *rates.hosting.values()
            ))):
            raise ValueError('Invalid team goal rates')
        available = datetime.fromisoformat(model['available_at'])
        if available.utcoffset() is None:
            raise ValueError('Goal model date requires a timezone')
        return cls(rates, available, hashlib.sha256(content).hexdigest(), competition)

    def expected_goals(self, home, away):
        def rated_name(name):
            if name in self.rates.attack:
                return name
            canonical = TEAM_MAPPING.get(name, name)
            matches = [team for team in self.rates.attack if TEAM_MAPPING.get(team, team) == canonical]
            return matches[0] if len(matches) == 1 else None

        home, away = rated_name(home), rated_name(away)
        if home is None or away is None or home == away:
            return None
        return self.rates(home, away)

    @staticmethod
    def outcomes(rates):
        return np.array([skellam.sf(0, *rates), skellam.pmf(0, *rates), skellam.cdf(-1, *rates)])

    def probabilities(self, home, away):
        rates = self.expected_goals(home, away)
        return self.outcomes(rates) if rates is not None else None
