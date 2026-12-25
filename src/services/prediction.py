"""Shared, competition-aware prediction pipeline.

The public routes used to each carry a slightly different copy of the odds,
Elo, score-matrix, and knockout logic.  This module is the single boundary for
those calculations.  It deliberately keeps provider I/O outside the service:
callers pass the latest trusted inputs and receive a serialisable prediction.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Mapping

import numpy as np
import pandas as pd
from scipy.stats import poisson

from src.competitions import competition_document_id, find_competition_document, get_competition
from src.math_engine import CLUB_DC_POLICY, CLUB_DC_RHO, LEGACY_DC_POLICY, LEGACY_DC_RHO, MathEngine
from src.services.club_elo_calibration import (
    UCL_ELO_AVAILABLE_AT, UCL_ELO_PARAMETERS, UCL_ELO_REFIT_AVAILABLE_AT, UCL_ELO_REFIT_PARAMETERS,
    UCL_ELO_REFIT_VERSION, UCL_ELO_VERSION, UCL_ELO_VERSIONS, preserve_tips,
)
from src.services.club_forecast_candidate import (
    GOALS_MODEL_PATH, UCL_GOALS_MODEL_PATH, UCL_GOALS_MODEL_VERSION, ClubForecastCandidate, ClubGoalsCandidate,
    reweight, score_outcome,
)
from src.services.snapshots import normalize_status, select_t15_snapshot, parse_time
from src.services.ucl_providers import compose_match_sources
from src.services.source_freshness import source_status as fresh_source_status


VALID_STAGES = {"league", "playoff", "round_of_16", "quarterfinal", "semifinal", "final"}
VALID_LEGS = {"single", "first", "second"}
SCORE_RE = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*$")
MODEL_VERSION = "prediction-v1"
CLUB_MODEL_VERSION = "prediction-club-v2"
CLUB_MARKET_VERSION = "prediction-club-market-v1"
CLUB_MARKET_ONLY_LEGACY_VERSION = "prediction-club-market-only-v1"
CLUB_MARKET_ONLY_VERSION = "prediction-club-market-only-v2"
CLUB_MARKET_GOAL_SHAPE_LEGACY_VERSION = "prediction-epl-market-goals-shape-v1"
CLUB_MARKET_GOAL_SHAPE_VERSION = "prediction-epl-market-goals-shape-v2"
CLUB_MARKET_MODEL_VERSIONS = (
    CLUB_MARKET_ONLY_VERSION,
    CLUB_MARKET_GOAL_SHAPE_VERSION,
    CLUB_MARKET_ONLY_LEGACY_VERSION,
    CLUB_MARKET_GOAL_SHAPE_LEGACY_VERSION,
)
CLUB_GOALS_ONLY_LEGACY_VERSION = "prediction-epl-goals-xg-v1"
CLUB_GOALS_ONLY_VERSION = "prediction-epl-goals-xg-v2"
CLUB_GOALS_NATIVE_LEGACY_VERSION = "prediction-epl-goals-xg-native-v1"
CLUB_GOALS_NATIVE_VERSION = "prediction-epl-goals-xg-native-v2"
CLUB_GOALS_MODEL_VERSIONS = (
    CLUB_GOALS_ONLY_VERSION,
    CLUB_GOALS_NATIVE_VERSION,
    CLUB_GOALS_ONLY_LEGACY_VERSION,
    CLUB_GOALS_NATIVE_LEGACY_VERSION,
)


@lru_cache(maxsize=2)
def _application_goals_candidate(competition):
    path = UCL_GOALS_MODEL_PATH if competition == "ucl2026" else GOALS_MODEL_PATH
    return ClubGoalsCandidate.load(path, competition=competition)


def is_application_club_model(version, competition) -> bool:
    comp = get_competition(competition).id
    return version == CLUB_MODEL_VERSION or (
        comp == "epl2026" and version in (*CLUB_MARKET_MODEL_VERSIONS, *CLUB_GOALS_MODEL_VERSIONS)
    ) or (
        comp == "ucl2026"
        and version in (*UCL_ELO_VERSIONS, CLUB_MARKET_ONLY_VERSION, CLUB_MARKET_ONLY_LEGACY_VERSION, UCL_GOALS_MODEL_VERSION)
    )


def infer_stage(round_name: Any) -> str:
    """Map provider round labels onto the stable prediction context enum."""
    text = str(round_name or "").lower().replace("-", " ")
    if "round of 16" in text or "r16" in text:
        return "round_of_16"
    if "quarter" in text:
        return "quarterfinal"
    if "semi" in text:
        return "semifinal"
    if text.strip() == "final" or text.endswith(" final"):
        return "final"
    if "playoff" in text or "knockout" in text:
        return "playoff"
    return "league"


def _score_pair(value: Any) -> tuple[int, int] | None:
    if isinstance(value, str):
        match = SCORE_RE.fullmatch(value)
        if match:
            return int(match.group(1)), int(match.group(2))
    if isinstance(value, (tuple, list)) and len(value) == 2:
        try:
            home, away = int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return None
        if home >= 0 and away >= 0:
            return home, away
    if isinstance(value, Mapping):
        for keys in (("home", "away"), ("home_score", "away_score")):
            if all(key in value for key in keys):
                try:
                    home, away = int(value[keys[0]]), int(value[keys[1]])
                except (TypeError, ValueError):
                    return None
                if home >= 0 and away >= 0:
                    return home, away
    return None


@dataclass(frozen=True)
class MatchContext:
    competition: str = "wc2026"
    stage: str = "league"
    tie_id: str | None = None
    leg: str = "single"
    first_leg_score: str | None = None
    first_leg_home_score: int | None = None
    first_leg_away_score: int | None = None
    score_90: str | None = None
    score_aet: str | None = None
    shootout_winner: str | None = None
    extra_time_eligible: bool = False
    commence_time: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_match_context(value: Mapping[str, Any] | MatchContext | None = None, *, competition=None) -> MatchContext:
    """Normalize provider/archive context and reject unknown stage/leg values."""
    if isinstance(value, MatchContext):
        return value
    raw = dict(value or {})
    nested = raw.get("match_context")
    if isinstance(nested, Mapping):
        merged = dict(nested)
        merged.update({key: val for key, val in raw.items() if key != "match_context"})
        raw = merged
    comp = get_competition(competition or raw.get("competition")).id
    stage = raw.get("stage") or infer_stage(raw.get("round"))
    if stage == "league" and raw.get("is_ko_phase"):
        stage = "playoff"
    leg = raw.get("leg") or "single"
    if stage not in VALID_STAGES:
        raise ValueError(f"Unknown match stage: {stage}")
    if leg not in VALID_LEGS:
        raise ValueError(f"Unknown match leg: {leg}")

    first = _score_pair(raw.get("first_leg_score"))
    if first is None:
        first_home = raw.get("first_leg_home_score", raw.get("first_leg_home"))
        first_away = raw.get("first_leg_away_score", raw.get("first_leg_away"))
        if first_home is not None and first_away is not None:
            first = _score_pair((first_home, first_away))
    first_score = raw.get("first_leg_score")
    if first is not None:
        first_score = f"{first[0]}:{first[1]}"
    return MatchContext(
        competition=comp,
        stage=stage,
        tie_id=str(raw["tie_id"]) if raw.get("tie_id") is not None else None,
        leg=leg,
        first_leg_score=first_score,
        first_leg_home_score=first[0] if first else None,
        first_leg_away_score=first[1] if first else None,
        score_90=raw.get("score_90"),
        score_aet=raw.get("score_aet"),
        shootout_winner=raw.get("shootout_winner"),
        extra_time_eligible=bool(raw.get("extra_time_eligible", raw.get("is_ko", False))),
        commence_time=raw.get("commence_time"),
    )


def extra_time_eligible_for_score(context: MatchContext | Mapping[str, Any], home_score: int, away_score: int) -> bool:
    """Return whether a 90-minute cell advances to extra time."""
    ctx = build_match_context(context)
    if ctx.leg == "first":
        return False
    if ctx.competition == "wc2026" and ctx.extra_time_eligible:
        return home_score == away_score
    if ctx.stage == "final":
        return home_score == away_score
    if ctx.leg != "second" or ctx.first_leg_home_score is None or ctx.first_leg_away_score is None:
        return False
    return ctx.first_leg_home_score + home_score == ctx.first_leg_away_score + away_score


def _matrix_copy(matrix: pd.DataFrame) -> pd.DataFrame:
    result = matrix.astype(float).copy()
    total = float(result.to_numpy().sum())
    if total <= 0:
        raise ValueError("Score matrix has no probability mass")
    return result / total


def build_aet_distribution(
    score_matrix: pd.DataFrame,
    xg_home: float,
    xg_away: float,
    context: MatchContext | Mapping[str, Any],
) -> pd.DataFrame:
    """Conditionally convolve aggregate-tie cells with independent 30-minute Poisson increments.

    The returned matrix keeps the 90-minute dimensions.  Poisson tails outside
    those dimensions are folded out by conditioning each triggered cell on the
    representable score range; this preserves an exactly normalized matrix and
    leaves every non-trigger 90-minute cell untouched.
    """
    base = _matrix_copy(score_matrix)
    ctx = build_match_context(context)
    labels_home = list(base.index)
    labels_away = list(base.columns)
    try:
        home_values = [int(label) for label in labels_home]
        away_values = [int(label) for label in labels_away]
    except (TypeError, ValueError) as exc:
        raise ValueError("Score matrix labels must be integer goals") from exc
    output = np.zeros_like(base.to_numpy(dtype=float))
    max_home = len(labels_home) - 1
    max_away = len(labels_away) - 1
    inc_home = np.asarray(poisson.pmf(np.arange(max_home + 1), max(0.0, float(xg_home) / 3.0)))
    inc_away = np.asarray(poisson.pmf(np.arange(max_away + 1), max(0.0, float(xg_away) / 3.0)))
    for row, home in enumerate(home_values):
        for col, away in enumerate(away_values):
            probability = float(base.iloc[row, col])
            if probability <= 0:
                continue
            if not extra_time_eligible_for_score(ctx, home, away):
                output[row, col] += probability
                continue
            weights = []
            cells = []
            for add_home, p_home in enumerate(inc_home):
                for add_away, p_away in enumerate(inc_away):
                    target_home, target_away = home + add_home, away + add_away
                    if target_home <= max_home and target_away <= max_away:
                        cells.append((target_home, target_away))
                        weights.append(float(p_home * p_away))
            total = sum(weights)
            if total <= 0:
                output[row, col] += probability
                continue
            for (target_home, target_away), weight in zip(cells, weights):
                output[target_home, target_away] += probability * weight / total
    result = pd.DataFrame(output, index=base.index, columns=base.columns)
    result.index.name = base.index.name
    result.columns.name = base.columns.name
    return result / float(result.to_numpy().sum())


def advancement_probabilities(context: MatchContext | Mapping[str, Any], home_score: int, away_score: int) -> dict[str, float]:
    """Return advancement probabilities; penalties are never put into SRF scores."""
    ctx = build_match_context(context)
    if extra_time_eligible_for_score(ctx, home_score, away_score):
        return {"home": 0.5, "away": 0.5}
    if ctx.stage == "league":
        return {"home": 0.0, "away": 0.0}
    if home_score > away_score:
        return {"home": 1.0, "away": 0.0}
    if away_score > home_score:
        return {"home": 0.0, "away": 1.0}
    return {"home": 0.5, "away": 0.5}


def pool_lambda(user_points: int, leader_points: int, remaining_srf_max_points: int) -> float:
    remaining = max(1, int(remaining_srf_max_points))
    return min(0.6, 0.6 * max(0, int(leader_points) - int(user_points)) / remaining)


def _field_counts(value: Mapping[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(value, Mapping) or not value:
        return None
    clean: dict[str, int] = {}
    for tip, count in value.items():
        if not isinstance(tip, str) or SCORE_RE.fullmatch(tip) is None:
            return None
        if isinstance(count, bool) or not isinstance(count, (int, np.integer)) or int(count) < 0:
            return None
        clean[tip.strip()] = int(count)
    return clean if sum(clean.values()) > 0 else None


def pool_tip_from_field(
    score_matrix: pd.DataFrame,
    field_counts: Mapping[str, Any] | None,
    user_points: int,
    leader_points: int,
    remaining_srf_max_points: int,
    *,
    is_ko_phase: bool = False,
) -> dict[str, Any]:
    """Choose the pool tip from a manually entered opponent field."""
    counts = _field_counts(field_counts)
    if counts is None:
        return {"tip": None, "status": "unavailable", "field_count": 0, "lambda": None}
    matrix = _matrix_copy(score_matrix)
    lam = pool_lambda(user_points, leader_points, remaining_srf_max_points)
    total_count = sum(counts.values())
    opponent_tips = [(tip, count) for tip, count in counts.items() if count]
    candidates = []
    for home in range(6):
        for away in range(6):
            candidate = f"{home}:{away}"
            expected = 0.0
            expected_sq = 0.0
            for row_label in matrix.index:
                for col_label in matrix.columns:
                    probability = float(matrix.loc[row_label, col_label])
                    actual_home, actual_away = int(row_label), int(col_label)
                    candidate_points = MathEngine.calculate_actual_points(candidate, f"{actual_home}:{actual_away}", is_ko_phase)
                    opponents = sum(
                        count * MathEngine.calculate_actual_points(tip, f"{actual_home}:{actual_away}", is_ko_phase)
                        for tip, count in opponent_tips
                    ) / total_count
                    advantage = candidate_points - opponents
                    expected += probability * advantage
                    expected_sq += probability * advantage * advantage
            std = math.sqrt(max(0.0, expected_sq - expected * expected))
            candidates.append({
                "tip": candidate,
                "expected_advantage": expected,
                "std_advantage": std,
                "pool_score": expected + lam * std,
            })
    best = max(candidates, key=lambda item: (item["pool_score"], -int(item["tip"].split(":")[0]), -int(item["tip"].split(":")[1])))
    return {
        **best,
        "status": "available",
        "field_count": total_count,
        "lambda": lam,
        "candidates": candidates,
    }


def _safe_odds(value: Mapping[str, Any] | None) -> dict[str, float] | None:
    if not isinstance(value, Mapping):
        return None
    if value.get("status") in {"failed", "unavailable"}:
        return None
    source = value.get("odds") if isinstance(value.get("odds"), Mapping) else value
    try:
        result = {key: float(source[key]) for key in ("home", "draw", "away")}
        if any(not math.isfinite(item) or item <= 1.0 for item in result.values()):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    for key in ("over25", "under25"):
        if key in source:
            try:
                value_float = float(source[key])
            except (TypeError, ValueError):
                continue
            if math.isfinite(value_float) and value_float > 1.0:
                result[key] = value_float
    return result


def _safe_elo(value: Mapping[str, Any] | None) -> dict[str, float] | None:
    if not isinstance(value, Mapping):
        return None
    if value.get("status") in {"failed", "unavailable"}:
        return None
    source = value.get("elo") if isinstance(value.get("elo"), Mapping) else value
    keys = (("home_rating", "away_rating"), ("home", "away"))
    for home_key, away_key in keys:
        if home_key in source and away_key in source:
            try:
                home, away = float(source[home_key]), float(source[away_key])
            except (TypeError, ValueError):
                continue
            if all(math.isfinite(item) for item in (home, away)):
                return {"home_rating": home, "away_rating": away}
    return None


def _source_metadata(
    value: Mapping[str, Any] | None,
    *,
    default_source: str,
    default_observed_at: str | None,
) -> tuple[str, str, Any, dict[str, Any]]:
    """Read source metadata without letting numeric input cleaning discard it."""
    if not isinstance(value, Mapping):
        return default_source, "fresh", default_observed_at, {}
    nested = value.get("provenance")
    provenance = dict(nested) if isinstance(nested, Mapping) else {}
    source = value.get("source") or provenance.get("source") or default_source
    status = normalize_status(value.get("status"), default="fresh")
    observed_at = value.get("observed_at") or provenance.get("observed_at") or default_observed_at
    return str(source), str(status), observed_at, provenance


def _matrix_dict(matrix: pd.DataFrame) -> dict[str, dict[str, float]]:
    return {
        str(row): {str(col): float(matrix.loc[row, col]) for col in matrix.columns}
        for row in matrix.index
    }


def _matrix_outcome_probabilities(matrix: pd.DataFrame) -> dict[str, float]:
    values = matrix.to_numpy(dtype=float)
    return {
        "home": float(np.tril(values, -1).sum()),
        "draw": float(np.diag(values).sum()),
        "away": float(np.triu(values, 1).sum()),
    }


class PredictionService:
    """Build model and pool predictions from already-collected inputs."""

    def __init__(self, math_engine, *, model_version: str = MODEL_VERSION,
                 club_candidate: ClubForecastCandidate | None = None, club_market_first: bool = False,
                 club_goals_candidate: ClubGoalsCandidate | None = None, club_market_only: bool = False,
                 club_goals_only: bool = False, calibrate_ucl_elo: bool = False,
                 club_power_margin: bool | None = None, club_rho: float | None = None):
        if sum((club_market_first, club_market_only, club_candidate is not None)) > 1:
            raise ValueError("Select one club forecast experiment")
        if club_goals_only and club_goals_candidate is None:
            raise ValueError("The goals-only experiment requires a goal model")
        self.math_engine = math_engine
        self.model_version = model_version
        self.club_candidate = club_candidate
        self.club_market_version = (CLUB_MARKET_ONLY_VERSION if club_market_only else
                                    CLUB_MARKET_VERSION if club_market_first else None)
        self.club_goals_candidate = club_goals_candidate
        self.club_goals_fallback = None
        self.club_goals_only = club_goals_only
        self.calibrate_ucl_elo = calibrate_ucl_elo
        self.club_power_margin = club_market_only if club_power_margin is None else bool(club_power_margin)
        self._explicit_club_rho = club_rho is not None and not (club_market_only or calibrate_ucl_elo)
        self.club_rho = (
            CLUB_DC_RHO if (club_rho is None and (club_market_only or calibrate_ucl_elo))
            else (LEGACY_DC_RHO if club_rho is None else float(club_rho))
        )

    @classmethod
    def for_competition(cls, math_engine, competition, cache_collection=None):
        """Select the application model while keeping the lab's baseline reproducible."""
        comp = get_competition(competition).id
        if comp == "epl2026":
            from src.services.epl_model_refresh import cached_epl_candidate
            packaged = _application_goals_candidate(comp)
            updated = cached_epl_candidate(cache_collection)
            service = cls(math_engine, club_market_only=True, club_goals_candidate=updated or packaged,
                          club_goals_only=True, club_power_margin=True, club_rho=CLUB_DC_RHO)
            service.club_goals_fallback = packaged if updated is not None else None
            return service
        if comp == "ucl2026":
            return cls(math_engine, club_market_only=True, calibrate_ucl_elo=True,
                       club_goals_candidate=_application_goals_candidate(comp), club_goals_only=True,
                       club_power_margin=True, club_rho=CLUB_DC_RHO)
        return cls(math_engine)

    def model_version_for(self, competition=None) -> str:
        """Resolve the current version per competition without changing legacy callers."""
        if self.model_version != MODEL_VERSION:
            return self.model_version
        return CLUB_MODEL_VERSION if get_competition(competition).is_club_competition else MODEL_VERSION

    @staticmethod
    def _dc_policy(competition) -> str:
        return CLUB_DC_POLICY if get_competition(competition).is_club_competition else LEGACY_DC_POLICY

    def _regulation_distribution(self, odds, elo, competition, *, use_power_margin: bool = False, use_club_rho: bool = False):
        """Build the shared regulation-time distribution used by prediction and capture."""
        is_club = get_competition(competition).is_club_competition
        use_power = bool(use_power_margin and self.club_power_margin and is_club)
        model = self._probabilities(odds, elo, use_power_margin=use_power)
        if model is None:
            return None
        model_probabilities, details = model
        prob_over25 = None
        if odds and "over25" in odds and "under25" in odds:
            raw_over, raw_under = 1.0 / odds["over25"], 1.0 / odds["under25"]
            prob_over25 = raw_over / (raw_over + raw_under)
        policy = self._dc_policy(competition)
        rho = self.club_rho if (is_club and (use_club_rho or self._explicit_club_rho)) else LEGACY_DC_RHO
        xg_home, xg_away = self.math_engine.derive_xg_from_odds(
            model_probabilities["home"], model_probabilities["draw"], model_probabilities["away"],
            prob_over25, rho=rho, dc_policy=policy,
        )
        base_matrix = self.math_engine.generate_exact_score_matrix(
            xg_home, xg_away, max_goals=10, rho=rho, dc_policy=policy,
        )
        display_probabilities = (
            _matrix_outcome_probabilities(base_matrix)
            if get_competition(competition).is_club_competition
            else model_probabilities
        )
        return display_probabilities, details, float(xg_home), float(xg_away), base_matrix

    def regulation_distribution(self, odds=None, elo=None, competition=None):
        """Expose the exact base matrix shared by club prediction and simulation."""
        comp = get_competition(competition)
        return self._regulation_distribution(_safe_odds(odds), _safe_elo(elo), comp)

    def _probabilities(
        self,
        odds: dict[str, float] | None,
        elo: dict[str, float] | None,
        *,
        use_power_margin: bool = False,
    ) -> tuple[dict[str, float], dict[str, Any]] | None:
        if odds is not None:
            remove_fn = self.math_engine.remove_margin_power if use_power_margin else self.math_engine.remove_margin
            true_probs = remove_fn(odds["home"], odds["draw"], odds["away"])
            if elo is not None:
                elo_share = self.math_engine.get_elo_probability(elo["home_rating"], elo["away_rating"])
                win_loss = true_probs["home"] + true_probs["away"]
                if win_loss <= 0:
                    return None
                probabilities = {
                    "home": (true_probs["home"] / win_loss * 0.7 + elo_share * 0.3) * win_loss,
                    "draw": true_probs["draw"],
                    "away": (true_probs["away"] / win_loss * 0.7 + (1.0 - elo_share) * 0.3) * win_loss,
                }
                return probabilities, {"true_probs": true_probs, "elo_share": elo_share}
            return true_probs, {"true_probs": true_probs}
        if elo is not None:
            elo_share = self.math_engine.get_elo_probability(elo["home_rating"], elo["away_rating"])
            difference = abs(elo["home_rating"] - elo["away_rating"])
            draw = max(0.18, 0.28 - difference / 10000.0)
            return {
                "home": elo_share * (1.0 - draw),
                "draw": draw,
                "away": (1.0 - elo_share) * (1.0 - draw),
            }, {"true_probs": None, "elo_share": elo_share}
        return None

    def evaluation_probabilities(
        self,
        odds: Mapping[str, Any] | None,
        elo: Mapping[str, Any] | None,
        competition=None,
    ) -> dict[str, dict[str, float]] | None:
        """Return model, no-margin market, and pure Elo 1X2 vectors."""
        clean_odds, clean_elo = _safe_odds(odds), _safe_elo(elo)
        if clean_odds is None or clean_elo is None:
            return None
        comp = get_competition(competition)
        if comp.is_club_competition:
            distribution = self._regulation_distribution(clean_odds, clean_elo, comp)
            model = (distribution[0], distribution[1]) if distribution else None
        else:
            model = self._probabilities(clean_odds, clean_elo)
        market = self._probabilities(clean_odds, None)
        elo_only = self._probabilities(None, clean_elo)
        if model is None or market is None or elo_only is None:
            return None
        return {
            "model": model[0],
            "market": market[0],
            "elo": elo_only[0],
        }

    def predict(
        self,
        *,
        odds: Mapping[str, Any] | None,
        elo: Mapping[str, Any] | None,
        competition=None,
        context: Mapping[str, Any] | MatchContext | None = None,
        field_counts: Mapping[str, Any] | None = None,
        user_points: int = 0,
        leader_points: int = 0,
        remaining_srf_max_points: int = 1,
        observed_at: str | None = None,
        provenance: Mapping[str, Any] | None = None,
        candidate_form: tuple[float, float, int, int] | None = None,
        candidate_teams: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        comp = get_competition(competition or (context or {}).get("competition") if isinstance(context, Mapping) else competition)
        ctx = build_match_context(context, competition=comp)
        clean_odds, clean_elo = _safe_odds(odds), _safe_elo(elo)
        odds_source, odds_status, odds_observed_at, odds_provenance = _source_metadata(
            odds,
            default_source="odds_api",
            default_observed_at=observed_at,
        )
        elo_source, elo_status, elo_observed_at, elo_provenance = _source_metadata(
            elo,
            default_source="elo",
            default_observed_at=None,
        )
        effective_observed_at = observed_at or odds_observed_at or elo_observed_at
        if effective_observed_at is None:
            effective_observed_at = datetime.now(timezone.utc).isoformat()
        if comp.is_club_competition:
            odds_status = fresh_source_status(odds_status, odds_observed_at, now=datetime.now(timezone.utc))
            elo_status = fresh_source_status(elo_status, elo_observed_at, now=datetime.now(timezone.utc))
        score_90_pair = _score_pair(ctx.score_90)
        eligible = (
            extra_time_eligible_for_score(ctx, *score_90_pair)
            if score_90_pair is not None
            else ctx.extra_time_eligible
        )
        market_only = self.club_market_version == CLUB_MARKET_ONLY_VERSION
        trained_candidate = self.club_candidate is not None and candidate_form is not None and clean_elo is not None
        usable = False
        if ((self.club_market_version or trained_candidate) and comp.is_club_competition
                and ctx.stage == "league" and not eligible and clean_odds is not None):
            try:
                decision_at = parse_time(effective_observed_at)
                kickoff = parse_time(ctx.commence_time)
                odds_timely = parse_time(odds_observed_at) <= decision_at <= kickoff - timedelta(minutes=15)
                elo_timely = market_only or clean_elo is None or parse_time(elo_observed_at) <= decision_at
                usable = odds_timely and elo_timely and (
                    self.club_market_version is not None or self.club_candidate.training_completed_at <= decision_at)
            except (TypeError, ValueError):
                usable = False
        if usable and market_only:
            clean_elo = None
        source_errors = {}
        for label, payload in (("odds", odds), ("elo", elo)):
            if isinstance(payload, Mapping) and payload.get("error"):
                source_errors[label] = payload["error"]
        sources = compose_match_sources(
            clean_odds,
            clean_elo,
            observed_at=effective_observed_at,
            odds_status=odds_status,
            elo_status=elo_status,
            errors=source_errors,
        )
        source_metadata = {
            "odds": (odds_source, odds_status, odds_observed_at, odds_provenance),
            "elo": (elo_source, elo_status, elo_observed_at, elo_provenance),
        }
        source_provenance = {}
        for label, (source, status, source_observed_at, payload_provenance) in source_metadata.items():
            details = dict((sources.get("provenance") or {}).get(label) or {})
            details.update(payload_provenance)
            details.update({
                "source": source,
                "status": status,
                "observed_at": source_observed_at,
            })
            source_provenance[label] = details
        sources["provenance"] = source_provenance
        available_sources = [
            source for payload, (source, *_rest) in source_metadata.items()
            if (clean_odds if payload == "odds" else clean_elo) is not None
        ]
        sources["source"] = "+".join(available_sources) or "none"
        sources["observed_at"] = effective_observed_at
        supplied_provenance = dict(provenance or {})
        for label in source_provenance:
            extra = supplied_provenance.get(label)
            if isinstance(extra, Mapping):
                source_provenance[label].update(extra)
                source_provenance[label].update({
                    "source": source_metadata[label][0],
                    "status": source_metadata[label][1],
                    "observed_at": source_metadata[label][2],
                })
        input_provenance = {
            key: value for key, value in supplied_provenance.items()
            if key not in source_provenance
        }
        input_provenance.update(source_provenance)
        output: dict[str, Any] = {
            "status": sources["status"],
            "source_status": sources["status"],
            "source_mode": sources["source_mode"],
            "source": sources["source"],
            "observed_at": sources.get("observed_at"),
            "model_version": self.model_version_for(comp),
            "context": ctx.as_dict(),
            "input_provenance": input_provenance,
            "provenance": input_provenance,
            "source_inputs": {"odds": clean_odds, "elo": clean_elo},
            "model_tip": None,
            "top_tip": None,
            "pool_tip": None,
            "pool_status": "unavailable",
            "matrix": {},
            "score_matrix": {},
            "xp_tips": [],
            "xg_home": None,
            "xg_away": None,
            "xg": {"home": None, "away": None},
            "max_xp": 0.0,
        }
        context_dict = ctx.as_dict()
        context_dict["extra_time_eligible"] = eligible
        output["context"] = context_dict
        output.update({
            "stage": ctx.stage,
            "tie_id": ctx.tie_id,
            "leg": ctx.leg,
            "first_leg_score": ctx.first_leg_score,
            "score_90": ctx.score_90,
            "score_aet": ctx.score_aet,
            "shootout_winner": ctx.shootout_winner,
            "extra_time_eligible": eligible,
        })
        ucl_elo_eligible = False
        if (self.calibrate_ucl_elo and comp.id == "ucl2026" and ctx.stage == "league" and not eligible
                and clean_odds is None and clean_elo is not None and elo_source == "clubelo"):
            try:
                ucl_decision_at = parse_time(observed_at) if observed_at else datetime.now(timezone.utc)
                ucl_deadline = parse_time(ctx.commence_time) - timedelta(minutes=15)
                ucl_elo_eligible = (UCL_ELO_AVAILABLE_AT <= ucl_decision_at <= ucl_deadline
                                    and parse_time(elo_observed_at) <= ucl_decision_at)
            except (TypeError, ValueError):
                ucl_elo_eligible = False
        distribution = self._regulation_distribution(
            clean_odds,
            clean_elo,
            comp,
            use_power_margin=bool(usable and market_only),
            use_club_rho=bool((usable and market_only) or ucl_elo_eligible),
        )
        candidate_outcome = None
        probabilities = None
        ordering = ("home", "draw", "away")
        goals_candidate = self.club_goals_candidate
        if goals_candidate is not None and self.club_goals_fallback is not None:
            try:
                # Market shaping is as-of the selected quote, including timestamps
                # nested in odds. Quote-free predictions keep their actual decision clock.
                decision = (parse_time(effective_observed_at) if clean_odds is not None or observed_at
                            else datetime.now(timezone.utc))
                if decision < goals_candidate.available_at:
                    goals_candidate = self.club_goals_fallback
            except (TypeError, ValueError):
                goals_candidate = self.club_goals_fallback
        if distribution is None:
            if not (self.club_goals_only and comp.id == goals_candidate.competition and ctx.stage == "league"
                    and not eligible and candidate_teams):
                return output
            try:
                decision_at = parse_time(observed_at) if observed_at else datetime.now(timezone.utc)
                deadline = parse_time(ctx.commence_time) - timedelta(minutes=15)
                timely = goals_candidate.available_at <= decision_at <= deadline
            except (TypeError, ValueError):
                timely = False
            rates = goals_candidate.expected_goals(*candidate_teams) if timely else None
            if rates is None:
                return output
            probabilities = goals_candidate.outcomes(rates)
            matrix = self.math_engine.generate_exact_score_matrix(*rates, max_goals=10, rho=0.)
            distribution = dict(zip(ordering, probabilities)), {}, *rates, matrix
            ucl = comp.id == "ucl2026"
            source = "past_goals" if ucl else "goals_and_xg"
            output.update(status="fresh", source_status="fresh", source_mode="team-strength", source=source,
                          model_version=UCL_GOALS_MODEL_VERSION if ucl else CLUB_GOALS_NATIVE_VERSION,
                          observed_at=decision_at.isoformat())
            input_provenance["team_strength"] = {
                "source": source, "model_sha256": goals_candidate.fingerprint,
                "observed_at": goals_candidate.available_at.isoformat(),
            }
        probs, details, xg_home, xg_away, base_matrix = distribution
        if usable:
            if self.club_market_version:
                probabilities = [details['true_probs'][key] for key in ordering]
                output['model_version'] = self.club_market_version
                if (market_only and comp.id == "epl2026" and goals_candidate is not None
                        and goals_candidate.competition == comp.id
                        and goals_candidate.available_at <= decision_at and not {"over25", "under25"} <= clean_odds.keys()):
                    teams = candidate_teams or ((context.get("home_team"), context.get("away_team"))
                                                if isinstance(context, Mapping) else None)
                    rates = goals_candidate.expected_goals(*teams) if teams else None
                    if rates is not None:
                        base_matrix = self.math_engine.generate_exact_score_matrix(*rates, max_goals=10, rho=0.)
                        output["model_version"] = CLUB_MARKET_GOAL_SHAPE_VERSION
                        input_provenance["team_strength"] = {
                            "source": "goals_and_xg", "model_sha256": goals_candidate.fingerprint,
                            "observed_at": goals_candidate.available_at.isoformat(),
                        }
            else:
                prices = [clean_odds[key] for key in ordering]
                probabilities = self.club_candidate.probabilities(comp.id, prices, details['elo_share'], candidate_form)
                output['model_version'] = self.club_candidate.version
        if (goals_candidate is not None and comp.id == goals_candidate.competition == "epl2026"
            and ctx.stage == "league" and not eligible
            and clean_odds is None and clean_elo is not None and elo_source == "clubelo" and candidate_teams):
            try:
                decision_at = parse_time(observed_at) if observed_at else datetime.now(timezone.utc)
                deadline = parse_time(ctx.commence_time) - timedelta(minutes=15)
                usable = (parse_time(elo_observed_at) <= decision_at <= deadline
                          and goals_candidate.available_at <= decision_at)
            except (TypeError, ValueError):
                usable = False
            rates = goals_candidate.expected_goals(*candidate_teams) if usable else None
            team_probs = goals_candidate.outcomes(rates) if rates is not None else None
            if team_probs is not None:
                if self.club_goals_only:
                    base_matrix = self.math_engine.generate_exact_score_matrix(*rates, max_goals=10, rho=0.)
                    probabilities = team_probs
                    output["model_version"] = CLUB_GOALS_ONLY_VERSION
                else:
                    probabilities = .5 * (np.array([probs[key] for key in ordering]) + team_probs)
                    output["model_version"] = goals_candidate.version
                output["observed_at"] = decision_at.isoformat()
                input_provenance["team_strength"] = {
                    "source": "goals_and_xg", "model_sha256": goals_candidate.fingerprint,
                    "observed_at": goals_candidate.available_at.isoformat(),
                }
        if (self.calibrate_ucl_elo and comp.id == "ucl2026" and ctx.stage == "league" and not eligible
                and clean_odds is None and clean_elo is not None and elo_source == "clubelo"):
            try:
                decision_at = parse_time(observed_at) if observed_at else datetime.now(timezone.utc)
                deadline = parse_time(ctx.commence_time) - timedelta(minutes=15)
                timely = (UCL_ELO_AVAILABLE_AT <= decision_at <= deadline
                          and parse_time(elo_observed_at) <= decision_at)
            except (TypeError, ValueError):
                timely = False
            if timely:
                baseline = np.array([probs[key] for key in ordering])
                if decision_at >= UCL_ELO_REFIT_AVAILABLE_AT:
                    parameters, version = UCL_ELO_REFIT_PARAMETERS, UCL_ELO_REFIT_VERSION
                else:
                    parameters, version = UCL_ELO_PARAMETERS, UCL_ELO_VERSION
                target = parameters.probabilities(clean_elo["home_rating"], clean_elo["away_rating"])
                calibrated, share, _ = preserve_tips(self.math_engine, base_matrix, baseline, target)
                if share > 0:
                    base_matrix = reweight(base_matrix, calibrated)
                    probs = dict(zip(ordering, calibrated))
                if share > 0 or version == UCL_ELO_REFIT_VERSION:
                    output["model_version"] = version
                    output["observed_at"] = decision_at.isoformat()
        if probabilities is not None:
            base_matrix = reweight(base_matrix, probabilities)
            probs = dict(zip(ordering, probabilities))
            candidate_outcome = int(np.argmax(probabilities))
        if probabilities is not None or output["model_version"] in UCL_ELO_VERSIONS:
            values = base_matrix.to_numpy()
            xg_home = float(np.asarray(base_matrix.index, dtype=float) @ values.sum(axis=1))
            xg_away = float(np.asarray(base_matrix.columns, dtype=float) @ values.sum(axis=0))
        matrix = build_aet_distribution(base_matrix, xg_home, xg_away, ctx)
        is_ko = ctx.stage != "league" or (ctx.competition == "wc2026" and ctx.extra_time_eligible)
        if comp.is_club_competition:
            if candidate_outcome is None:
                xp = self.math_engine.calculate_expected_points_vectorized(matrix, is_ko_phase=is_ko)
            else:
                xp = self.math_engine.calculate_expected_points_vectorized(matrix, is_ko_phase=is_ko, top_n=36)
                xp = xp[xp['Tipp'].map(score_outcome) == candidate_outcome].head(5)
        else:
            xp = self.math_engine.calculate_expected_points(matrix, is_ko_phase=is_ko)
        model_tip = str(xp.iloc[0]["Tipp"]) if not xp.empty else None
        output.update({
            "xg_home": float(xg_home),
            "xg_away": float(xg_away),
            "xg": {"home": float(xg_home), "away": float(xg_away)},
            "matrix": _matrix_dict(matrix),
            "score_matrix": _matrix_dict(matrix),
            "score_matrix_df": matrix,
            "xp_tips": xp.to_dict(orient="records"),
            "model_tip": model_tip,
            "top_tip": model_tip,
            "max_xp": float(xp.iloc[0]["xP"]) if not xp.empty else 0.0,
            "is_ko_phase": is_ko,
            "probabilities": probs,
            "base_probabilities": details.get("true_probs"),
        })
        if comp.is_club_competition:
            output.update({
                "regulation_matrix": _matrix_dict(base_matrix),
                "matrix_basis": "regulation" if np.allclose(matrix, base_matrix) else "after_extra_time",
                "probability_basis": "regulation",
            })
        pool = pool_tip_from_field(
            matrix,
            field_counts,
            user_points,
            leader_points,
            remaining_srf_max_points,
            is_ko_phase=is_ko,
        )
        output.update({
            "pool_tip": pool.get("tip"),
            "pool_status": pool.get("status", "unavailable"),
            "pool_lambda": pool.get("lambda"),
            "pool_score": pool.get("pool_score"),
            "expected_advantage": pool.get("expected_advantage"),
            "std_advantage": pool.get("std_advantage"),
            # Keep the short metric name for old consumers; never copy the
            # pool result's generic `status` over the source status above.
            "lambda": pool.get("lambda"),
        })
        return output

    def reconstruct(
        self,
        home_team: str,
        away_team: str,
        *,
        commence_time: str | None = None,
        competition=None,
        is_ko: bool = False,
        context: Mapping[str, Any] | MatchContext | None = None,
    ) -> dict[str, Any]:
        """Rebuild a model prediction from ratings without reimplementing it.

        World Cup reconstruction retains its historical-rating fallback.  UCL
        reconstruction requires both clubs to be present in the real rating
        frame, so an absent ClubElo row remains explicitly unavailable.
        """
        comp = get_competition(competition)
        prediction_context = dict(context.as_dict() if isinstance(context, MatchContext) else (context or {}))
        prediction_context.setdefault("competition", comp.id)
        prediction_context.setdefault("stage", "playoff" if is_ko else "league")
        prediction_context.setdefault("leg", "single")
        prediction_context.setdefault("commence_time", commence_time)
        if comp.id == "wc2026":
            prediction_context.setdefault("is_ko", is_ko)
        if comp.id == "ucl2026":
            frame = getattr(self.math_engine, "elo_df", None)
            try:
                names = set(frame["team_name"].tolist())
            except Exception:
                names = set()
            home_norm = getattr(self.math_engine, "name_mapping", {}).get(home_team, home_team)
            away_norm = getattr(self.math_engine, "name_mapping", {}).get(away_team, away_team)
            if home_norm not in names or away_norm not in names:
                return self.predict(
                    odds=None,
                    elo=None,
                    competition=comp,
                    context=prediction_context,
                )
            home_rating = float(frame.loc[frame["team_name"] == home_norm, "elo_rating"].iloc[0])
            away_rating = float(frame.loc[frame["team_name"] == away_norm, "elo_rating"].iloc[0])
        else:
            home_rating = self.math_engine._get_historical_elo(home_team, self._timestamp(commence_time))
            away_rating = self.math_engine._get_historical_elo(away_team, self._timestamp(commence_time))
        result = self.predict(
            odds=None,
            elo={"home_rating": home_rating, "away_rating": away_rating},
            competition=comp,
            context=prediction_context,
        )
        matrix = result.get("score_matrix_df")
        xp = pd.DataFrame(result.get("xp_tips") or [])
        if matrix is not None and not xp.empty:
            try:
                result["bots"] = self.math_engine.compute_bot_tips(
                    score_matrix=matrix,
                    base_xp_df=xp,
                    true_probs=result.get("probabilities") or {},
                    prob_over25=None,
                    home_team=home_team,
                    away_team=away_team,
                    match_id=f"{home_team}:{away_team}:{commence_time or ''}",
                    is_ko_phase=bool(result.get("is_ko_phase")),
                )
            except Exception:
                result["bots"] = {}
        return result

    @staticmethod
    def _timestamp(value: str | None) -> float | None:
        if not value:
            return None
        try:
            return parse_time(value).timestamp()
        except (TypeError, ValueError, OverflowError):
            return None


def match_odds_snapshots(cache_collection, match_ids, competition):
    keys = {str(event_id) for event_id in match_ids if event_id is not None}
    grouped = {key: [] for key in keys}
    if cache_collection is None or not keys:
        return grouped
    event_ids = sorted(keys) + [int(key) for key in sorted(keys) if key.isascii() and key.isdigit()]
    try:
        docs = list(cache_collection.find({"event_id": {"$in": event_ids}}))
    except Exception:
        return grouped
    comp_id = get_competition(competition).id
    for doc in docs:
        key = str(doc.get("event_id"))
        if (key in grouped and doc.get("competition", comp_id) == comp_id
                and ("odds_snapshot" in str(doc.get("_id", "")) or doc.get("bucket"))):
            grouped[key].append(doc)
    return grouped


def _quote_matches_schedule(quote, kickoff, fixture):
    provenance = quote.get("provenance") or {}
    bound = quote.get("kickoff_at") or provenance.get("kickoff_at")
    changed = (fixture or {}).get("odds_schedule_changed_at")
    try:
        if bound is not None and parse_time(bound) != kickoff:
            return False
        if changed is not None:
            return parse_time(quote.get("observed_at") or quote.get("captured_at")) >= parse_time(changed)
    except (TypeError, ValueError):
        return False
    return True


def select_match_odds_snapshot(cache, match_id, competition, kickoff, *, fixture=None, snapshots=None):
    comp = get_competition(competition)
    if snapshots is None:
        snapshots = match_odds_snapshots(cache, [match_id], comp).get(str(match_id), [])
    if not comp.is_club_competition:
        return select_t15_snapshot(snapshots, kickoff)
    kickoff = parse_time(kickoff)
    if fixture is None:
        document = find_competition_document(cache, competition, "matches_cache") or {}
        fixture = next((row for row in document.get("data") or []
                        if str(row.get("id") or row.get("event_id")) == str(match_id)), None)
    snapshot = select_t15_snapshot(
        [quote for quote in snapshots if _safe_odds(quote) is not None and _quote_matches_schedule(quote, kickoff, fixture)],
        kickoff,
    )
    if not fixture or fixture.get("completed"):
        return snapshot
    kickoff_value = fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
    try:
        match_time = parse_time(kickoff_value)
    except (TypeError, ValueError):
        return snapshot
    deadline = kickoff - timedelta(minutes=15)
    if match_time != kickoff:
        return snapshot
    candidates = []
    for field in ("espn_prematch_odds", "paid_prematch_odds"):
        preserved = fixture.get(field)
        if preserved:
            candidates.append(preserved)
    provenance = fixture.get("odds_provenance") or {}
    if provenance.get("source") in {"espn", "odds_api"}:
        candidates.append({"odds": fixture.get("odds"), "source": provenance["source"], "provenance": provenance,
                           "status": fixture.get("odds_status"), "observed_at": fixture.get("odds_observed_at")})
    saved_context = fixture.get("context") or {}
    if (fixture.get("model_version") in CLUB_MARKET_MODEL_VERSIONS and saved_context.get("competition") == comp.id
        and saved_context.get("commence_time") == str(kickoff_value)):
        provenance = (fixture.get("input_provenance") or {}).get("odds") or {}
        candidates.append({**provenance, "odds": (fixture.get("source_inputs") or {}).get("odds")})
    eligible = [quote for quote in candidates if quote.get("source") and _safe_odds(quote) is not None
                and _quote_matches_schedule(quote, kickoff, fixture)
                and quote.get("status") not in {"failed", "unavailable"}
                and fresh_source_status("fresh", quote.get("observed_at"), now=deadline) == "fresh"]
    if snapshot is not None:
        eligible.insert(0, snapshot)
    return max(eligible, key=lambda quote: parse_time(quote.get("observed_at") or quote.get("captured_at")),
               default=None)


def application_odds_input(odds, fixture, cache, competition, *, snapshots=None):
    """Keep display prices separate from the club model's pre-match input."""
    if not get_competition(competition).is_club_competition or not fixture or fixture.get("completed"):
        return odds
    try:
        kickoff = parse_time(fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time"))
    except (TypeError, ValueError):
        return odds
    if kickoff.tzinfo is None:
        return odds
    if odds is not None and not _quote_matches_schedule(odds, kickoff, fixture):
        odds = None
    observed = None
    if _safe_odds(odds) is not None and odds.get("status") not in {"failed", "unavailable"}:
        try:
            observed = parse_time(odds.get("observed_at"))
        except (TypeError, ValueError):
            pass
        if observed is not None and observed.tzinfo is None:
            observed = None
    else:
        odds = None
    match_id = fixture.get("id") or fixture.get("event_id")
    snapshot = select_match_odds_snapshot(cache, match_id, competition, kickoff, fixture=fixture,
                                          snapshots=snapshots) if match_id else None
    deadline = kickoff - timedelta(minutes=15)
    if snapshot is not None:
        snapshot_observed = parse_time(snapshot.get("observed_at") or snapshot.get("captured_at"))
        if observed is None or observed > deadline or snapshot_observed >= observed:
            return {**snapshot, "observed_at": snapshot_observed.isoformat()}
    if observed is not None and observed > deadline:
        raw = fixture.get("raw_match") or {}
        context = fixture.get("match_context") or fixture.get("context") or {}
        stage = fixture.get("stage") or context.get("stage") or infer_stage(raw.get("round") or fixture.get("round"))
        if stage == "league":
            return None
    return odds


def freeze_prediction(
    cache_collection,
    archive_collection,
    service: PredictionService,
    match_id: str,
    *,
    competition=None,
    now: datetime | None = None,
    field_counts: Mapping[str, Any] | None = None,
    user_points: int = 0,
    leader_points: int = 0,
    remaining_srf_max_points: int = 1,
    visible_tip: str | None = None,
) -> dict[str, Any]:
    """Freeze model/pool inputs from the latest eligible T-15 snapshot once."""
    comp = get_competition(competition)
    entry = archive_collection.find_one({"_id": match_id})
    if not entry:
        raise ValueError("Match not in archive")
    prediction = entry.get("prediction") or {}
    if prediction.get("frozen_at"):
        return entry
    metadata = entry.get("metadata") or {}
    pool_document = None
    try:
        pool_document = cache_collection.find_one({"_id": competition_document_id(comp, f"pool_context:{match_id}")})
    except Exception:
        pool_document = None
    if pool_document:
        if field_counts is None:
            field_counts = pool_document.get("tip_counts")
        user_points = pool_document.get("user_points", user_points)
        leader_points = pool_document.get("leader_points", leader_points)
        remaining_srf_max_points = pool_document.get("remaining_srf_max_points", remaining_srf_max_points)
    kickoff_value = metadata.get("commence_time")
    if not kickoff_value:
        raise ValueError("Match kickoff required for freeze")
    kickoff = parse_time(kickoff_value)
    current = parse_time(now or datetime.now(timezone.utc))
    if current < kickoff - timedelta(minutes=15):
        raise ValueError("Prediction freeze is available at T-15")
    if current >= kickoff - timedelta(minutes=5):
        raise ValueError("Prediction freeze must happen before the tip deadline (T-5)")
    fixture = None
    if comp.id == "ucl2026":
        document = find_competition_document(cache_collection, comp, "matches_cache") or {}
        fixture = next((row for row in document.get("data") or []
                        if str(row.get("id") or row.get("event_id")) == str(match_id)), None)
        if fixture and not fixture.get("completed"):
            try:
                current_schedule = parse_time(fixture.get("commence_time")) == kickoff
            except (TypeError, ValueError):
                current_schedule = False
            if current_schedule:
                metadata = {**metadata, **{key: fixture[key] for key in ("stage", "leg", "tie_id", "first_leg_score")
                                           if key in fixture}}
    snapshot = select_match_odds_snapshot(cache_collection, match_id, comp, kickoff, fixture=fixture)
    if not snapshot:
        raise ValueError("No eligible T-15 snapshot")
    elo = (entry.get("pre_match_snapshot") or {}).get("elo_state")
    snapshot_provenance = snapshot.get("provenance") if isinstance(snapshot.get("provenance"), Mapping) else {}
    result = service.predict(
        odds=snapshot,
        elo=elo,
        competition=comp,
        context=metadata,
        field_counts=field_counts,
        user_points=user_points,
        leader_points=leader_points,
        remaining_srf_max_points=remaining_srf_max_points,
        observed_at=snapshot.get("observed_at"),
        provenance={
            **snapshot_provenance,
            "snapshot_id": snapshot.get("_id"),
            "snapshot_bucket": snapshot.get("bucket"),
        },
    )
    frozen_at = current.isoformat()
    freeze_fields = {
        "model_tip": result.get("model_tip"),
        "top_tip": result.get("top_tip"),
        "pool_tip": result.get("pool_tip"),
        "pool_status": result.get("pool_status"),
        "status": result.get("status"),
        "source_status": result.get("source_status", result.get("status")),
        "source": result.get("source"),
        "observed_at": result.get("observed_at"),
        "source_mode": result.get("source_mode"),
        "model_version": result.get("model_version"),
        "context": result.get("context"),
        "input_provenance": result.get("input_provenance"),
        "provenance": result.get("provenance"),
        "source_inputs": result.get("source_inputs"),
        "probabilities": result.get("probabilities"),
        "base_probabilities": result.get("base_probabilities"),
        "score_inputs": {
            "xg_home": result.get("xg_home"),
            "xg_away": result.get("xg_away"),
            "score_90": metadata.get("score_90"),
            "score_aet": metadata.get("score_aet"),
        },
        "frozen_at": frozen_at,
    }
    if current < kickoff and result.get("probabilities"):
        baselines = {}

        odds = _safe_odds(snapshot)
        if odds is not None:
            bookmaker_source = snapshot.get("source")
            if not bookmaker_source and isinstance(snapshot.get("provenance"), Mapping):
                bookmaker_source = snapshot["provenance"].get("source")
            bookmaker = _evaluation_baseline(
                service.math_engine.remove_margin(odds["home"], odds["draw"], odds["away"]),
                bookmaker_source,
                snapshot.get("observed_at") or snapshot.get("captured_at"),
                current,
                kickoff,
            )
            if bookmaker:
                baselines["bookmaker"] = bookmaker

        elo_baseline = _capture_elo_baseline(service, elo, entry.get("pre_match_snapshot"), current, kickoff)
        if elo_baseline:
            baselines["elo"] = elo_baseline
        freeze_fields["evaluation_baselines"] = baselines

    capture = {
        **freeze_fields,
        "visible_tip": visible_tip or prediction.get("top_tip") or prediction.get("model_tip") or result.get("top_tip"),
        "visible_tip_source": "matches_cache" if visible_tip else ("archive" if prediction.get("top_tip") or prediction.get("model_tip") else "frozen_forecast"),
    }
    from src.services.forecast_evaluation import capture_engine_pair
    engine_pair = capture_engine_pair(service, result, snapshot, elo, kickoff, comp)
    if engine_pair:
        capture["engine_pair"] = engine_pair
    if prediction.get("top_tip") or prediction.get("model_tip"):
        # A forecast observation must not replace the tip already shown to users.
        freeze_fields = {
            "frozen_at": frozen_at,
            **({"evaluation_baselines": freeze_fields["evaluation_baselines"]} if "evaluation_baselines" in freeze_fields else {}),
        }
    if "evaluation_forecast" not in prediction:
        freeze_fields["evaluation_forecast"] = capture
    update = {"$set": {f"prediction.{key}": value for key, value in freeze_fields.items()}}
    result_write = archive_collection.update_one(
        {"_id": match_id, "prediction.frozen_at": {"$exists": False},
         **({"prediction.evaluation_forecast": {"$exists": False}} if "evaluation_forecast" in freeze_fields else {})},
        update,
        upsert=False,
    )
    if getattr(result_write, "matched_count", 0):
        return archive_collection.find_one({"_id": match_id})
    # Another writer won the compare-and-set.  Reload its complete document so
    # a concurrent user-tip/archive update is preserved for the caller.
    winner = archive_collection.find_one({"_id": match_id})
    if winner and "evaluation_forecast" in (winner.get("prediction") or {}) and not (winner.get("prediction") or {}).get("frozen_at"):
        freeze_fields.pop("evaluation_forecast", None)
        retry = archive_collection.update_one(
            {"_id": match_id, "prediction.frozen_at": {"$exists": False}},
            {"$set": {f"prediction.{key}": value for key, value in freeze_fields.items()}},
            upsert=False,
        )
        if getattr(retry, "matched_count", 0):
            return archive_collection.find_one({"_id": match_id})
        winner = archive_collection.find_one({"_id": match_id})
    if winner and (winner.get("prediction") or {}).get("frozen_at"):
        return winner
    raise ValueError("Prediction freeze was concurrently replaced")


def _evaluation_baseline(probabilities, source, observed_at, frozen_at, kickoff) -> dict[str, Any] | None:
    if not isinstance(probabilities, Mapping):
        return None
    try:
        values = {key: float(probabilities[key]) for key in ("home", "draw", "away")}
        observed = parse_time(observed_at)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (
        any(not math.isfinite(value) or value < 0 or value > 1 for value in values.values())
        or abs(sum(values.values()) - 1.0) > 0.01
        or observed > frozen_at
        or observed >= kickoff
        or not isinstance(source, str)
        or not source.strip()
        or source.strip().lower() in {"unknown", "none", "unavailable"}
        or any(term in source.strip().lower() for term in ("reconstruct", "legacy"))
    ):
        return None
    return {"probabilities": values, "observed_at": observed.isoformat(), "source": source.strip()}


def _capture_elo_baseline(service, elo, pre_match_snapshot, frozen_at, kickoff) -> dict[str, Any] | None:
    clean_elo = _safe_elo(elo)
    if clean_elo is None:
        return None
    snapshot = pre_match_snapshot if isinstance(pre_match_snapshot, Mapping) else {}
    raw_provenance = elo.get("provenance") if isinstance(elo, Mapping) else None
    raw_provenance = raw_provenance if isinstance(raw_provenance, Mapping) else {}
    snapshot_provenance = snapshot.get("input_provenance") or snapshot.get("provenance") or {}
    snapshot_provenance = snapshot_provenance if isinstance(snapshot_provenance, Mapping) else {}
    elo_provenance = snapshot_provenance.get("elo") or {}
    elo_provenance = elo_provenance if isinstance(elo_provenance, Mapping) else {}

    source = (
        (elo.get("source") if isinstance(elo, Mapping) else None)
        or raw_provenance.get("source")
        or elo_provenance.get("source")
    )
    status = (
        (elo.get("status") if isinstance(elo, Mapping) else None)
        or raw_provenance.get("status")
        or elo_provenance.get("status")
    )
    if str(status or "").lower() in {"failed", "unavailable"}:
        return None

    observed_at = (
        (elo.get("observed_at") if isinstance(elo, Mapping) else None)
        or raw_provenance.get("observed_at")
    )
    if observed_at is None:
        # A known pre-match archive recording time is valid evidence that these
        # exact ratings were captured before kickoff. Never invent an Elo time.
        if str(status or "").lower() == "stale":
            return None
        observed_at = snapshot.get("timestamp_recorded")
    result = service._probabilities(None, clean_elo)
    if not result:
        return None
    probabilities, _details = result
    return _evaluation_baseline(probabilities, source, observed_at, frozen_at, kickoff)


def rebuild_prediction(
    service: PredictionService,
    entry: dict[str, Any],
    *,
    competition=None,
) -> dict[str, Any] | None:
    """Rebuild an archived tip through the same service as live predictions."""
    snapshot = entry.get("pre_match_snapshot") or {}
    odds = snapshot.get("odds") or {}
    elo = snapshot.get("elo_state") or {}
    if not all(key in odds for key in ("home", "draw", "away")):
        return None
    if not all(key in elo for key in ("home_rating", "away_rating")):
        return None
    metadata = dict(entry.get("metadata") or {})
    result = service.predict(
        odds=odds,
        elo=elo,
        competition=competition,
        context=metadata,
        observed_at=snapshot.get("timestamp_recorded"),
        provenance=snapshot.get("input_provenance") or {},
    )
    if not result.get("model_tip"):
        return None
    prediction = dict(entry.get("prediction") or {})
    prediction.update({
        "model_tip": result.get("model_tip"),
        "top_tip": result.get("top_tip"),
        "pool_tip": result.get("pool_tip"),
        "pool_status": result.get("pool_status"),
        "context": result.get("context"),
        "status": result.get("status"),
        "source_status": result.get("source_status", result.get("status")),
        "source": result.get("source"),
        "observed_at": result.get("observed_at"),
        "source_mode": result.get("source_mode"),
        "model_version": result.get("model_version"),
        "input_provenance": result.get("input_provenance"),
        "provenance": result.get("provenance"),
        "source_inputs": result.get("source_inputs"),
        "max_xp": result.get("max_xp", 0.0),
        "algo_reconstructed": False,
        "tip_source": "pre_match_snapshot",
    })
    updated = dict(entry)
    updated["prediction"] = prediction
    actual = (updated.get("post_match_result") or {}).get("actual_score")
    if actual:
        is_ko = bool(result.get("is_ko_phase"))
        updated.setdefault("post_match_result", {})["algo_points"] = MathEngine.calculate_actual_points(
            prediction["model_tip"], actual, is_ko
        )
    return updated


def user_tip_is_open(commence_time: Any, now: datetime | None = None, *, competition=None) -> bool:
    """T-5 closure with compatibility for legacy undated WC entries."""
    comp = get_competition(competition)
    try:
        kickoff = parse_time(commence_time)
    except (TypeError, ValueError, OverflowError):
        return comp.id == "wc2026"
    current = parse_time(now or datetime.now(timezone.utc))
    return current < kickoff - timedelta(minutes=5)


def predict_match(math_engine, *, odds=None, elo=None, competition=None, context=None, **kwargs):
    """Small functional adapter for callers that do not retain a service instance."""
    return PredictionService(math_engine).predict(
        odds=odds,
        elo=elo,
        competition=competition,
        context=context,
        **kwargs,
    )


# Compatibility aliases for integrations that used singular/plural naming.
Prediction = PredictionService
build_prediction = PredictionService.predict
apply_extra_time = build_aet_distribution
calculate_pool_lambda = pool_lambda
optimize_pool_tip = pool_tip_from_field
build_context = build_match_context
aet_distribution = build_aet_distribution
compute_pool_tip = pool_tip_from_field
