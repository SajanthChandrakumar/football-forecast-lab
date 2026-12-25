from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest

from src.competitions import competition_document_id
from src.services.club_views import overview_view_id, prepare_club_views
from src.services.maintenance import (
    _persist_club_predictions,
    _refresh_fixtures,
    _store_fixture_odds,
    _sync_completed_results,
    archive_pre_match_club_predictions,
    run_maintenance,
)
from src.services.model_evaluation import freeze_due_comparisons
from src.services.archive import upsert_archive_entry
from src.services.user_tips import save_historical_tip, save_shared_tip
from test_club_views import ViewCollection, _fixture


class _InsertableCollection(ViewCollection):
    def insert_one(self, document):
        if document["_id"] in self.documents:
            raise RuntimeError("duplicate key")
        self.documents[document["_id"]] = deepcopy(document)

    def delete_one(self, query):
        self.documents.pop(query["_id"], None)


class _SourceWriteTracker(_InsertableCollection):
    def __init__(self, documents=(), *, competition="epl2026"):
        super().__init__(documents)
        self.competition = competition
        self.source_write_fences = []

    def update_one(self, query, update, upsert=False):
        if query.get("_id") == competition_document_id(self.competition, "matches_cache"):
            head = self.documents.get(overview_view_id(self.competition), {})
            self.source_write_fences.append((bool(head.get("active_writers")), head.get("input_revision", 0)))
        return super().update_one(query, update, upsert=upsert)


class _ArchiveWriteTracker(_InsertableCollection):
    def __init__(self, cache, documents=(), *, competition="epl2026"):
        super().__init__(documents)
        self.cache = cache
        self.competition = competition
        self.source_write_fences = []

    def update_one(self, query, update, upsert=False):
        head = self.cache.documents.get(overview_view_id(self.competition), {})
        self.source_write_fences.append((bool(head.get("active_writers")), head.get("input_revision", 0)))
        return super().update_one(query, update, upsert=upsert)

    def replace_one(self, query, replacement, upsert=False):
        head = self.cache.documents.get(overview_view_id(self.competition), {})
        self.source_write_fences.append((bool(head.get("active_writers")), head.get("input_revision", 0)))
        return super().replace_one(query, replacement, upsert=upsert)


def test_fixture_refresh_fetches_before_fencing_only_the_source_write():
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": []}])
    observed_during_fetch = []

    def fetch(**_kwargs):
        head = cache.documents.get(overview_view_id("epl2026"), {})
        observed_during_fetch.append((bool(head.get("active_writers")), head.get("input_revision", 0)))
        return [_fixture()]

    result = _refresh_fixtures(cache, "epl2026", fetch, datetime(2026, 10, 28, tzinfo=timezone.utc))

    assert result["status"] == "fresh"
    assert observed_during_fetch == [(False, 0)]
    assert cache.source_write_fences == [(True, 1)]
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 2


def test_world_cup_fixture_refresh_does_not_create_a_club_view_fence():
    cache = _SourceWriteTracker([{"_id": "wc2026:matches_cache", "data": []}], competition="wc2026")

    _refresh_fixtures(cache, "wc2026", lambda **_kwargs: [_fixture()], datetime(2026, 10, 28, tzinfo=timezone.utc))

    assert cache.documents.get(overview_view_id("wc2026")) is None
    assert overview_view_id("wc2026") not in cache.documents


def test_odds_cache_mutation_is_fenced_after_any_provider_work():
    fixture = _fixture()
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])

    _store_fixture_odds(cache, "epl2026", "game-1", {"home": 2.0, "draw": 3.4, "away": 4.0},
                        {"id": "game-1", "bookmakers": []}, datetime(2026, 10, 28, tzinfo=timezone.utc))

    saved = cache.documents["epl2026:matches_cache"]["data"][0]
    assert saved["odds"] == {"home": 2.0, "draw": 3.4, "away": 4.0}
    assert cache.source_write_fences == [(True, 1)]
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 2


