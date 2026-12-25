import logging
from copy import deepcopy

from fastapi import APIRouter, Request, HTTPException
from src.services.input_validation import bounded_match_id

from src.constants import TOTALS_CACHE_TTL
from src.competitions import collection_for, find_competition_document, require_competition
from src.services.odds_helpers import extract_odds, fetch_or_cache_totals
from src.services.prediction import PredictionService, application_odds_input, freeze_prediction
from src.services.prediction_cache import cached_prediction

logger = logging.getLogger(__name__)


def _archived_club_prediction(archive_store, match_id):
    entry = archive_store.find_one({"_id": match_id}) if archive_store is not None else None
    prediction = deepcopy((entry or {}).get("prediction") or {})
    tip = prediction.get("model_tip") or prediction.get("top_tip")
    if not tip and not prediction.get("probabilities"):
        return {"status": "unavailable", "source_status": "unavailable", "historical": True,
                "model_tip": None, "top_tip": None, "matrix": {}, "score_matrix": {}, "xp_tips": [],
                "error": "Keine gespeicherte Vorabprognose für dieses abgeschlossene Spiel verfügbar."}
    return {**prediction, "historical": True, "model_tip": tip,
            "top_tip": prediction.get("top_tip") or tip,
            "matrix": prediction.get("matrix") or prediction.get("score_matrix") or {},
            "score_matrix": prediction.get("score_matrix") or prediction.get("matrix") or {},
            "xp_tips": prediction.get("xp_tips") or [],
            "context": prediction.get("context") or (entry or {}).get("metadata") or {}}


def effective_is_ko(competition, payload: dict, match_data: dict) -> bool:
    """Resolve KO scoring without letting new competitions trust client flags."""
    comp = require_competition(competition)
    if comp.id == "wc2026":
        return bool(payload.get("is_ko", False))

    # UCL match context is provider/archive metadata. Keep the accepted
    # field explicit; stage/leg resolution is owned by the central predictor.
    for source in (
        match_data,
        match_data.get("match_context"),
        match_data.get("metadata"),
        match_data.get("raw_match"),
    ):
        if isinstance(source, dict) and "extra_time_eligible" in source:
            return bool(source["extra_time_eligible"])
    return False


