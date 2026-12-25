"""Credit-safe, idempotent maintenance for provider snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math
from uuid import uuid4
from threading import Event, Thread

from src.competitions import collection_for, competition_document_id, find_competition_document, get_competition
from src.constants import DISPLAY_MAPPING, TEAM_MAPPING, _is_ko_round
from src.math_engine import MathEngine
from src.odds_engine import OddsProviderTemporaryError
from src.services.archive import (
    _canon_team,
    build_archive_id_index,
    invalidate_archive_mem_cache,
    load_archive_from_db,
    upsert_archive_entry,
)
from src.services.club_views import club_view_input_write
from src.services.club_forecast_candidate import UCL_GOALS_MODEL_VERSION
from src.services.elo_sync import _reconstruct_completed_entries
from src.services.odds_helpers import extract_odds
from src.services.prediction import CLUB_GOALS_NATIVE_VERSION, PredictionService
from src.services.user_tips import _archive_insert_fields, archive_cached_model_tips
from src.services.model_evaluation import freeze_due_comparisons
from src.services.forecast_evaluation import capture_archive_forecasts
from src.services.input_validation import bounded_score
from src.services.source_freshness import source_status
from src.quota_store import ProviderBudgetExceeded
from src.services.snapshots import append_odds_snapshot, due_buckets, mark_bucket, parse_time


LEASE_SECONDS = 300
DISCOVERY_INTERVAL = timedelta(days=1)
FIXTURE_LIVE_INTERVAL = timedelta(minutes=15)
CLOSE_QUOTE_LEAD_MINUTES = 5
CLOSE_QUOTE_RETRY_DELAY = timedelta(minutes=1)
MANUAL_REFRESH_COOLDOWN = 60
_CLUB_ARCHIVE_PREDICTION_FIELDS = (
    "model_tip", "top_tip", "pool_tip", "pool_status", "status", "source_status",
    "source", "observed_at", "source_mode", "model_version", "input_provenance",
    "provenance", "probabilities", "base_probabilities", "xg_home", "xg_away", "xg",
    "max_xp", "matrix", "score_matrix", "regulation_matrix", "matrix_basis",
    "probability_basis", "score_inputs", "context", "match_context", "xp_tips",
    "elo_home_share", "market_home_share", "edge_home", "source_inputs",
)
_PRE_MATCH_ARCHIVE_PROJECTION = {
    "_id": 1, "metadata": 1, "prediction.observed_at": 1,
    "prediction.frozen_at": 1, "prediction.evaluation_forecast": 1,
    "post_match_result.status": 1, "post_match_result.actual_score": 1,
}
_PROVIDER_TIP_MODES = {"odds+elo", "elo-only", "odds-only"}
_GOAL_TIP_VERSIONS = {"epl2026": CLUB_GOALS_NATIVE_VERSION, "ucl2026": UCL_GOALS_MODEL_VERSION}


def _club_view_write(cache_collection, competition):
    return (club_view_input_write(cache_collection, competition)
            if cache_collection is not None and get_competition(competition).is_club_competition else nullcontext())


def run_tracked_maintenance(cache_collections, odds_provider, **kwargs):
    """Record scheduler health without treating attempts as successful refreshes."""
    comp = get_competition(kwargs.get("competition"))
    if not comp.is_club_competition:
        return run_maintenance(cache_collections, odds_provider, **kwargs)
    cache = collection_for(cache_collections, comp)
    current = parse_time(kwargs.get("now") or datetime.now(timezone.utc))
    state = {"last_run_at": current.isoformat(), "interval_seconds": 60,
             "next_due_at": (current + timedelta(seconds=60)).isoformat()}
    try:
        result = run_maintenance(cache_collections, odds_provider, **kwargs)
        if result.get("reason") in {"lease_held", "cooldown"}:
            return result
        incomplete = any(
            isinstance(value, dict) and value.get("status") in {"failed", "stale", "unavailable"}
            for key, value in result.items() if key.endswith("_status")
        )
        failed = result.get("status") in {"failed", "skipped"} or incomplete
        state.update({"status": "partial" if failed else "success",
                      "error": "Mindestens eine Quelle konnte nicht aktualisiert werden." if failed else None,
                      "provider_calls": result.get("provider_calls", 0)})
        if not failed:
            state["last_successful_at"] = current.isoformat()
        return result
    except Exception:
        state.update({"status": "failed", "error": "Wartung fehlgeschlagen; gespeicherte Daten bleiben erhalten."})
        raise
    finally:
        if "status" in state:
            cache.update_one({"_id": competition_document_id(comp, "maintenance_status")}, {"$set": state}, upsert=True)


def _recent_club_form(cache, comp, current):
    state = find_competition_document(cache, comp, "team_form_sync") or {}
    try:
        elapsed = current - parse_time(state.get("last_attempt_at"))
    except (TypeError, ValueError):
        return None
    interval = timedelta(days=1) if state.get("status") == "fresh" else timedelta(hours=1)
    return state if timedelta(0) <= elapsed < interval else None


def run_maintenance(
    cache_collections,
    odds_provider,
    *,
    archive_collections=None,
    competition=None,
    now=None,
    force: bool = False,
    allow_force_capture: bool = False,
    manual: bool = False,
    results_only: bool = False,
    capture_espn_quotes: bool = False,
    lease_seconds: int = LEASE_SECONDS,
    fixture_fetcher=None,
    clubelo_ingestor=None,
    math_engine=None,
    team_form_service=None,
    match_intelligence_refresher=None,
    standings_fetcher=None,
    measured_xg_refresher=None,
) -> dict:
    """Capture due odds buckets with at most one bulk provider call.

    ``manual`` is reserved for the separately authenticated admin route.
    ``force`` is deliberately a public no-op. Public refreshes cannot
    spend provider credits or write a snapshot; only the authenticated route
    should invoke normal maintenance.
    """
    comp = get_competition(competition)
    if force and (not allow_force_capture or archive_collections is None or math_engine is None):
        result = {"status": "noop", "reason": "force_disabled", "provider_calls": 0, "mutated": False}
        if comp.is_club_competition:
            result["team_form_status"] = {"status": "skipped", "reason": "force_disabled"}
        return result
    cache_collection = collection_for(cache_collections, comp)
    current = parse_time(now or datetime.now(timezone.utc))
    def observation_time():
        # Explicit now is the deterministic test clock; production deadlines use wall time.
        return parse_time(now) if now is not None else datetime.now(timezone.utc)
    lease_id = competition_document_id(comp, "maintenance_lease")
    lease_token = uuid4().hex
    lease = {
        "_id": lease_id,
        "competition": comp.id,
        "lease_until": (current + timedelta(seconds=lease_seconds)).isoformat(),
        "lease_token": lease_token,
    }
    try:
        cache_collection.insert_one(lease)
        owns_lease = True
    except Exception:
        # Unique _id is the Mongo claim. A live holder wins; a crashed worker's
        # expired claim can be atomically replaced using its old lease value.
        existing = cache_collection.find_one({"_id": lease_id}) or {}
        try:
            expiry = parse_time(existing.get("lease_until"))
        except (TypeError, ValueError):
            expiry = current
        if expiry > current:
            result = {"status": "skipped", "reason": "lease_held", "provider_calls": 0, "mutated": False, "buckets": []}
            if comp.is_club_competition:
                result["team_form_status"] = {"status": "skipped", "reason": "lease_held"}
            return result
        result = cache_collection.update_one(
            {"_id": lease_id, "lease_until": existing.get("lease_until")},
            {"$set": {key: value for key, value in lease.items() if key != "_id"}},
            upsert=False,
        )
        matched = getattr(result, "matched_count", None)
        if matched == 0:
            owns_lease = False
        elif matched is None:
            owns_lease = (cache_collection.find_one({"_id": lease_id}) or {}).get("lease_token") == lease_token
        else:
            owns_lease = True
    if not owns_lease:
        result = {"status": "skipped", "reason": "lease_held", "provider_calls": 0, "mutated": False, "buckets": []}
        if comp.is_club_competition:
            result["team_form_status"] = {"status": "skipped", "reason": "lease_held"}
        return result

    cached_fixtures = find_competition_document(cache_collection, comp, "matches_cache") or {}
    fixture_status = {"status": "unavailable" if manual else "fresh", "source": "cache",
                      "observed_at": cached_fixtures.get("observed_at")}
    clubelo_status = None
    team_form_status = None
    match_intelligence_status = None
    measured_xg_status = None
    stop_heartbeat = Event()
    heartbeat = None
    if now is None and comp.is_club_competition:
        def renew_lease():
            while not stop_heartbeat.wait(max(1, min(60, lease_seconds / 3))):
                try:
                    _renew_maintenance_lease(cache_collection, lease_id, lease_token,
                        datetime.now(timezone.utc), lease_seconds)
                except Exception:
                    # The main job reports storage failures; heartbeat never creates a lease.
                    pass
        heartbeat = Thread(target=renew_lease, name="club-maintenance-lease", daemon=True)
        heartbeat.start()
    try:
        if manual:
            cooldown_id = competition_document_id(comp, "manual_refresh_state")
            previous = cache_collection.find_one({"_id": cooldown_id}) or {}
            try:
                elapsed = (current - parse_time(previous.get("started_at"))).total_seconds()
            except (TypeError, ValueError):
                elapsed = MANUAL_REFRESH_COOLDOWN
            if elapsed < MANUAL_REFRESH_COOLDOWN:
                return {"status": "skipped", "reason": "cooldown", "provider_calls": 0,
                        "mutated": False, "retry_after": max(1, math.ceil(MANUAL_REFRESH_COOLDOWN - elapsed))}
            # The competition lease serializes this claim across processes.
            # Failed provider attempts also consume this cooldown, but never bypass budgets.
            cache_collection.update_one({"_id": cooldown_id}, {"$set": {
                "competition": comp.id, "started_at": current.isoformat(),
            }}, upsert=True)
        def capture_evaluation():
            if archive_collections is None or math_engine is None:
                return 0
            return capture_archive_forecasts(cache_collection, collection_for(archive_collections, comp),
                PredictionService.for_competition(math_engine, comp, cache_collection=cache_collection), competition=comp, now=observation_time())
        if force:
            captured = capture_evaluation()
            return {"status": "noop", "reason": "force_disabled", "provider_calls": 0,
                    "mutated": bool(captured), "evaluation_captured": captured}
        if results_only:
            fixture_status = _recent_club_fixtures(
                cache_collection, comp, current, close_quote_refresh=capture_espn_quotes,
            )
            if fixture_status is None:
                fixture_status = _refresh_fixtures(
                    cache_collection, comp, fixture_fetcher, current,
                    manual=True, observed_at_fn=observation_time,
                    store_espn_odds=capture_espn_quotes and comp.is_club_competition,
                    espn_before_cutoff=True,
                )
            new_quotes = fixture_status.get("espn_quote_ids")
            if new_quotes:
                predictions_updated = _persist_club_predictions(
                    cache_collection, comp, math_engine, None, match_ids=set(new_quotes),
                )
            else:
                predictions_updated = 0
            fixtures = _fixtures(cache_collection, comp)
            archived_results = _sync_completed_results(
                collection_for(archive_collections, comp), fixtures, comp,
                cache_collection=cache_collection,
            ) if archive_collections is not None else 0
            pre_match_archived = archive_pre_match_club_predictions(
                archive_collections, cache_collection, comp, now=observation_time(),
            )
            cache_collection.update_one(
                {"_id": competition_document_id(comp, "result_sync_status")},
                {"$set": {"status": fixture_status["status"], "last_run_at": observation_time().isoformat(),
                          "observed_at": fixture_status.get("observed_at"), "archived_results": archived_results}}, upsert=True,
            )
            return {"status": fixture_status["status"], "fixture_status": fixture_status,
                    "provider_calls": 0, "archived_results": archived_results,
                    "pre_match_archived": pre_match_archived, "predictions_updated": predictions_updated,
                    "mutated": bool(archived_results or pre_match_archived or predictions_updated
                                    or fixture_status.get("changed"))}
        if comp.is_club_competition:
            team_form_status = {"status": "unavailable", "source": "api_football", "error": "team form service unavailable"}
            if team_form_service is not None:
                try:
                    if hasattr(team_form_service, "refresh_all_competitions"):
                        team_form_status = (None if manual else _recent_club_form(cache_collection, comp, current)) or team_form_service.refresh_all_competitions(now=current)
                    else:
                        team_form_status = team_form_service.refresh_daily(now=current)
                        if hasattr(team_form_service, "refresh_history_depth"):
                            team_form_status["history_backfill"] = team_form_service.refresh_history_depth(now=current)
                except Exception as exc:
                    team_form_status = {"status": "stale", "source": "api_football", "error": str(exc), "observed_at": current.isoformat()}
        standings_status = None
        if comp.id == "epl2026" and standings_fetcher is not None:
            standings_status = _refresh_standings(cache_collection, comp, standings_fetcher, current, manual=manual, observed_at_fn=observation_time if now is None else None)
        if fixture_fetcher is not None:
            cached_fixture_status = None if manual else _recent_club_fixtures(cache_collection, comp, current)
            fixture_status = cached_fixture_status or _refresh_fixtures(
                cache_collection, comp, fixture_fetcher, current, manual=manual,
                observed_at_fn=observation_time if now is None else None, store_espn_odds=comp.is_club_competition,
            )
        if comp.is_club_competition and clubelo_ingestor is not None:
            cached_ratings = None if manual else _recent_club_ratings(cache_collection, comp, current)
            if comp.id == "ucl2026" and fixture_status.get("changed"):
                cached_ratings = None
            elif comp.id == "epl2026" and cached_ratings:
                coverage = cached_ratings.get("coverage") or {}
                if not coverage or coverage.get("missing") or coverage.get("required") != coverage.get("available"):
                    cached_ratings = None
            clubelo_status = cached_ratings or clubelo_ingestor(
                cache_collection, competition=comp, observed_at=None if now is None else current,
            )
        fixtures = _fixtures(cache_collection, comp)
        if comp.id == "epl2026" and team_form_service is not None and not hasattr(team_form_service, "refresh_all_competitions") and fixture_status.get("status") == "fresh":
            seeded = find_competition_document(cache_collection, comp, "league_form_seed") or {}
            fixture_observed_at = fixture_status.get("observed_at")
            if fixture_status.get("changed") or seeded.get("fixture_observed_at") != fixture_observed_at:
                try:
                    observed_at = parse_time(fixture_observed_at) if fixture_observed_at else current
                    team_form_status = team_form_service.ingest_league_fixtures(fixtures, now=observed_at)
                    if not isinstance(team_form_status, dict) or team_form_status.get("status") not in {"failed", "unavailable"}:
                        cache_collection.update_one(
                            {"_id": competition_document_id(comp, "league_form_seed")},
                            {"$set": {"competition": comp.id, "fixture_observed_at": fixture_observed_at}},
                            upsert=True,
                        )
                except Exception as exc:
                    team_form_status = {"status": "failed", "source": "espn", "error": str(exc)}
        if comp.id == "ucl2026" and team_form_service is not None and hasattr(team_form_service, "cached_history_fixtures"):
            known_ids = {str(fixture.get("id") or fixture.get("event_id")) for fixture in fixtures}
            fixtures = [
                *fixtures,
                *[
                    fixture for fixture in team_form_service.cached_history_fixtures()
                    if str(fixture.get("id") or fixture.get("event_id")) not in known_ids
                ],
            ]
        if comp.is_club_competition and match_intelligence_refresher is not None:
            try:
                match_intelligence_status = match_intelligence_refresher(
                    cache_collection, fixtures, now=None if now is None else current, competition=comp, **({"manual": True} if manual else {}),
                )
            except Exception as exc:
                match_intelligence_status = {
                    "status": "failed", "source": "espn", "espn_calls": 0,
                    "api_football_calls": 0, "error": str(exc),
                }
        if comp.id == "epl2026" and measured_xg_refresher is not None:
            try:
                measured_xg_status = measured_xg_refresher(cache_collection, fixtures, now=now)
            except Exception as exc:
                measured_xg_status = {"status": "failed", "source": "fpl", "error": type(exc).__name__}
        archived_results = 0
        reconstructed_results = 0
        snapshot_predictions = 0
        predictions_updated = 0
        # Club ratings remain competition-scoped. Never replace the shared WM
        # engine table or rebuild completed historical predictions during sync.
        if archive_collections is not None:
            archive_collection = collection_for(archive_collections, comp)
            archived_results = _sync_completed_results(archive_collection, fixtures, comp,
                                                       cache_collection=cache_collection)
        due_by_event = {}
        all_due = []
        current = observation_time()
        bucket_document = find_competition_document(cache_collection, comp, "odds_bucket_state") or {}
        event_states = bucket_document.get("events") or {}
        for fixture in fixtures:
            event_id = str(fixture.get("id") or fixture.get("event_id") or "")
            kickoff = fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
            if not event_id or not kickoff:
                continue
            claimed = event_states.get(event_id) or {}
            claimed_buckets = set(claimed)
            if comp.is_club_competition and _close_quote_retry_due(claimed, kickoff, current):
                claimed_buckets.discard("t15m")
            # A timed-out or late reply must still have its real observation time.
            # Start the club request early enough to observe it before T-15.
            due = due_buckets(
                kickoff, current, claimed_buckets,
                t15_lead_minutes=CLOSE_QUOTE_LEAD_MINUTES if comp.is_club_competition else 0,
            )
            if comp.id == "epl2026":
                due = [bucket for bucket in due if bucket in {"t75m", "t15m"}]
            if due:
                due_by_event[event_id] = (fixture, due)
                all_due.extend(due)
        discovery_due = _discovery_due(cache_collection, comp, current)
        if not manual and not due_by_event and not discovery_due:
            predictions_updated = _persist_club_predictions(cache_collection, comp, math_engine, clubelo_status)
            pre_match_archived = archive_pre_match_club_predictions(
                archive_collections, cache_collection, comp, now=observation_time(),
            )
            forecasts_frozen = _freeze_due_forecasts(cache_collection, archive_collections, math_engine, comp, current if now is not None else datetime.now(timezone.utc))
            evaluation_captured = capture_evaluation()
            return {
                "status": "idle",
                "provider_calls": 0,
                "mutated": bool(
                    (comp.is_club_competition and fixture_status.get("changed"))
                    or archived_results
                    or reconstructed_results
                    or snapshot_predictions
                    or predictions_updated
                    or pre_match_archived
                    or forecasts_frozen
                    or evaluation_captured
                    or (standings_status is not None and standings_status.get("changed"))
                ),
                "buckets": [],
                "fixture_status": fixture_status,
                "clubelo_status": clubelo_status,
                **({"match_intelligence_status": match_intelligence_status} if comp.is_club_competition else {}),
                **({"measured_xg_status": measured_xg_status} if measured_xg_status is not None else {}),
                "archived_results": archived_results,
                "reconstructed_results": reconstructed_results,
                "snapshot_predictions": snapshot_predictions,
                "pre_match_archived": pre_match_archived,
                "forecasts_frozen": forecasts_frozen,
            "evaluation_captured": evaluation_captured,
                **({"team_form_status": team_form_status} if comp.is_club_competition and team_form_status is not None else {}),
                **({"standings_status": standings_status} if standings_status is not None else {}),
            }

        try:
            quotes = _bulk_quotes(odds_provider, comp)
        except Exception as exc:
            budget_blocked = isinstance(exc, ProviderBudgetExceeded)
            current = observation_time()
            if comp.is_club_competition:
                _record_discovery(cache_collection, comp, current, "failed", error=str(exc))
            for event_id, (fixture, due) in due_by_event.items():
                for bucket in due[:-1]:
                    mark_bucket(cache_collection, comp, event_id, bucket, status="unavailable", observed_at=current, error="missed")
                retry_at = None
                if (comp.is_club_competition and due[-1] == "t15m" and isinstance(exc, OddsProviderTemporaryError)
                        and "t15m" not in (event_states.get(event_id) or {})):
                    kickoff = fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
                    earliest_retry = current + CLOSE_QUOTE_RETRY_DELAY
                    if earliest_retry < parse_time(kickoff) - timedelta(minutes=15):
                        retry_at = earliest_retry
                mark_bucket(cache_collection, comp, event_id, due[-1], status="failed", observed_at=current,
                            error=str(exc), retry_at=retry_at)
            predictions_updated = _persist_club_predictions(
                cache_collection, comp, math_engine, clubelo_status
            )
            pre_match_archived = archive_pre_match_club_predictions(
                archive_collections, cache_collection, comp, now=observation_time(),
            )
            forecasts_frozen = _freeze_due_forecasts(cache_collection, archive_collections, math_engine, comp, current if now is not None else datetime.now(timezone.utc))
            evaluation_captured = capture_evaluation()
            return {
                "status": "skipped" if budget_blocked else "failed",
                **({"reason": "provider_budget_blocked"} if budget_blocked else {}),
                "source": "odds_api",
                "observed_at": current.isoformat(),
                "error": str(exc),
                "provider_calls": 0 if budget_blocked else 1,
                "mutated": True,
                "buckets": sorted(set(all_due), key=lambda item: list(_bucket_order()).index(item)),
                "fixture_status": fixture_status,
                "clubelo_status": clubelo_status,
                **({"match_intelligence_status": match_intelligence_status} if comp.is_club_competition else {}),
                **({"measured_xg_status": measured_xg_status} if measured_xg_status is not None else {}),
                "archived_results": archived_results,
                "reconstructed_results": reconstructed_results,
                "snapshot_predictions": snapshot_predictions,
                "pre_match_archived": pre_match_archived,
                "forecasts_frozen": forecasts_frozen,
            "evaluation_captured": evaluation_captured,
                **({"team_form_status": team_form_status} if comp.is_club_competition and team_form_status is not None else {}),
                **({"standings_status": standings_status} if standings_status is not None else {}),
            }

        if now is None:
            current = observation_time()
        lookup = _quote_lookup(quotes)
        if comp.is_club_competition:
            _record_discovery(cache_collection, comp, current, "fresh", events=len(quotes))
        available_by_event = {}
        for fixture in fixtures:
            event_id = str(fixture.get("id") or fixture.get("event_id") or "")
            match = lookup.get(event_id)
            if not match or (comp.is_club_competition and not _quote_kickoff_matches(match, fixture)):
                match = _match_by_names(lookup, fixture)
            odds = _extract_odds(match) if match else {}
            if event_id and match:
                available_by_event[event_id] = (match, odds)
            if event_id and odds:
                _store_fixture_odds(cache_collection, comp, event_id, odds, match, current)
        if manual:
            for fixture in fixtures:
                event_id = str(fixture.get("id") or fixture.get("event_id") or "")
                kickoff = fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
                if not event_id or not kickoff or fixture.get("completed") or parse_time(kickoff) <= current:
                    continue
                quote, odds = available_by_event.get(event_id, (None, {}))
                # Missing provider events do not become invented observations.
                if quote is not None:
                    append_odds_snapshot(cache_collection, comp, event_id, "manual", current, odds,
                                         status="fresh" if odds else "unavailable",
                                         kickoff_at=kickoff if comp.is_club_competition else None)
        for event_id, (fixture, due) in due_by_event.items():
            # Missing historical windows become explicit missed buckets; only
            # the current (closest-to-kickoff) observation is recorded.
            for bucket in due[:-1]:
                mark_bucket(cache_collection, comp, event_id, bucket, status="unavailable", observed_at=current, error="missed")
            match, odds = available_by_event.get(event_id, (None, {}))
            observed_bucket = due[-1]
            kickoff = fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
            snapshot_kickoff = kickoff if comp.is_club_competition else None
            if match is None:
                append_odds_snapshot(
                    cache_collection, comp, event_id, observed_bucket, current, {}, status="unavailable",
                    error="event not returned by odds provider", kickoff_at=snapshot_kickoff,
                )
                mark_bucket(cache_collection, comp, event_id, observed_bucket, status="unavailable", observed_at=current, error="event not returned by odds provider")
            else:
                snapshot_status = "fresh" if odds else "unavailable"
                append_odds_snapshot(cache_collection, comp, event_id, observed_bucket, current, odds,
                                     status=snapshot_status, kickoff_at=snapshot_kickoff)
                mark_bucket(cache_collection, comp, event_id, observed_bucket, status="fresh" if odds else "unavailable", observed_at=current)
                if odds:
                    _store_fixture_odds(cache_collection, comp, event_id, odds, match, current)
        _persist_club_predictions(cache_collection, comp, math_engine, clubelo_status)
        pre_match_archived = archive_pre_match_club_predictions(
            archive_collections, cache_collection, comp, now=observation_time(),
        )
        forecasts_frozen = _freeze_due_forecasts(cache_collection, archive_collections, math_engine, comp, current if now is not None else datetime.now(timezone.utc))
        evaluation_captured = capture_evaluation()
        return {
            "status": "success",
            "provider_calls": 1,
            "mutated": True,
            "buckets": sorted(set(all_due), key=lambda item: list(_bucket_order()).index(item)),
            "events": len(due_by_event),
            "odds_status": {"status": "fresh" if any(odds for _, odds in available_by_event.values()) else "unavailable",
                            "source": "odds_api", "observed_at": current.isoformat(),
                            "events": sum(bool(odds) for _, odds in available_by_event.values())},
            "fixture_status": fixture_status,
            "clubelo_status": clubelo_status,
            **({"match_intelligence_status": match_intelligence_status} if comp.is_club_competition else {}),
            **({"measured_xg_status": measured_xg_status} if measured_xg_status is not None else {}),
            "archived_results": archived_results,
            "reconstructed_results": reconstructed_results,
            "snapshot_predictions": snapshot_predictions,
            "pre_match_archived": pre_match_archived,
            "forecasts_frozen": forecasts_frozen,
            "evaluation_captured": evaluation_captured,
            "discovery": discovery_due,
            **({"team_form_status": team_form_status} if comp.is_club_competition and team_form_status is not None else {}),
            **({"standings_status": standings_status} if standings_status is not None else {}),
        }
    finally:
        stop_heartbeat.set()
        if heartbeat is not None:
            heartbeat.join(timeout=1)
        cache_collection.delete_one({"_id": lease_id, "lease_token": lease_token})


def _close_quote_retry_due(claimed, kickoff, current):
    close = claimed.get("t15m") if isinstance(claimed, dict) else None
    if not isinstance(close, dict) or close.get("status") != "failed" or not close.get("retry_at"):
        return False
    try:
        return parse_time(close["retry_at"]) <= current < parse_time(kickoff) - timedelta(minutes=15)
    except (TypeError, ValueError):
        return False


def _renew_maintenance_lease(cache, lease_id, token, current, seconds):
    result = cache.update_one({"_id": lease_id, "lease_token": token},
        {"$set": {"lease_until": (current + timedelta(seconds=seconds)).isoformat()}}, upsert=False)
    return bool(getattr(result, "matched_count", 0))


def _freeze_due_forecasts(cache_collection, archive_collections, math_engine, competition, now) -> int:
    if archive_collections is None or math_engine is None:
        return 0
    archive = collection_for(archive_collections, competition)
    archive_cached_model_tips(archive, cache_collection, competition, now=now)
    return freeze_due_comparisons(
        PredictionService.for_competition(math_engine, competition, cache_collection=cache_collection), cache_collection, archive, competition, now,
    )


def _fixtures(cache_collection, competition) -> list[dict]:
    document = find_competition_document(cache_collection, competition, "matches_cache") or {}
    return document.get("data") or []


def _refresh_standings(cache_collection, competition, fetcher, current, *, manual=False, observed_at_fn=None):
    """Refresh a cached ESPN table once per day without erasing a good table."""
    comp = get_competition(competition)
    document = find_competition_document(cache_collection, comp, "standings_cache") or {}
    rows = document.get("data") or []
    observed_at = document.get("observed_at")
    try:
        last_attempt = parse_time(document.get("last_attempt_at") or observed_at) if (document.get("last_attempt_at") or observed_at) else datetime.fromtimestamp(
            float(document.get("timestamp", 0)), timezone.utc,
        )
    except (TypeError, ValueError, OverflowError):
        last_attempt = None
    if not manual and last_attempt and timedelta(0) <= current - last_attempt < DISCOVERY_INTERVAL:
        return {
            "status": document.get("last_attempt_status") or ("fresh" if rows else "failed"),
            "source": "cache",
            "observed_at": observed_at,
            "error": document.get("last_attempt_error"),
            "changed": False,
        }
    try:
        data = fetcher(competition=comp) or []
        if not data or not any(
            isinstance(table, dict) and table.get("rows")
            for table in data
        ):
            raise ValueError("ESPN returned no standings rows")
        if observed_at_fn:
            current = observed_at_fn()
        changed = data != rows
        cache_collection.update_one(
            {"_id": competition_document_id(comp, "standings_cache")},
            {"$set": {
                "competition": comp.id,
                "source": "espn",
                "status": "fresh",
                "timestamp": current.timestamp(),
                "observed_at": current.isoformat(),
                "last_attempt_at": current.isoformat(),
                "last_attempt_status": "fresh",
                "last_attempt_error": None,
                "data": data,
            }},
            upsert=True,
        )
        return {"status": "fresh", "source": "espn", "observed_at": current.isoformat(), "changed": changed}
    except Exception as exc:
        status = "stale" if rows else "failed"
        try:
            cache_collection.update_one(
                {"_id": competition_document_id(comp, "standings_cache")},
                {"$set": {
                    "competition": comp.id,
                    "status": status,
                    "last_attempt_at": current.isoformat(),
                    "last_attempt_status": status,
                    "last_attempt_error": str(exc),
                }},
                upsert=True,
            )
        except Exception:
            pass
        return {
            "status": status,
            "source": document.get("source", "espn"),
            "observed_at": observed_at,
            "error": str(exc),
            "changed": False,
        }


def _recent_club_fixtures(cache_collection, competition, current, *, close_quote_refresh=False):
    if not competition.is_club_competition:
        return None
    document = find_competition_document(cache_collection, competition, "matches_cache") or {}
    fixtures = document.get("data")
    if document.get("status") != "fresh" or not isinstance(fixtures, list) or not fixtures:
        return None
    try:
        observed = parse_time(document["observed_at"])
    except (KeyError, TypeError, ValueError):
        return None
    live = False
    for fixture in fixtures:
        if fixture.get("completed") or fixture.get("actual_score"):
            continue
        try:
            kickoff = parse_time(fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time"))
        except (TypeError, ValueError):
            continue
        if close_quote_refresh:
            deadline = kickoff - timedelta(minutes=15)
            window_start = deadline - timedelta(minutes=CLOSE_QUOTE_LEAD_MINUTES)
            if observed < window_start <= current < deadline:
                return None
        if kickoff - timedelta(hours=1) <= current:
            live = True
            if not close_quote_refresh:
                break
    interval = FIXTURE_LIVE_INTERVAL if live else DISCOVERY_INTERVAL
    if not timedelta(0) <= current - observed < interval:
        return None
    return {
        "status": "fresh", "source": "cache", "observed_at": document["observed_at"],
        "fixtures": len(fixtures), "changed": False,
    }


def _recent_club_ratings(cache_collection, competition, current):
    document = find_competition_document(cache_collection, competition, "clubelo_ratings") or {}
    if document.get("status") not in {"fresh", "stale"} or not document.get("rows"):
        return None
    try:
        age = current - parse_time(document["observed_at"])
    except (KeyError, TypeError, ValueError):
        return None
    interval = DISCOVERY_INTERVAL if document["status"] == "fresh" else timedelta(hours=1)
    return document if timedelta(0) <= age < interval else None


def _persist_club_predictions(cache_collection, competition, math_engine, clubelo_status, *, match_ids=None) -> int:
    """Persist open club fixture predictions for cache-only public reads."""
    comp = get_competition(competition)
    if not comp.is_club_competition or math_engine is None:
        return 0
    document = find_competition_document(cache_collection, comp, "matches_cache") or {}
    fixtures = document.get("data")
    if not isinstance(fixtures, list) or not fixtures:
        return 0

    # Reuse the same enrichment path as match presentation. This runs only
    # inside authenticated maintenance; public cache reads remain read-only.
    from src.routes.matches import _enrich_edge, _is_completed_match
    from src.services.ucl_simulation import _normalised_matrix_dict

    prediction_fields = (
        "model_tip", "top_tip", "pool_tip", "pool_status", "status", "source_status",
        "source", "observed_at", "source_mode", "model_version", "input_provenance",
        "provenance", "source_inputs", "xg_home", "xg_away", "xg", "probabilities",
        "base_probabilities", "matrix", "score_matrix", "max_xp",
        "context", "match_context", "elo_home_share", "market_home_share", "edge_home",
        "regulation_matrix", "matrix_basis", "probability_basis", "xp_tips",
    )
    originals = {
        str(match.get("id") or match.get("event_id")): dict(match)
        for match in fixtures
        if isinstance(match, dict) and (match.get("id") or match.get("event_id"))
    }
    matches = [
        match for match in fixtures
        if isinstance(match, dict) and not _is_completed_match(match)
        and (match_ids is None or str(match.get("id") or match.get("event_id")) in match_ids)
    ]
    if not matches:
        return 0
    if comp.id == "epl2026":
        from src.services.epl_model_refresh import refresh_epl_goal_model
        refresh_epl_goal_model(cache_collection)
    _enrich_edge(matches, math_engine, None, comp, cache_collection)

    updated = 0
    for match in matches:
        match_id = str(match.get("id") or match.get("event_id") or "")
        original = originals.get(match_id) or {}
        previous = {key: original[key] for key in prediction_fields if key in original}
        previous_matrix = previous.get("matrix")
        if _normalised_matrix_dict(previous_matrix) is None:
            previous_matrix = previous.get("score_matrix")
        if (
            previous
            and _normalised_matrix_dict(match.get("matrix")) is None
            and _normalised_matrix_dict(previous_matrix) is not None
        ):
            # Keep a previously produced model payload intact if this refresh
            # cannot produce a replacement matrix from the available inputs.
            for key in prediction_fields:
                if key in previous:
                    if key == "matrix" and _normalised_matrix_dict(previous.get(key)) is None:
                        match.pop(key, None)
                        continue
                    match[key] = previous[key]
                else:
                    match.pop(key, None)
        if match != original:
            updated += 1

    if updated:
        with _club_view_write(cache_collection, comp):
            cache_collection.update_one(
                {"_id": competition_document_id(comp, "matches_cache")},
                {"$set": {"data": fixtures}},
                upsert=True,
            )
        _invalidate_ucl_simulation_cache(cache_collection, comp)
    return updated


def _valid_model_probabilities(value) -> bool:
    if not isinstance(value, Mapping) or set(value) != {"home", "draw", "away"}:
        return False
    if any(isinstance(value[key], bool) for key in ("home", "draw", "away")):
        return False
    try:
        probabilities = [float(value[key]) for key in ("home", "draw", "away")]
    except (TypeError, ValueError):
        return False
    return all(math.isfinite(item) and 0 <= item <= 1 for item in probabilities) and math.isclose(
        sum(probabilities), 1.0, rel_tol=1e-9, abs_tol=1e-6,
    )


def _native_goal_tip_is_timely(fixture, competition, kickoff, observed):
    competition_id = get_competition(competition).id
    version = _GOAL_TIP_VERSIONS.get(competition_id)
    if (fixture.get("source_mode") != "team-strength" or not version or fixture.get("model_version") != version
            or fixture.get("status") not in {"fresh", "stale"}
            or not _valid_model_probabilities(fixture.get("probabilities"))):
        return False
    context = fixture.get("match_context") or fixture.get("context")
    provenance = fixture.get("input_provenance")
    source = provenance.get("team_strength") if isinstance(provenance, Mapping) else None
    if not isinstance(context, Mapping) or not isinstance(source, Mapping):
        return False
    try:
        model_available = parse_time(source.get("observed_at"))
        return (
            context.get("competition") == competition_id and context.get("stage") == "league"
            and parse_time(context.get("commence_time")) == kickoff
            and bool(source.get("model_sha256")) and model_available <= observed <= kickoff - timedelta(minutes=15)
        )
    except (TypeError, ValueError, OverflowError):
        return False


def archive_pre_match_club_predictions(archive_collections, cache_collection, competition, *, now=None) -> int:
    """Archive existing club cache predictions before kickoff, outside model evaluation."""
    comp = get_competition(competition)
    if not comp.is_club_competition or archive_collections is None or cache_collection is None:
        return 0
    archive = collection_for(archive_collections, comp)
    if archive is None:
        return 0
    current = parse_time(now or datetime.now(timezone.utc))
    document = find_competition_document(cache_collection, comp, "matches_cache") or {}
    fixtures = document.get("data")
    if not isinstance(fixtures, list):
        return 0
    archive_rows = {
        str(row["_id"]): row
        for row in archive.find({}, _PRE_MATCH_ARCHIVE_PROJECTION)
        if isinstance(row, Mapping) and row.get("_id") is not None
    }
    archive_index = build_archive_id_index({
        archive_id: {"metadata": row.get("metadata") or {}}
        for archive_id, row in archive_rows.items()
    })[0]

    archived = 0
    wrote_archive = False
    for fixture in fixtures:
        if not isinstance(fixture, Mapping):
            continue
        event_id = str(fixture.get("id") or fixture.get("event_id") or "").strip()
        if not event_id or fixture.get("completed") or fixture.get("actual_score") or fixture.get("score_90"):
            continue
        status = str(fixture.get("status") or "").lower()
        if status in {"complete", "completed", "final", "post", "live", "in progress"}:
            continue
        raw = fixture.get("raw_match") if isinstance(fixture.get("raw_match"), Mapping) else {}
        kickoff_value = fixture.get("commence_time") or raw.get("commence_time")
        try:
            kickoff = parse_time(kickoff_value)
            observed = parse_time(fixture.get("observed_at"))
            model_tip = bounded_score(fixture.get("model_tip") or fixture.get("top_tip"))
            top_tip = bounded_score(fixture.get("top_tip") or model_tip)
        except (TypeError, ValueError, OverflowError):
            continue
        if current >= kickoff or observed > current or observed >= kickoff:
            continue
        prediction_context = fixture.get("match_context") or fixture.get("context")
        if isinstance(prediction_context, Mapping) and prediction_context.get("commence_time"):
            try:
                if parse_time(prediction_context["commence_time"]) != kickoff:
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
        if (fixture.get("source_mode") not in _PROVIDER_TIP_MODES
                and not _native_goal_tip_is_timely(fixture, comp, kickoff, observed)):
            continue
        if fixture.get("status") not in {"fresh", "stale"}:
            continue
        if not fixture.get("model_version") or not _valid_model_probabilities(fixture.get("probabilities")):
            continue
        provenance_maps = tuple(
            provenance for provenance in (fixture.get("provenance"), fixture.get("input_provenance"))
            if isinstance(provenance, Mapping) and provenance
        )
        if not provenance_maps:
            continue
        invalid_source_time = False
        for provenance in provenance_maps:
            for source in provenance.values():
                if not isinstance(source, Mapping) or source.get("observed_at") is None:
                    continue
                try:
                    source_observed = parse_time(source["observed_at"])
                except (TypeError, ValueError, OverflowError):
                    invalid_source_time = True
                    break
                if source_observed > current or source_observed >= kickoff:
                    invalid_source_time = True
                    break
            if invalid_source_time:
                break
        if invalid_source_time:
            continue

        home = fixture.get("home_team") or raw.get("home_team")
        away = fixture.get("away_team") or raw.get("away_team")
        if not isinstance(home, str) or not home or not isinstance(away, str) or not away:
            continue
        archive_id = event_id if event_id in archive_rows else archive_index.get((
            _canon_team(home), _canon_team(away), str(kickoff_value)[:10],
        ))
        archive_id = str(archive_id or event_id)
        archive_fields = _archive_insert_fields(fixture, str(kickoff_value))
        prediction = {
            key.removeprefix("prediction."): deepcopy(value)
            for key, value in archive_fields.items()
            if key.startswith("prediction.")
        }
        prediction.update({
            key: deepcopy(fixture[key])
            for key in _CLUB_ARCHIVE_PREDICTION_FIELDS
            if key in fixture
        })
        prediction.update({
            "model_tip": model_tip,
            "top_tip": top_tip,
            "tip_archive_source": "maintenance",
            "tip_archived_at": current.isoformat(),
        })
        prediction.pop("frozen_at", None)
        prediction.pop("evaluation_forecast", None)

        existing = archive_rows.get(archive_id)
        if existing:
            existing_prediction = existing.get("prediction") if isinstance(existing.get("prediction"), Mapping) else {}
            result = existing.get("post_match_result") if isinstance(existing.get("post_match_result"), Mapping) else {}
            if (existing_prediction.get("frozen_at") or "evaluation_forecast" in existing_prediction
                    or str(result.get("status") or "").lower() in {"complete", "completed", "final", "post", "live", "in progress"}
                    or result.get("actual_score")):
                continue
            old_observed_value = existing_prediction.get("observed_at")
            try:
                old_observed = parse_time(old_observed_value) if old_observed_value is not None else None
            except (TypeError, ValueError, OverflowError):
                old_observed = None
            old_kickoff_value = (existing.get("metadata") or {}).get("commence_time")
            try:
                kickoff_changed = (
                    event_id == archive_id and old_kickoff_value is not None and parse_time(old_kickoff_value) != kickoff
                )
            except (TypeError, ValueError, OverflowError):
                kickoff_changed = False
            if not kickoff_changed and old_observed is not None and old_observed >= observed:
                continue
            query = {
                "_id": archive_id,
                "prediction.frozen_at": {"$exists": False},
                "prediction.evaluation_forecast": {"$exists": False},
                "post_match_result.status": {"$ne": "completed"},
            }
            if "observed_at" in existing_prediction:
                query["prediction.observed_at"] = old_observed_value
            else:
                query["prediction.observed_at"] = {"$exists": False}
            update = {"$set": {f"prediction.{key}": value for key, value in prediction.items()}}
            if kickoff_changed:
                query["metadata.commence_time"] = old_kickoff_value
                update["$set"]["metadata.commence_time"] = str(kickoff_value)
        else:
            query = {"_id": event_id}
            insert_fields = {
                key: value for key, value in archive_fields.items()
                if not key.startswith("prediction.")
            }
            insert_fields["competition"] = comp.id
            insert_fields["prediction"] = prediction
            update = {"$setOnInsert": {
                **insert_fields,
            }}
        with _club_view_write(cache_collection, comp):
            result = archive.update_one(query, update, upsert=not bool(existing))
        if (getattr(result, "matched_count", 0) or getattr(result, "upserted_id", None)):
            archived += 1
            wrote_archive = True

    if wrote_archive:
        invalidate_archive_mem_cache(archive)
    return archived


def _invalidate_ucl_simulation_cache(cache_collection, competition) -> None:
    comp = get_competition(competition)
    if comp.id != "ucl2026":
        return
    cache_collection.update_one(
        {"_id": competition_document_id(comp, "ucl_simulation")},
        {"$set": {"timestamp": 0}},
        upsert=False,
    )


def _discovery_due(cache_collection, competition, current: datetime) -> bool:
    comp = get_competition(competition)
    if not comp.is_club_competition:
        return False
    if comp.id == "epl2026" and not any(
        not fixture.get("completed")
        and current <= parse_time(fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")) <= current + timedelta(days=7)
        for fixture in _fixtures(cache_collection, comp)
        if fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
    ):
        return False
    document = find_competition_document(cache_collection, comp, "odds_discovery_state") or {}
    try:
        observed_at = parse_time(document.get("last_attempt_at") if document.get("status") == "failed" else document.get("observed_at"))
    except (TypeError, ValueError):
        return True
    elapsed = current - observed_at
    interval = timedelta(hours=1) if document.get("status") == "failed" else DISCOVERY_INTERVAL
    return elapsed < timedelta(0) or elapsed >= interval


def _record_discovery(cache_collection, competition, current: datetime, status: str, *, events: int = 0, error: str | None = None) -> None:
    comp = get_competition(competition)
    cache_collection.update_one(
        {"_id": competition_document_id(comp, "odds_discovery_state")},
        {"$set": {
            "competition": comp.id,
            "source": "odds_api",
            "status": status,
            "last_attempt_at": current.isoformat(),
            **({"observed_at": current.isoformat(), "last_successful_at": current.isoformat()} if status == "fresh" else {}),
            "events": events,
            "error": error,
        }},
        upsert=True,
    )


def _refresh_fixtures(cache_collection, competition, fetcher, current, *, manual=False, observed_at_fn=None,
                      store_espn_odds=False, espn_before_cutoff=False) -> dict:
    """Refresh the fixture skeleton without collecting paid enrichment."""
    comp = get_competition(competition)
    fetch_now = current
    days_back = 30
    days_forward = 75
    if comp.id in {"ucl2026", "epl2026"}:
        start_year = int(comp.season.split("/", 1)[0])
        season_start = current.replace(year=start_year, month=8 if comp.id == "epl2026" else 7, day=1)
        season_end = current.replace(year=start_year + 1, month=6, day=30)
        fetch_now = min(max(current, season_start), season_end)
        days_back = (fetch_now.date() - season_start.date()).days
        days_forward = (season_end.date() - fetch_now.date()).days
    kwargs = {
        "competition": comp,
        "now": fetch_now,
        "days_back": days_back,
        "days_forward": days_forward,
        "chunk_days": 7,
    }
    if manual:
        kwargs["use_cache"] = False
        kwargs["require_complete"] = True
    try:
        fixtures = fetcher(**kwargs) or []
        if manual and not fixtures:
            raise ValueError("ESPN returned no fixture rows")
    except Exception as exc:
        previous = find_competition_document(cache_collection, comp, "matches_cache") or {}
        return {"status": "stale" if previous.get("data") else "failed", "source": "espn",
                "observed_at": previous.get("observed_at"), "error": str(exc)}
    if observed_at_fn:
        current = observed_at_fn()
    existing_document = find_competition_document(cache_collection, comp, "matches_cache") or {}
    previous_data = existing_document.get("data") or []
    existing = {
        str(item.get("id") or item.get("event_id")): dict(item)
        for item in previous_data
        if isinstance(item, dict) and (item.get("id") or item.get("event_id"))
    }
    espn_quote_ids = []
    rescheduled = set()
    for fixture in fixtures:
        if not isinstance(fixture, dict):
            continue
        event_id = str(fixture.get("id") or fixture.get("event_id") or "")
        if not event_id:
            continue
        match = dict(existing.get(event_id) or {})
        if comp.is_club_competition and match.get("commence_time") and fixture.get("commence_time"):
            try:
                moved = parse_time(match["commence_time"]) != parse_time(fixture["commence_time"])
            except (TypeError, ValueError):
                moved = False
            if moved:
                rescheduled.add(event_id)
                match["odds_schedule_changed_at"] = current.isoformat()
                for key in ("odds", "odds_status", "odds_observed_at", "odds_provenance",
                            "espn_prematch_odds", "paid_prematch_odds", "bookmakers"):
                    match.pop(key, None)
        match.update({key: fixture.get(key) for key in (
            "id", "home_team", "away_team", "home_team_id", "away_team_id", "provider_namespace", "home_logo", "away_logo",
            "commence_time", "round", "completed", "result_status", "actual_score", "stage", "leg", "tie_id",
            "first_leg_score", "score_90", "score_aet", "is_ko_phase",
        ) if key in fixture})
        raw_match = dict(match.get("raw_match") or {})
        if event_id in rescheduled:
            for key in ("odds", "odds_status", "odds_observed_at", "odds_provenance", "bookmakers"):
                raw_match.pop(key, None)
        raw_match.update({
            "id": event_id,
            "home_team": match.get("home_team"),
            "away_team": match.get("away_team"),
            "commence_time": match.get("commence_time"),
            "round": match.get("round", ""),
        })
        if match.get("bookmakers"):
            raw_match["bookmakers"] = match["bookmakers"]
        match["raw_match"] = raw_match
        if store_espn_odds and _use_espn_odds(match, fixture, current, before_cutoff=espn_before_cutoff):
            espn_quote_ids.append(event_id)
        match.setdefault("status", "unavailable")
        match.setdefault("source", "cache")
        existing[event_id] = match
    data = sorted(existing.values(), key=lambda item: item.get("commence_time", ""))
    changed = data != previous_data
    with _club_view_write(cache_collection, comp):
        if rescheduled:
            cache_collection.update_one(
                {"_id": competition_document_id(comp, "odds_bucket_state")},
                {"$set": {f"events.{event_id}": {} for event_id in rescheduled}}, upsert=True,
            )
        cache_collection.update_one(
            {"_id": competition_document_id(comp, "matches_cache")},
            {"$set": {
                "competition": comp.id,
                "timestamp": current.timestamp(),
                "observed_at": current.isoformat(),
                "source": "espn",
                "status": "fresh",
                "data": data,
            }},
            upsert=True,
        )
    if changed:
        _invalidate_ucl_simulation_cache(cache_collection, comp)
    goal_model_status = None
    if comp.id == "epl2026":
        from src.services.epl_model_refresh import refresh_epl_goal_model
        goal_model_status = refresh_epl_goal_model(cache_collection, now=current, observed_at_fn=observed_at_fn)
    return {
        "status": "fresh",
        "source": "espn",
        "observed_at": current.isoformat(),
        "fixtures": len(data),
        "changed": changed,
        **({"goal_model_status": goal_model_status} if goal_model_status is not None else {}),
        **({"espn_quote_ids": espn_quote_ids} if espn_quote_ids else {}),
    }


def _bulk_quotes(provider, competition):
    if hasattr(provider, "get_competition_odds"):
        return provider.get_competition_odds(competition, market="h2h,totals") or []
    return provider.get_world_cup_odds(market="h2h,totals") or []


def _quote_lookup(quotes) -> dict:
    lookup = {}
    for quote in quotes or []:
        event_id = str(quote.get("id") or quote.get("event_id") or "")
        if event_id:
            lookup[event_id] = quote
    return lookup


def _match_by_names(lookup, fixture):
    home, away = fixture.get("home_team"), fixture.get("away_team")
    for quote in lookup.values():
        same_teams = (
            _normalise_team(quote.get("home_team")) == _normalise_team(home)
            and _normalise_team(quote.get("away_team")) == _normalise_team(away)
        )
        if same_teams and _quote_kickoff_matches(quote, fixture):
            return quote
    return None


def _quote_kickoff_matches(quote, fixture):
    fixture_kickoff = fixture.get("commence_time") or (fixture.get("raw_match") or {}).get("commence_time")
    quote_kickoff = quote.get("commence_time")
    if not fixture_kickoff or not quote_kickoff:
        return True
    try:
        return abs((parse_time(fixture_kickoff) - parse_time(quote_kickoff)).total_seconds()) <= 300
    except (TypeError, ValueError):
        return False


def _extract_odds(quote):
    direct = quote.get("odds")
    if isinstance(direct, dict):
        source = direct.get("odds") if isinstance(direct.get("odds"), dict) else direct
        try:
            values = {key: float(source[key]) for key in ("home", "draw", "away")}
            for key in ("over25", "under25"):
                if key in source:
                    values[key] = float(source[key])
            if any(not math.isfinite(value) or value <= 1.0 for value in values.values()):
                return {}
            return values
        except (KeyError, TypeError, ValueError):
            pass
    bookmakers = quote.get("bookmakers") or []
    if not bookmakers:
        return {}
    try:
        odds = extract_odds({
            "home_team": quote.get("home_team"),
            "away_team": quote.get("away_team"),
            "bookmakers": bookmakers,
        })
    except (TypeError, ValueError, KeyError):
        return {}
    return {key: float(value) for key, value in odds.items() if key in {"home", "draw", "away", "over25", "under25"}}


def _normalise_team(value):
    name = str(value or "")
    return " ".join(TEAM_MAPPING.get(name, name).casefold().split())


def _use_espn_odds(match, fixture, current, *, before_cutoff=False):
    if match.get("completed") or not fixture.get("espn_odds_observed_at"):
        return False
    try:
        kickoff = parse_time(match.get("commence_time"))
        observed = parse_time(fixture["espn_odds_observed_at"])
    except (TypeError, ValueError):
        return False
    if kickoff.tzinfo is None or current >= kickoff or source_status("fresh", observed, now=current) != "fresh":
        return False
    if before_cutoff and observed > kickoff - timedelta(minutes=15):
        return False
    odds = _extract_odds({"odds": fixture.get("espn_odds")})
    if not odds:
        return False
    previous_observed = match.get("odds_observed_at")
    provider = (match.get("odds_provenance") or {}).get("source")
    deadline = kickoff - timedelta(minutes=15)
    keep_display = False
    if _extract_odds(match) and source_status(match.get("odds_status"), previous_observed, now=current) == "fresh":
        previous_time = parse_time(previous_observed)
        if previous_time <= deadline and (provider != "espn" or previous_time >= observed):
            return False
        keep_display = provider != "espn" or previous_time >= observed
    preserved_quote = False
    if observed <= deadline:
        preserved = match.get("espn_prematch_odds") or {}
        try:
            preserved_time = parse_time(preserved.get("observed_at"))
        except (TypeError, ValueError):
            preserved_time = None
        if (preserved.get("kickoff_at") != kickoff.isoformat() or preserved_time is None
                or preserved_time.tzinfo is None or not observed <= preserved_time <= deadline):
            match["espn_prematch_odds"] = {
                "kickoff_at": kickoff.isoformat(), "odds": odds, "source": "espn",
                "observed_at": observed.isoformat(), "status": "fresh",
            }
            preserved_quote = True
    if keep_display:
        return preserved_quote
    from src.routes.matches import _synth_bookmakers
    bookmakers = _synth_bookmakers(odds, match.get("home_team"), match.get("away_team"))
    _apply_fixture_odds(match, odds, {"id": fixture.get("id") or fixture.get("event_id"),
                                     "bookmakers": bookmakers}, observed, "espn")

    return True

def _apply_fixture_odds(match, odds, quote, observed_at, source):
    timestamp = observed_at.isoformat()
    previous_source = (match.get("odds_provenance") or {}).get("source")
    provenance = {"source": source, "observed_at": timestamp,
                  "provider_event_id": str(quote.get("id") or quote.get("event_id") or "")}
    if match.get("commence_time"):
        provenance["kickoff_at"] = match["commence_time"]
    match.update(odds=odds, odds_status="fresh", odds_observed_at=timestamp, odds_provenance=provenance,
                 status="fresh", source_status="fresh", source=source)
    raw_match = match.setdefault("raw_match", {})
    raw_match.update(odds_status="fresh", odds_observed_at=timestamp, odds_provenance=provenance)
    if quote.get("bookmakers"):
        match["bookmakers"] = raw_match["bookmakers"] = quote["bookmakers"]
    elif previous_source == "espn" and source == "odds_api":
        match.pop("bookmakers", None)
        raw_match.pop("bookmakers", None)


def _store_fixture_odds(cache_collection, competition, event_id, odds, quote, observed_at):
    comp = get_competition(competition)
    document = find_competition_document(cache_collection, comp, "matches_cache") or {}
    data = list(document.get("data") or [])
    for match in data:
        if str(match.get("id") or match.get("event_id")) != str(event_id):
            continue
        _apply_fixture_odds(match, odds, quote, observed_at, "odds_api")
        if comp.is_club_competition and not match.get("completed"):
            previous = match.get("paid_prematch_odds") or {}
            try:
                kickoff = parse_time(match.get("commence_time"))
                timely = observed_at <= kickoff - timedelta(minutes=15)
            except (TypeError, ValueError):
                timely = False
            if timely and previous.get("kickoff_at") == kickoff.isoformat():
                try:
                    timely = observed_at >= parse_time(previous.get("observed_at"))
                except (TypeError, ValueError):
                    pass
            if timely:
                match["paid_prematch_odds"] = {
                    "kickoff_at": kickoff.isoformat(), "odds": odds, "source": "odds_api",
                    "observed_at": observed_at.isoformat(), "status": "fresh", "provenance": match["odds_provenance"],
                }
        break
    with _club_view_write(cache_collection, comp):
        cache_collection.update_one(
            {"_id": competition_document_id(comp, "matches_cache")},
            {"$set": {"data": data}},
            upsert=True,
        )


def _sync_completed_results(archive_collection, fixtures, competition, *, cache_collection=None) -> int:
    """Persist completed fixtures while preserving only real pre-match tips."""
    changed = 0
    for fixture in fixtures:
        event_id = str(fixture.get("id") or fixture.get("event_id") or "")
        actual_score = fixture.get("actual_score")
        if not event_id or not fixture.get("completed") or not _valid_score(actual_score):
            continue
        existing = archive_collection.find_one({"_id": event_id}) or {}
        metadata = dict(existing.get("metadata") or {})
        metadata.update({
            "competition": get_competition(competition).id,
            "home_team": fixture.get("home_team"),
            "away_team": fixture.get("away_team"),
            "home_disp": DISPLAY_MAPPING.get(fixture.get("home_team"), fixture.get("home_team")),
            "away_disp": DISPLAY_MAPPING.get(fixture.get("away_team"), fixture.get("away_team")),
            "is_ko_phase": fixture.get("is_ko_phase") is True or _is_ko_round(fixture.get("round", "")),
            "round": fixture.get("round", ""),
            "commence_time": fixture.get("commence_time"),
            **{key: fixture[key] for key in ("stage", "leg", "tie_id", "first_leg_score", "score_90", "score_aet")
               if key in fixture},
        })
        prediction = dict(existing.get("prediction") or {"top_tip": None, "max_xp": None})
        post = dict(existing.get("post_match_result") or {})
        algo_tip = prediction.get("top_tip") or prediction.get("model_tip")
        if not algo_tip:
            # Preserve an actual saved value, never recalculate a historical prediction.
            native_goal_tip = False
            try:
                cached_tip = bounded_score(fixture.get("model_tip") or fixture.get("top_tip"))
                observed = parse_time(fixture.get("observed_at"))
                kickoff = parse_time(fixture.get("commence_time"))
                native_goal_tip = _native_goal_tip_is_timely(fixture, competition, kickoff, observed)
                eligible = native_goal_tip or (observed < kickoff and fixture.get("source_mode") in _PROVIDER_TIP_MODES)
            except (TypeError, ValueError, OverflowError):
                eligible = False
            if eligible:
                recovered = {"top_tip": cached_tip, "model_tip": cached_tip, "algo_tip_source": "saved_cache",
                             "algo_tip_recovered_at": datetime.now(timezone.utc).isoformat(),
                             "algo_tip_input_observed_at": observed.isoformat()}
                if native_goal_tip:
                    recovered.update({key: deepcopy(fixture[key]) for key in (
                        "source", "source_mode", "model_version", "observed_at", "input_provenance",
                        "context", "probabilities",
                    ) if key in fixture})
                if existing:
                    with _club_view_write(cache_collection, competition):
                        archive_collection.update_one(
                            {"_id": event_id, "prediction.top_tip": {"$in": [None, ""]}, "prediction.model_tip": {"$in": [None, ""]}},
                            {"$set": {f"prediction.{key}": value for key, value in recovered.items()}}, upsert=False,
                        )
                    prediction = dict((archive_collection.find_one({"_id": event_id}) or {}).get("prediction") or {})
                else:
                    prediction.update(recovered)
                algo_tip = prediction.get("top_tip") or prediction.get("model_tip")
        user_tip = prediction.get("user_tip")
        bots = prediction.get("bots") or {}
        post.update({
            "status": "completed",
            "actual_score": actual_score,
            "points_earned": MathEngine.calculate_actual_points(user_tip, actual_score, metadata["is_ko_phase"]) if user_tip else None,
            "algo_points": MathEngine.calculate_actual_points(algo_tip, actual_score, metadata["is_ko_phase"]) if algo_tip else None,
            "bot_points": {
                name: MathEngine.calculate_actual_points(info["tip"], actual_score, metadata["is_ko_phase"])
                for name, info in bots.items() if info.get("tip")
            },
        })
        previous_post = existing.get("post_match_result") or {}
        if get_competition(competition).is_club_competition and previous_post.get("status") == "completed":
            # A model release must not re-grade already stored historical points.
            for field in ("actual_score", "points_earned", "algo_points"):
                if previous_post.get(field) is not None:
                    post[field] = previous_post[field]
            post["bot_points"].update(previous_post.get("bot_points") or {})
        if post == (existing.get("post_match_result") or {}) and metadata == (existing.get("metadata") or {}):
            continue
        with _club_view_write(cache_collection, competition):
            result_write = archive_collection.update_one(
                {"_id": event_id, **({"prediction.user_tip": prediction.get("user_tip"), "prediction.top_tip": prediction.get("top_tip")} if existing else {})},
                {"$set": {
                    "competition": get_competition(competition).id,
                    "metadata": metadata,
                    "post_match_result": post,
                }, "$setOnInsert": {
                    "prediction": prediction,
                    "pre_match_snapshot": existing.get("pre_match_snapshot"),
                }},
                upsert=not bool(existing),
            )
        changed += int(bool(getattr(result_write, "matched_count", 1)) or getattr(result_write, "upserted_id", None) is not None)
    if changed:
        invalidate_archive_mem_cache(archive_collection)
    return changed


def _valid_score(value) -> bool:
    try:
        home, away = str(value).split(":", 1)
        return int(home) >= 0 and int(away) >= 0
    except (TypeError, ValueError):
        return False


def _bucket_order():
    return ("t24h", "t6h", "t75m", "t30m", "t15m")