def test_results_only_path_uses_no_paid_provider_and_fences_result_and_fixture_writes():
    now = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": []}])
    archive = _ArchiveWriteTracker(cache, [{
        "_id": "game-1", "metadata": {},
        "prediction": {"user_tip": "1:0", "top_tip": "1:0"},
        "post_match_result": {"status": "pending"},
    }])

    class NoPaidCalls:
        def get_competition_odds(self, *_args, **_kwargs):
            raise AssertionError("results-only maintenance must not request odds")

    fixture = {
        "id": "game-1", "home_team": "Arsenal", "away_team": "Chelsea",
        "commence_time": "2026-10-27T19:00:00Z", "round": "League Phase",
        "completed": True, "actual_score": "1:0",
    }
    result = run_maintenance(
        cache, NoPaidCalls(), archive_collections=archive, competition="epl2026", now=now,
        fixture_fetcher=lambda **_kwargs: [fixture], results_only=True,
    )

    assert result["provider_calls"] == 0
    assert result["archived_results"] == 1
    assert cache.source_write_fences == [(True, 1)]
    assert archive.source_write_fences == [(True, 3)]
    assert archive.documents["game-1"]["post_match_result"]["actual_score"] == "1:0"
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 4
    assert cache.documents[overview_view_id("epl2026")]["active_writers"] == {}


def test_saved_tip_survives_cold_view_patch_failure_and_cache_only_prepare_repairs_it():
    now = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)
    fixture = _fixture()
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])
    archive = _ArchiveWriteTracker(cache)

    result = save_shared_tip(archive, cache, "game-1", "2:1", "epl2026", now=now)

    assert result["ok"] is True and result["points_earned"] is None
    assert result["match_id"] == "game-1"
    assert result["canonical_match_id"] == "game-1"
    assert result["archive_entry"]["prediction"]["user_tip"] == "2:1"
    assert archive.documents["game-1"]["prediction"]["user_tip"] == "2:1"
    assert archive.source_write_fences == [(True, 1)]
    prepared = prepare_club_views({"epl2026": cache}, {"epl2026": archive}, "epl2026", now=now)
    assert prepared["status"] == "success"
    assert cache.documents[overview_view_id("epl2026")]["overview"][0]["user_tip"] == "2:1"


def test_historical_tip_archive_write_is_fenced_when_cache_is_available():
    cache = _SourceWriteTracker()
    archive = _ArchiveWriteTracker(cache, [{
        "_id": "done-1",
        "metadata": {"is_ko_phase": False},
        "prediction": {"user_tip": "1:0"},
        "post_match_result": {"status": "completed", "actual_score": "2:0"},
    }])

    result = save_historical_tip(
        archive, "done-1", "2:0", "epl2026", cache_store=cache,
        now=datetime(2026, 10, 28, 12, tzinfo=timezone.utc),
    )

    assert result["points_earned"] == 10
    assert result["match_id"] == "done-1"
    assert result["canonical_match_id"] == "done-1"
    assert archive.source_write_fences == [(True, 1)]
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 2


def test_saved_model_prediction_is_fenced_after_prediction_work(monkeypatch):
    from src.routes import matches

    fixture = _fixture()
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])

    def enrich(rows, *_args):
        rows[0]["model_tip"] = "2:0"
        rows[0]["top_tip"] = "2:0"

    monkeypatch.setattr(matches, "_enrich_edge", enrich)
    updated = _persist_club_predictions(cache, "epl2026", object(), {"status": "fresh"})

    assert updated == 1
    assert cache.source_write_fences == [(True, 1)]
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 2


def test_epl_application_uses_the_quote_model_in_views_and_live_prediction():
    from starlette.requests import Request
    from src.math_engine import MathEngine
    from src.routes.predict import init_router as prediction_router
    from src.services.club_views import build_match_views
    from src.services.prediction import CLUB_MARKET_ONLY_VERSION, select_match_odds_snapshot
    from test_task3_prediction import NoopLimiter

    fixture = _fixture()
    fixture.update(odds={"home": 1.8, "draw": 3.8, "away": 4.1}, odds_status="fresh",
                   odds_observed_at="2026-11-01T18:35:00Z", odds_provenance={"source": "espn"})
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}
    engine.reload_elo_data = lambda: None

    assert _persist_club_predictions(cache, "epl2026", engine, None) == 1
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert saved["model_version"] == CLUB_MARKET_ONLY_VERSION
    assert saved["source_mode"] == "odds-only"

    views = build_match_views([saved], {}, "epl2026")
    assert views["overview"][0]["model_tip"] == saved["model_tip"]
    assert views["overview"][0]["model_version"] == CLUB_MARKET_ONLY_VERSION

    router = prediction_router(engine, object(), {"epl2026": cache}, NoopLimiter())
    predict = next(route.endpoint for route in router.routes if route.path == "/api/predict")
    result = predict(Request({"type": "http"}), {"match": saved["raw_match"]}, competition="epl2026")
    assert result["model_version"] == CLUB_MARKET_ONLY_VERSION
    assert result["model_tip"] == saved["model_tip"]
    assert result["probabilities"] == saved["probabilities"]

    cache.insert_one({
        "_id": "epl2026:odds_snapshot:game-1:t1h", "competition": "epl2026",
        "event_id": "game-1", "source": "odds_api", "status": "fresh",
        "observed_at": "2026-11-01T18:00:00Z", "odds": {"home": 5.0, "draw": 4.0, "away": 1.6},
    })
    late_prices = {"home": 5.0, "draw": 4.0, "away": 1.6}
    late_at = datetime(2026, 11, 1, 18, 52, tzinfo=timezone.utc)
    _store_fixture_odds(cache, "epl2026", "game-1", late_prices, {"id": "new-quote"}, late_at)
    _persist_club_predictions(cache, "epl2026", engine, None)
    refreshed, = cache.documents["epl2026:matches_cache"]["data"]
    assert refreshed["odds"] == late_prices
    assert refreshed["probabilities"] == saved["probabilities"]
    assert refreshed["model_version"] == CLUB_MARKET_ONLY_VERSION
    after = predict(Request({"type": "http"}), {"match": refreshed["raw_match"]}, competition="epl2026")
    assert after["model_tip"] == refreshed["model_tip"]
    assert after["input_provenance"]["odds"]["observed_at"] == saved["input_provenance"]["odds"]["observed_at"]
    kickoff = datetime.fromisoformat(refreshed["commence_time"])
    snapshot = select_match_odds_snapshot(cache, "game-1", "epl2026", kickoff)
    assert snapshot["odds"] == saved["source_inputs"]["odds"]
    assert snapshot["source"] == "espn"