def init_router(math_engine, odds_engine, cache_collection, limiter, archive_collection=None):
    router = APIRouter(prefix="/api")

    @router.post("/predict")
    @limiter.limit("20/minute")
    def predict_match(request: Request, payload: dict, competition: str | None = None):
        comp = require_competition(competition or payload.get("competition"))
        cache_store = collection_for(cache_collection, comp)
        prediction_service = PredictionService.for_competition(math_engine, comp, cache_collection=cache_store)
        math_engine.reload_elo_data()
        match_data = payload.get("match")

        if not match_data:
            raise HTTPException(status_code=400, detail="Match data required")

        is_ko = effective_is_ko(comp, payload, match_data)

        try:
            event_id = match_data.get("id", "")
            # Totals already ride along in raw_match.bookmakers from /api/matches
            # (Odds API h2h+totals or ESPN). Only serve from cache — never fire a
            # live per-event call keyed by an ESPN/archive id the Odds API won't know.
            match_data = fetch_or_cache_totals(
                event_id,
                match_data,
                odds_engine,
                cache_store,
                TOTALS_CACHE_TTL,
                fetch_if_missing=False,
                competition=comp,
            )

            cached = find_competition_document(cache_store, comp, "matches_cache")
            cached_match = next(
                (match for match in (cached or {}).get("data", []) if match.get("id") == event_id),
                {},
            )
            if comp.is_club_competition:
                from src.routes.matches import _is_completed_match
                if _is_completed_match(cached_match):
                    archive_store = collection_for(archive_collection, comp) if archive_collection is not None else None
                    return _archived_club_prediction(archive_store, event_id)
            odds_provenance = cached_match.get("odds_provenance") or match_data.get("odds_provenance") or {}
            try:
                odds = extract_odds(match_data)
            except ValueError:
                # ESPN-sourced raw_match entries carry no bookmakers — fall back
                # to the aggregated odds stored alongside the match in the cache.
                odds = None
                if cached_match.get("odds", {}).get("home"):
                    odds = cached_match["odds"]
            if comp.is_club_competition and cached_match.get("odds"):
                odds = cached_match["odds"]

            elo_state = None
            try:
                from src.routes.matches import build_elo_snapshot
                elo_document = find_competition_document(cache_store, comp, "elo_ratings")
                elo_state = build_elo_snapshot(
                    math_engine,
                    match_data.get("home_team"),
                    match_data.get("away_team"),
                    comp,
                    elo_document,
                )
            except Exception:
                elo_state = None
            context = dict(match_data.get("match_context") or match_data.get("metadata") or {})
            context.update({
                key: payload[key]
                for key in (
                    "stage", "tie_id", "leg", "first_leg_score", "score_90", "score_aet",
                    "shootout_winner", "extra_time_eligible",
                )
                if key in payload
            })
            if comp.id == "ucl2026":
                context.update({key: cached_match[key] for key in ("stage", "leg", "tie_id", "first_leg_score")
                                if key in cached_match})
            cached_kickoff = cached_match.get("commence_time") or (cached_match.get("raw_match") or {}).get("commence_time")
            if comp.is_club_competition and cached_kickoff:
                context["commence_time"] = cached_kickoff
            else:
                context.setdefault("commence_time", match_data.get("commence_time") or (match_data.get("raw_match") or {}).get("commence_time"))
            if comp.id == "wc2026":
                context.setdefault("is_ko", is_ko)
            pool_context = find_competition_document(cache_store, comp, f"pool_context:{event_id}") or {}
            field_counts = payload.get("tip_counts") or payload.get("field_tip_counts")
            if field_counts is None:
                field_counts = pool_context.get("tip_counts")
            odds_observed_at = cached_match.get("odds_observed_at") or match_data.get("odds_observed_at")
            odds_input = ({
                "odds": odds,
                "status": cached_match.get("odds_status") or match_data.get("odds_status") or ("fresh" if odds_observed_at else "stale"),
                "source": odds_provenance.get("source") or "odds_api",
                "observed_at": odds_observed_at,
                "provenance": odds_provenance,
            } if odds else None)
            odds_input = application_odds_input(odds_input, cached_match, cache_store, comp)
            if comp.is_club_competition or odds_input is not None:
                odds_observed_at = (odds_input or {}).get("observed_at")
            result = cached_prediction(prediction_service, comp,
                odds=odds_input,
                elo=elo_state,
                context=context,
                field_counts=field_counts,
                user_points=payload.get("user_points", pool_context.get("user_points", 0)),
                leader_points=payload.get("leader_points", pool_context.get("leader_points", 0)),
                remaining_srf_max_points=payload.get("remaining_srf_max_points", pool_context.get("remaining_srf_max_points", 1)),
                observed_at=odds_observed_at,
                **({"candidate_teams": (match_data.get("home_team"), match_data.get("away_team"))}
                   if getattr(prediction_service, "club_goals_candidate", None) is not None else {}),
            )
            if odds and not odds_observed_at:
                result["observed_at"] = None
            matrix = result.pop("score_matrix_df", None)
            result["max_prob"] = float(matrix.to_numpy().max()) if matrix is not None else 0.0
            return result
        except Exception as e:
            logger.error(f"Error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="An error occurred processing your request")

    @router.post("/predict/freeze")
    @router.post("/freeze")
    def freeze_match(payload: dict, competition: str | None = None):
        comp = require_competition(competition or payload.get("competition"))
        if archive_collection is None:
            raise HTTPException(status_code=503, detail="Archive storage unavailable")
        archive_store = collection_for(archive_collection, comp)
        cache_store = collection_for(cache_collection, comp)
        match_id = payload.get("match_id")
        if not match_id:
            raise HTTPException(status_code=400, detail="match_id required")
        try:
            match_id = bounded_match_id(match_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            freeze_archive = archive_store
            if comp.is_club_competition:
                from src.services.model_evaluation import _FencedArchiveWrites
                freeze_archive = _FencedArchiveWrites(archive_store, cache_store, comp)
            return freeze_prediction(
                cache_store,
                freeze_archive,
                PredictionService.for_competition(math_engine, comp, cache_collection=cache_store),
                str(match_id),
                competition=comp,
                field_counts=payload.get("tip_counts") or payload.get("field_tip_counts"),
                user_points=payload.get("user_points", 0),
                leader_points=payload.get("leader_points", 0),
                remaining_srf_max_points=payload.get("remaining_srf_max_points", 1),
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return router