def test_epl_maintenance_prepares_a_tormodel_prediction_during_a_provider_outage(monkeypatch):
    from src.math_engine import MathEngine
    from src.services import prediction
    from src.services.club_views import build_match_views

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 7, 13, tzinfo=tz)

    monkeypatch.setattr(prediction, "datetime", FixedClock)
    fixture = _fixture()
    fixture["commence_time"] = fixture["raw_match"]["commence_time"] = "2026-12-12T19:00:00Z"
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}

    assert _persist_club_predictions(cache, "epl2026", engine, None) == 1
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    shown, = build_match_views([saved], {}, "epl2026")["overview"]
    assert shown["source_mode"] == "team-strength"
    assert shown["model_version"] == prediction.CLUB_GOALS_NATIVE_VERSION
    assert shown["model_tip"] == saved["model_tip"]


def test_rescheduled_match_recomputes_and_archives_against_the_current_kickoff():
    from starlette.requests import Request
    from src.math_engine import MathEngine
    from src.routes.predict import init_router as prediction_router
    from src.services.prediction import CLUB_MARKET_ONLY_VERSION
    from test_task3_prediction import NoopLimiter

    fixture = _fixture()
    old = fixture["commence_time"]
    new = "2026-11-01T22:00:00Z"
    observed = "2026-11-01T21:40:00Z"
    fixture.update(context={"competition": "epl2026", "stage": "league", "commence_time": old},
                   odds={"home": 1.8, "draw": 3.4, "away": 4.6, "over25": 1.9, "under25": 1.9},
                   odds_status="fresh", odds_observed_at=observed, odds_provenance={"source": "odds_api"})
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])
    archive = _ArchiveWriteTracker(cache, [{"_id": fixture["id"], "metadata": {"commence_time": old},
                                           "prediction": {"user_tip": "0:0", "observed_at": observed}}])
    current = datetime.fromisoformat(observed)
    _refresh_fixtures(cache, "epl2026", lambda **_: [{"id": fixture["id"], "commence_time": new}], current)
    _store_fixture_odds(cache, "epl2026", fixture["id"], fixture["odds"], {"id": "new-quote"}, current)
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}
    engine.reload_elo_data = lambda: None

    assert _persist_club_predictions(cache, "epl2026", engine, None) == 1
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert saved["model_version"] == CLUB_MARKET_ONLY_VERSION
    assert saved["context"]["commence_time"] == new
    router = prediction_router(engine, object(), {"epl2026": cache}, NoopLimiter())
    predict = next(route.endpoint for route in router.routes if route.path == "/api/predict")
    stale_payload = {**fixture["raw_match"], "match_context": fixture["context"]}
    detail = predict(Request({"type": "http"}), {"match": stale_payload}, competition="epl2026")
    assert detail["context"]["commence_time"] == new
    assert detail["model_tip"] == saved["model_tip"]

    assert archive_pre_match_club_predictions(archive, cache, "epl2026", now=current) == 1
    entry = archive.documents[fixture["id"]]
    assert entry["metadata"]["commence_time"] == new
    assert entry["prediction"]["user_tip"] == "0:0"
    assert entry["prediction"]["context"]["commence_time"] == new
    assert archive_pre_match_club_predictions(archive, cache, "epl2026", now=current) == 0


@pytest.mark.parametrize("competition, away", [("epl2026", "Chelsea"), ("ucl2026", "Barcelona")])
@pytest.mark.parametrize("scenario", ["before_kickoff", "recover", "rescheduled", "late", "missing_provenance"])
def test_archive_scores_the_original_team_strength_tip(monkeypatch, competition, away, scenario):
    from src.math_engine import MathEngine
    from src.services import prediction

    now = datetime(2026, 12, 8, 13, tzinfo=timezone.utc)
    kickoff = now + timedelta(hours=5)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(prediction, "datetime", FixedClock)
    fixture = _fixture()
    fixture["commence_time"] = fixture["raw_match"]["commence_time"] = kickoff.isoformat()
    fixture["away_team"] = fixture["raw_match"]["away_team"] = away
    key = competition_document_id(competition, "matches_cache")
    cache = _SourceWriteTracker([{"_id": key, "data": [fixture]}], competition=competition)
    archive = _ArchiveWriteTracker(cache, [{
        "_id": fixture["id"], "prediction": {"user_tip": "0:0"},
        "post_match_result": {"status": "pending"},
    }], competition=competition)
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}
    assert _persist_club_predictions(cache, competition, engine, None) == 1
    saved, = cache.documents[key]["data"]
    tip = saved["model_tip"]
    assert saved["source_mode"] == "team-strength"
    if scenario == "rescheduled":
        saved["commence_time"] = (kickoff + timedelta(hours=1)).isoformat()
    elif scenario == "late":
        saved["observed_at"] = (kickoff - timedelta(minutes=10)).isoformat()
        now = kickoff - timedelta(minutes=9)
    elif scenario == "missing_provenance":
        saved["input_provenance"] = {}
    if scenario != "recover":
        assert archive_pre_match_club_predictions(archive, cache, competition, now=now) == int(scenario == "before_kickoff")
        assert archive_pre_match_club_predictions(archive, cache, competition, now=now) == 0
    completed = {**saved, "completed": True, "actual_score": tip}
    assert _sync_completed_results(archive, [completed], competition, cache_collection=cache) == 1
    stored = archive.documents[fixture["id"]]
    assert stored["prediction"]["user_tip"] == "0:0"
    assert "frozen_at" not in stored["prediction"]
    if scenario in {"before_kickoff", "recover"}:
        assert stored["prediction"]["model_tip"] == tip
        assert stored["prediction"]["model_version"] == saved["model_version"]
        assert stored["prediction"]["input_provenance"] == saved["input_provenance"]
        assert stored["post_match_result"]["algo_points"] == engine.calculate_actual_points(tip, tip)
    else:
        assert stored["prediction"].get("model_tip") is None
        assert stored["post_match_result"]["algo_points"] is None
    assert _sync_completed_results(archive, [completed], competition, cache_collection=cache) == 0


def test_frozen_prediction_archive_writes_are_fenced():
    from test_model_evaluation import FreezeService, _auto_capture_fixtures

    cache = _SourceWriteTracker(_auto_capture_fixtures().documents.values(), competition="ucl2026")
    archive = _ArchiveWriteTracker(cache, [{
        "_id": "game-auto",
        "metadata": {"commence_time": "2026-10-01T12:00:00+00:00"},
        "pre_match_snapshot": {
            "timestamp_recorded": "2026-10-01T10:00:00+00:00",
            "elo_state": {"home_rating": 1600, "away_rating": 1500, "source": "clubelo",
                           "observed_at": "2026-10-01T10:00:00+00:00"},
        },
        "prediction": {"user_tip": "1:1", "top_tip": "3:2"},
        "post_match_result": {"status": "pending", "actual_score": None},
    }], competition="ucl2026")

    frozen = freeze_due_comparisons(
        FreezeService(), cache, archive, "ucl2026", datetime(2026, 10, 1, 11, 50, tzinfo=timezone.utc),
    )

    assert frozen == 1
    saved = archive.documents["game-auto"]["prediction"]
    assert saved["user_tip"] == "1:1"
    assert saved["top_tip"] == "3:2"
    assert archive.source_write_fences
    assert all(active for active, _revision in archive.source_write_fences)
    head = cache.documents[overview_view_id("ucl2026")]
    assert head["input_revision"] == 2 * len(archive.source_write_fences)
    assert head["active_writers"] == {}


def test_evaluation_forecast_archive_write_is_fenced_after_model_work(monkeypatch):
    from src.services import forecast_evaluation

    kickoff = "2026-11-01T19:00:00+00:00"
    observed = "2026-11-01T18:45:00+00:00"
    cache = _SourceWriteTracker([{
        "_id": "epl2026:odds_snapshot:game-1:t15m", "competition": "epl2026",
        "event_id": "game-1", "observed_at": observed, "status": "fresh",
        "odds": {"home": 2.0, "draw": 3.4, "away": 4.0},
    }])
    archive = _ArchiveWriteTracker(cache, [{
        "_id": "game-1", "metadata": {"commence_time": kickoff},
        "pre_match_snapshot": {"timestamp_recorded": "2026-11-01T18:00:00+00:00"},
        "prediction": {}, "post_match_result": {"status": "pending"},
    }])
    monkeypatch.setattr(forecast_evaluation, "build_evaluation_forecast", lambda *_args, **_kwargs: {"captured_at": observed})

    captured = forecast_evaluation.capture_archive_forecasts(
        cache, archive, object(), competition="epl2026",
        now=datetime(2026, 11, 1, 18, 50, tzinfo=timezone.utc),
    )

    assert captured == 1
    assert archive.documents["game-1"]["prediction"]["evaluation_forecast"] == {"captured_at": observed}
    assert archive.source_write_fences == [(True, 1)]
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 2


def test_idle_maintenance_is_cache_only_and_makes_no_paid_request():
    now = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)
    cache = _SourceWriteTracker([{
        "_id": "epl2026:matches_cache", "status": "fresh", "observed_at": now.isoformat(), "data": [],
    }])

    class NoPaidCalls:
        def get_competition_odds(self, *_args, **_kwargs):
            raise AssertionError("idle maintenance must not request odds")

    result = run_maintenance(cache, NoPaidCalls(), competition="epl2026", now=now)

    assert result["status"] == "idle"
    assert result["provider_calls"] == 0
    assert cache.source_write_fences == []


def test_provider_budget_error_return_still_fences_model_and_archive_mutations(monkeypatch):
    from src.quota_store import ProviderBudgetExceeded
    from src.routes import matches

    now = datetime(2026, 11, 1, 18, 50, tzinfo=timezone.utc)
    fixture = _fixture()
    fixture["commence_time"] = "2026-11-01T19:00:00+00:00"
    fixture["observed_at"] = "2026-11-01T18:40:00+00:00"
    cache = _SourceWriteTracker([{
        "_id": "epl2026:matches_cache", "status": "fresh", "observed_at": now.isoformat(), "data": [fixture],
    }])
    archive = _ArchiveWriteTracker(cache)

    class BudgetBlockedProvider:
        def get_competition_odds(self, *_args, **_kwargs):
            raise ProviderBudgetExceeded("blocked before provider request")

    def enrich(rows, *_args):
        rows[0]["model_tip"] = "2:0"
        rows[0]["top_tip"] = "2:0"

    monkeypatch.setattr(matches, "_enrich_edge", enrich)
    result = run_maintenance(
        cache, BudgetBlockedProvider(), archive_collections=archive, competition="epl2026", now=now,
        math_engine=object(), clubelo_ingestor=lambda *_args, **_kwargs: {"status": "fresh", "rows": []},
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "provider_budget_blocked"
    assert result["provider_calls"] == 0
    assert cache.source_write_fences == [(True, 1)]
    assert archive.source_write_fences
    assert all(active for active, _revision in archive.source_write_fences)
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == (
        2 * (1 + len(archive.source_write_fences))
    )


def test_archive_upsert_fences_club_view_inputs_when_cache_is_available():
    cache = _SourceWriteTracker()
    archive = _ArchiveWriteTracker(cache)

    upsert_archive_entry(
        archive, "done-1", {"prediction": {"top_tip": "2:0"}},
        cache_collection=cache, competition="epl2026",
    )

    assert archive.documents["done-1"]["prediction"]["top_tip"] == "2:0"
    assert archive.source_write_fences == [(True, 1)]
    assert cache.documents[overview_view_id("epl2026")]["input_revision"] == 2


def test_pool_context_archive_reset_invalidates_club_views_only():
    from src.routes.pool import init_router

    for competition in ("ucl2026", "wc2026"):
        cache = ViewCollection()
        archive = _ArchiveWriteTracker(cache, [{
            "_id": "game-1", "prediction": {"pool_tip": "2:1", "pool_status": "fresh"},
        }], competition=competition)
        router = init_router({competition: cache}, {competition: archive})
        endpoint = next(route.endpoint for route in router.routes if "PUT" in route.methods)
        endpoint("game-1", {"tip_counts": {"1:0": 1}}, competition)
        assert archive.documents["game-1"]["prediction"]["pool_tip"] is None
        assert archive.source_write_fences[0][0] is (competition != "wc2026")
        if competition == "wc2026":
            assert overview_view_id(competition) not in cache.documents
        else:
            head = cache.documents[overview_view_id(competition)]
            assert head["input_revision"] == 2
            assert head["active_writers"] == {}


def test_club_predictions_reuse_valid_archive_odds_when_display_has_none():
    from starlette.requests import Request
    from src.math_engine import MathEngine
    from src.routes.predict import init_router as prediction_router
    from src.services.prediction import CLUB_MARKET_ONLY_VERSION, select_match_odds_snapshot
    from test_task3_prediction import NoopLimiter

    fixture = _fixture()
    fixture.pop("odds", None)
    kickoff = datetime.fromisoformat(fixture["commence_time"])
    earlier = {"_id": "epl2026:odds_snapshot:game-1:t1h", "competition": "epl2026", "event_id": "game-1",
               "source": "odds_api", "status": "fresh", "observed_at": "2026-11-01T18:35:00Z",
               "odds": {"home": 1.6, "draw": 4.0, "away": 5.0}}
    malformed = {**earlier, "_id": "epl2026:odds_snapshot:game-1:bad", "observed_at": "2026-11-01T18:40:00Z",
                 "odds": {"home": 2.0, "away": 4.0}}
    late = {**earlier, "_id": "epl2026:odds_snapshot:game-1:late", "observed_at": "2026-11-01T18:50:00Z",
            "odds": {"home": 5.0, "draw": 4.0, "away": 1.6}}
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}, earlier, malformed, late])
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}
    engine.reload_elo_data = lambda: None

    assert select_match_odds_snapshot(cache, "game-1", "epl2026", kickoff) == earlier
    assert _persist_club_predictions(cache, "epl2026", engine, None) == 1
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert saved["model_version"] == CLUB_MARKET_ONLY_VERSION
    assert saved["source_inputs"]["odds"] == earlier["odds"]
    assert "odds" not in saved

    router = prediction_router(engine, object(), {"epl2026": cache}, NoopLimiter())
    predict = next(route.endpoint for route in router.routes if route.path == "/api/predict")
    result = predict(Request({"type": "http"}), {"match": saved["raw_match"]}, competition="epl2026")
    assert result["model_tip"] == saved["model_tip"]
    assert result["probabilities"] == saved["probabilities"]


def test_paid_discovery_quote_is_available_to_forecast_capture():
    from src.services.prediction import select_match_odds_snapshot

    fixture = _fixture()
    kickoff = datetime.fromisoformat(fixture["commence_time"])
    prices = {"home": 2.0, "draw": 3.5, "away": 4.0}
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])
    _store_fixture_odds(cache, "epl2026", "game-1", prices, {"id": "paid"}, kickoff - timedelta(minutes=30))

    snapshot = select_match_odds_snapshot(cache, "game-1", "epl2026", kickoff)
    assert snapshot["odds"] == prices
    assert snapshot["source"] == "odds_api"
    assert snapshot["provenance"]["provider_event_id"] == "paid"


def test_club_views_and_freeze_choose_the_newest_timely_quote():
    from starlette.requests import Request
    from src.math_engine import MathEngine
    from src.routes.predict import init_router as prediction_router
    from src.services.prediction import PredictionService, freeze_prediction, select_match_odds_snapshot
    from test_task3_prediction import NoopLimiter

    fixture = _fixture()
    kickoff = datetime.fromisoformat(fixture["commence_time"])
    earlier = {"home": 1.7, "draw": 3.8, "away": 5.0}
    newer = {"home": 5.0, "draw": 3.8, "away": 1.7}
    fixture.update(odds=earlier, odds_status="fresh", odds_provenance={"source": "odds_api"},
                   odds_observed_at=(kickoff - timedelta(minutes=45)).isoformat())
    snapshot = {"_id": "epl2026:odds_snapshot:game-1:later", "competition": "epl2026",
                "event_id": "game-1", "source": "odds_api", "status": "fresh", "odds": newer,
                "observed_at": (kickoff - timedelta(minutes=17)).isoformat()}
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}, snapshot])
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}
    engine.reload_elo_data = lambda: None
    assert select_match_odds_snapshot(cache, "game-1", "epl2026", kickoff) == snapshot
    _persist_club_predictions(cache, "epl2026", engine, None)
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert saved["odds"] == earlier
    assert saved["source_inputs"]["odds"] == newer
    home, away = map(int, saved["model_tip"].split(":"))
    assert home < away
    router = prediction_router(engine, object(), {"epl2026": cache}, NoopLimiter())
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/predict")
    result = endpoint(Request({"type": "http"}), {"match": fixture["raw_match"]}, competition="epl2026")
    assert result["model_tip"] == saved["model_tip"]
    assert result["source_inputs"]["odds"] == newer
    archive = ViewCollection([{"_id": "game-1", "metadata": saved["context"],
                               "prediction": {"model_tip": "0:0"}}])
    frozen = freeze_prediction(cache, archive, PredictionService.for_competition(engine, "epl2026"), "game-1",
                               competition="epl2026", now=kickoff - timedelta(minutes=14))["prediction"]
    assert frozen["model_tip"] == "0:0"
    assert frozen["evaluation_forecast"]["model_tip"] == saved["model_tip"]
    assert frozen["evaluation_forecast"]["source_inputs"]["odds"] == newer


def test_league_model_rejects_a_display_quote_first_seen_after_deadline():
    from src.services.prediction import application_odds_input

    fixture = _fixture()
    kickoff = datetime.fromisoformat(fixture["commence_time"])
    odds = {"odds": {"home": 1.7, "draw": 3.8, "away": 5.0}, "source": "odds_api",
            "observed_at": (kickoff - timedelta(minutes=12)).isoformat()}
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [fixture]}])
    assert application_odds_input(odds, fixture, cache, "epl2026") is None


def test_rescheduled_club_fixture_rejects_old_prices_and_reopens_quote_buckets():
    from src.services.prediction import application_odds_input, select_match_odds_snapshot
    from src.services.snapshots import append_odds_snapshot

    fixture = _fixture()
    kickoff = datetime.fromisoformat(fixture["commence_time"])
    observed = kickoff - timedelta(minutes=30)
    prices = {"home": 1.7, "draw": 3.8, "away": 4.9}
    cache = _SourceWriteTracker([
        {"_id": "epl2026:matches_cache", "data": [fixture]},
        {"_id": "epl2026:odds_bucket_state", "events": {"game-1": {"t15m": {"status": "fresh"}}}},
    ])
    _store_fixture_odds(cache, "epl2026", "game-1", prices, {"id": "paid"}, observed)
    append_odds_snapshot(cache, "epl2026", "game-1", "t15m", observed, prices)
    updated = kickoff + timedelta(days=1)
    checked = kickoff - timedelta(minutes=20)
    _refresh_fixtures(cache, "epl2026",
                      lambda **_: [{"id": "game-1", "commence_time": updated.isoformat()}], checked)
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert select_match_odds_snapshot(cache, "game-1", "epl2026", updated) is None
    assert application_odds_input({"odds": prices, "observed_at": observed.isoformat()},
                                  saved, cache, "epl2026") is None
    assert cache.documents["epl2026:odds_bucket_state"]["events"]["game-1"] == {}

    old_schedule = append_odds_snapshot(cache, "epl2026", "game-1", "manual", checked + timedelta(minutes=1),
                                        prices, kickoff_at=kickoff)
    fresh = append_odds_snapshot(cache, "epl2026", "game-1", "t15m", updated - timedelta(minutes=16),
                                 prices, kickoff_at=updated)
    assert old_schedule["kickoff_at"] == kickoff.isoformat()
    assert select_match_odds_snapshot(cache, "game-1", "epl2026", updated) == fresh


def test_scheduled_result_sync_uses_timely_espn_fallback_without_spending_credits():
    from src.math_engine import MathEngine
    from src.services.prediction import CLUB_MARKET_ONLY_VERSION

    kickoff = datetime(2026, 11, 1, 19, tzinfo=timezone.utc)
    current = kickoff - timedelta(minutes=10)
    accepted = kickoff - timedelta(minutes=17)
    espn = {"home": 1.7, "draw": 3.8, "away": 4.9}
    paid = {"home": 4.5, "draw": 3.9, "away": 1.8}
    match = _fixture()
    refresh = {**match, "espn_odds": espn, "espn_odds_observed_at": accepted.isoformat()}
    primary = {**match, "id": "primary", "odds": paid, "odds_status": "fresh",
               "odds_observed_at": accepted.isoformat(), "odds_provenance": {"source": "odds_api"}}
    late = {**refresh, "id": "late", "espn_odds_observed_at": current.isoformat()}
    rows = [refresh, {**refresh, "id": "primary"}, late]
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [match, primary]}])
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}

    class NoPaidCalls:
        def get_competition_odds(self, *_args, **_kwargs):
            raise AssertionError("scheduled result sync must not call the paid odds provider")

    result = run_maintenance(cache, NoPaidCalls(), competition="epl2026", now=current, results_only=True,
                             capture_espn_quotes=True, math_engine=engine, fixture_fetcher=lambda **kwargs: rows)
    found = {row["id"]: row for row in cache.documents["epl2026:matches_cache"]["data"]}
    assert result["provider_calls"] == 0
    assert result["predictions_updated"] == 1
    assert found["game-1"]["odds"] == espn
    assert found["game-1"]["model_version"] == CLUB_MARKET_ONLY_VERSION
    assert found["game-1"]["input_provenance"]["odds"]["observed_at"] == accepted.isoformat()
    assert found["primary"]["odds"] == paid
    assert "odds" not in found["late"]

    manual_cache = _SourceWriteTracker()
    run_maintenance(manual_cache, NoPaidCalls(), competition="epl2026", now=current, results_only=True,
                    math_engine=engine, fixture_fetcher=lambda **kwargs: [refresh])
    only, = manual_cache.documents["epl2026:matches_cache"]["data"]
    assert "odds" not in only


def test_scheduled_result_sync_refreshes_espn_once_in_close_quote_window():
    kickoff = datetime(2026, 11, 1, 19, tzinfo=timezone.utc)
    first_tick = kickoff - timedelta(minutes=18)
    fixture = _fixture()
    cache = _SourceWriteTracker([{
        "_id": "epl2026:matches_cache", "data": [fixture], "status": "fresh",
        "observed_at": (kickoff - timedelta(minutes=27)).isoformat(),
    }])
    odds = {"home": 1.8, "draw": 3.7, "away": 4.5}
    requests = []

    def fetch(**kwargs):
        assert kwargs["use_cache"] is False
        requests.append(kwargs["now"])
        return [{**fixture, "espn_odds": odds, "espn_odds_observed_at": first_tick.isoformat()}]

    before_window = kickoff - timedelta(minutes=21)
    for current in (before_window, first_tick, first_tick + timedelta(minutes=1), kickoff - timedelta(minutes=15)):
        status = run_maintenance(cache, None, competition="epl2026", now=current,
                                 results_only=True, capture_espn_quotes=True, fixture_fetcher=fetch)
        assert status["provider_calls"] == 0

    assert requests == [first_tick]
    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert saved["odds"] == odds
    assert saved["odds_observed_at"] == first_tick.isoformat()


@pytest.mark.parametrize("paid_first", [False, True])
def test_late_paid_quote_does_not_displace_timely_espn_for_prediction(paid_first):
    from src.math_engine import MathEngine
    from src.services.prediction import select_match_odds_snapshot

    kickoff = datetime(2026, 11, 1, 19, tzinfo=timezone.utc)
    on_time = kickoff - timedelta(minutes=17)
    late = kickoff - timedelta(minutes=12)
    espn = {"home": 1.7, "draw": 3.8, "away": 4.9}
    paid = {"home": 4.5, "draw": 3.9, "away": 1.8}
    fixture = {**_fixture(), "espn_odds": espn, "espn_odds_observed_at": on_time.isoformat()}
    cache = _SourceWriteTracker([{"_id": "epl2026:matches_cache", "data": [_fixture()]}])
    if paid_first:
        _store_fixture_odds(cache, "epl2026", fixture["id"], paid, {"id": "provider-id"}, late)
        _refresh_fixtures(cache, "epl2026", lambda **_: [fixture], late, store_espn_odds=True)
    else:
        _refresh_fixtures(cache, "epl2026", lambda **_: [fixture], on_time, store_espn_odds=True)
        _store_fixture_odds(cache, "epl2026", fixture["id"], paid, {"id": "provider-id"}, late)
    engine = MathEngine.__new__(MathEngine)
    engine.team_forms = {}
    _persist_club_predictions(cache, "epl2026", engine, None)

    saved, = cache.documents["epl2026:matches_cache"]["data"]
    assert saved["odds"] == paid
    assert saved["source_inputs"]["odds"] == espn
    assert saved["input_provenance"]["odds"]["observed_at"] == on_time.isoformat()
    assert saved["input_provenance"]["odds"]["source"] == "espn"
    assert select_match_odds_snapshot(cache, fixture["id"], "epl2026", kickoff)["odds"] == espn
    rescheduled = kickoff + timedelta(hours=3)
    fixture = {"id": fixture["id"], "commence_time": rescheduled.isoformat()}
    _refresh_fixtures(cache, "epl2026", lambda **_: [fixture], late, store_espn_odds=True)
    assert select_match_odds_snapshot(cache, fixture["id"], "epl2026", rescheduled) is None
