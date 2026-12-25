"""Pure scoring plus immutable storage helpers for archived forecasts."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import math
from numbers import Real
import re
from typing import Any, Mapping

from src.competitions import get_competition
from src.services.club_views import club_view_input_write
from src.services.source_freshness import source_status


METHODS = ("model", "market", "elo")
OUTCOMES = ("home", "draw", "away")
PROBABILITY_FLOOR = 1e-15
SCORE_RE = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*$")
KO_STAGES = {"playoff", "round_of_16", "quarterfinal", "semifinal", "final"}
ENGINE_PAIR = ("market_only", "previous")


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _valid_vector(value: Any) -> dict[str, float] | None:
    if not isinstance(value, Mapping) or set(value) != set(OUTCOMES):
        return None
    result = {}
    for key in OUTCOMES:
        item = value[key]
        if isinstance(item, bool) or not isinstance(item, Real):
            return None
        probability = float(item)
        if not math.isfinite(probability) or not 0 <= probability <= 1:
            return None
        result[key] = probability
    if not math.isclose(sum(result.values()), 1.0, rel_tol=1e-9, abs_tol=1e-6):
        return None
    return result


def capture_engine_pair(service, forecast, odds, elo, kickoff, competition):
    """Record current and previous club engines on the same verified inputs."""
    from src.services.prediction import CLUB_MARKET_MODEL_VERSIONS, PredictionService, _safe_elo

    if not get_competition(competition).is_club_competition or forecast.get("model_version") not in CLUB_MARKET_MODEL_VERSIONS:
        return None
    if _safe_elo(elo) is None or elo.get("source") != "clubelo":
        return None
    market_time, elo_time = _timestamp(odds.get("observed_at")), _timestamp(elo.get("observed_at"))
    deadline = kickoff - timedelta(minutes=15)
    if not market_time or not elo_time or max(market_time, elo_time) > deadline:
        return None
    previous = PredictionService(service.math_engine).predict(
        odds=odds, elo=elo, competition=competition, context=forecast.get("context"),
        observed_at=market_time.isoformat(),
    )
    if not all(_valid_vector(model.get("probabilities")) is not None and _score(model.get("model_tip"))
               for model in (forecast, previous)):
        return None
    return {
        "quote_observed_at": market_time.isoformat(),
        "elo_observed_at": elo_time.isoformat(),
        **{name: {"model_version": result["model_version"], "probabilities": result["probabilities"],
                  "tip": result["model_tip"]}
           for name, result in zip(ENGINE_PAIR, (forecast, previous), strict=True)},
    }


def build_evaluation_forecast(
    service,
    odds_snapshot: Mapping[str, Any],
    elo_state: Mapping[str, Any],
    *,
    kickoff_at: Any,
    captured_at: Any,
    capture_source: str,
    elo_observed_at: Any = None,
    competition=None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build a complete, timestamp-verified forecast record without writing it."""
    kickoff = _timestamp(kickoff_at)
    captured = _timestamp(captured_at)
    market_time = _timestamp(odds_snapshot.get("observed_at"))
    elo_time = _timestamp(elo_state.get("observed_at") or elo_observed_at)
    if not kickoff or not captured or not market_time or not elo_time:
        return None
    if capture_source not in {"freeze", "maintenance"}:
        return None
    if not kickoff - timedelta(minutes=15) <= captured < kickoff - timedelta(minutes=5):
        return None
    if market_time > captured or elo_time > captured or market_time >= kickoff or elo_time >= kickoff:
        return None
    comp = get_competition(competition or odds_snapshot.get("competition"))
    market_status = odds_snapshot.get("status", "fresh")
    elo_status = elo_state.get("status", "fresh")
    if comp.is_club_competition:
        market_status = source_status(market_status, market_time, now=captured)
        elo_status = source_status(elo_status, elo_time, now=captured)
    if market_status not in {"fresh", "stale"} or elo_status not in {"fresh", "stale"}:
        return None

    try:
        vectors = service.evaluation_probabilities(odds_snapshot, elo_state, competition=comp)
    except TypeError as exc:
        if "competition" not in str(exc):
            raise
        vectors = service.evaluation_probabilities(odds_snapshot, elo_state)
    if not isinstance(vectors, Mapping):
        return None
    normalized = {method: _valid_vector(vectors.get(method)) for method in METHODS}
    if any(value is None for value in normalized.values()):
        return None

    from src.services.prediction import CLUB_MARKET_ONLY_VERSION, _safe_odds, _safe_elo
    clean_odds, clean_elo = _safe_odds(odds_snapshot), _safe_elo(elo_state)
    if clean_odds is None or clean_elo is None:
        return None
    model_version = (service.model_version_for(comp) if callable(getattr(service, "model_version_for", None))
                     else service.model_version)
    engine_pair = None
    if comp.is_club_competition and getattr(service, "club_market_version", None) == CLUB_MARKET_ONLY_VERSION:
        forecast = service.predict(odds=odds_snapshot, elo=elo_state, competition=comp,
                                   context={**(context or {}), "commence_time": kickoff.isoformat()},
                                   observed_at=market_time.isoformat())
        normalized["model"] = _valid_vector(forecast["probabilities"])
        if normalized["model"] is None:
            return None
        model_version = forecast["model_version"]
        engine_pair = capture_engine_pair(service, forecast, odds_snapshot, elo_state, kickoff, comp)
    market_provenance = {
        "observed_at": market_time.isoformat(),
        "status": market_status,
        **({"source": str(odds_snapshot["source"])} if odds_snapshot.get("source") else {}),
        **({"snapshot_id": str(odds_snapshot["_id"])} if odds_snapshot.get("_id") is not None else {}),
        **({"bucket": str(odds_snapshot["bucket"])} if odds_snapshot.get("bucket") else {}),
    }
    elo_provenance = {
        "observed_at": elo_time.isoformat(),
        "status": elo_status,
        **({"source": str(elo_state["source"])} if elo_state.get("source") else {}),
    }
    if isinstance(elo_state.get("provenance"), Mapping):
        for key in ("source", "snapshot_id", "observed_at"):
            if key in elo_state["provenance"] and key not in elo_provenance:
                elo_provenance[key] = elo_state["provenance"][key]

    return {
        "schema_version": 1,
        "capture_source": capture_source,
        "captured_at": captured.isoformat(),
        "kickoff_at": kickoff.isoformat(),
        "model_version": str(model_version),
        "probabilities": normalized,
        "inputs": {"odds": clean_odds, "elo": clean_elo},
        "provenance": {"market": market_provenance, "elo": elo_provenance},
        **({"engine_pair": engine_pair} if engine_pair else {}),
    }


def persist_evaluation_forecast(archive_collection, match_id: str, record: Mapping[str, Any],
                               *, cache_collection=None, competition=None) -> bool:
    """Write only once, and only while no legacy freeze has won the race."""
    comp = get_competition(competition)
    write_context = (club_view_input_write(cache_collection, comp)
                     if cache_collection is not None and comp.is_club_competition else nullcontext())
    with write_context:
        result = archive_collection.update_one(
            {
                "_id": match_id,
                "prediction.evaluation_forecast": {"$exists": False},
                "prediction.frozen_at": {"$exists": False},
            },
            {"$set": {"prediction.evaluation_forecast": dict(record)}},
            upsert=False,
        )
    return getattr(result, "matched_count", 0) == 1


def capture_archive_forecasts(cache_collection, archive_collection, service, *, competition, now) -> int:
    """Capture eligible existing entries from stored inputs; no provider calls."""
    current = _timestamp(now)
    if current is None or archive_collection is None or service is None:
        return 0
    candidates = []
    for entry in archive_collection.find({}):
        if not isinstance(entry, Mapping):
            continue
        prediction = entry.get("prediction") or {}
        post = entry.get("post_match_result") if isinstance(entry.get("post_match_result"), Mapping) else {}
        kickoff = _timestamp((entry.get("metadata") or {}).get("commence_time"))
        if ("evaluation_forecast" in prediction or "frozen_at" in prediction
                or prediction.get("algo_reconstructed") is True
                or post.get("status") == "completed"
                or kickoff is None
                or not kickoff - timedelta(minutes=15) <= current < kickoff - timedelta(minutes=5)):
            continue
        candidates.append(entry)
    if not candidates:
        return 0
    comp = get_competition(competition)
    ids = [str(entry["_id"]) for entry in candidates]
    snapshots = list(cache_collection.find({"competition": comp.id, "event_id": {"$in": ids}}))
    captured = 0
    for entry in candidates:
        kickoff = _timestamp(entry["metadata"]["commence_time"])
        eligible = [snapshot for snapshot in snapshots
                    if str(snapshot.get("event_id")) == str(entry["_id"])
                    and snapshot.get("competition", comp.id) == comp.id
                    and snapshot.get("status", "fresh") in {"fresh", "stale"}
                    and (observed := _timestamp(snapshot.get("observed_at"))) is not None
                    and observed <= current
                    and (not comp.is_club_competition or observed <= kickoff - timedelta(minutes=15))]
        if comp.is_club_competition:
            from src.services.prediction import select_match_odds_snapshot
            preferred = select_match_odds_snapshot(cache_collection, entry["_id"], comp, kickoff)
            if preferred and preferred not in eligible and _timestamp(preferred.get("observed_at")) is not None:
                eligible.append(preferred)
        eligible.sort(key=lambda snapshot: _timestamp(snapshot["observed_at"]), reverse=True)
        pre_match = entry.get("pre_match_snapshot") or {}
        elo = pre_match.get("elo_state") or {}
        for snapshot in eligible:
            record = build_evaluation_forecast(
                service, snapshot, elo,
                kickoff_at=entry["metadata"]["commence_time"], captured_at=current,
                capture_source="maintenance", elo_observed_at=pre_match.get("timestamp_recorded"),
                competition=competition, context=entry["metadata"],
            )
            if record is not None:
                captured += int(persist_evaluation_forecast(
                    archive_collection, entry["_id"], record,
                    cache_collection=cache_collection, competition=comp,
                ))
                break
    if captured:
        from src.services.archive import invalidate_archive_mem_cache
        invalidate_archive_mem_cache(archive_collection)
    return captured


def _score(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    match = SCORE_RE.fullmatch(value)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _is_knockout(metadata: Mapping[str, Any]) -> bool:
    if metadata.get("is_ko_phase") is True or metadata.get("extra_time_eligible") is True:
        return True
    stage = str(metadata.get("stage") or "").casefold()
    if stage in KO_STAGES:
        return True
    try:
        from src.constants import _is_ko_round
        return bool(_is_ko_round(metadata.get("round", "")))
    except Exception:
        return False


def _result_score(document: Mapping[str, Any]) -> tuple[str | None, str | None]:
    metadata = document.get("metadata") if isinstance(document.get("metadata"), Mapping) else {}
    post = document.get("post_match_result") if isinstance(document.get("post_match_result"), Mapping) else {}
    prediction = document.get("prediction") if isinstance(document.get("prediction"), Mapping) else {}
    context = prediction.get("context") if isinstance(prediction.get("context"), Mapping) else {}
    explicit_90 = post.get("score_90") or metadata.get("score_90") or context.get("score_90")
    if explicit_90 is not None:
        return ("invalid_90_minute_score", None) if _score(explicit_90) is None else (None, str(explicit_90))
    if any(_is_knockout(info) or any(info.get(key) is not None for key in ("score_aet", "shootout_winner"))
           for info in (metadata, context, post)):
        return "ambiguous_ko_result", None
    actual = post.get("actual_score")
    return ("invalid_result", None) if _score(actual) is None else (None, str(actual))


def _exclusion(document: Mapping[str, Any], forecast: Mapping[str, Any] | None) -> str | None:
    prediction = document.get("prediction") if isinstance(document.get("prediction"), Mapping) else {}
    metadata = document.get("metadata") if isinstance(document.get("metadata"), Mapping) else {}
    if not isinstance(forecast, Mapping):
        return "missing_capture"
    if prediction.get("algo_reconstructed") is True or forecast.get("capture_source") not in {"freeze", "maintenance"}:
        return "reconstructed_capture"
    captured = _timestamp(forecast.get("captured_at"))
    kickoff = _timestamp(forecast.get("kickoff_at"))
    metadata_kickoff = _timestamp(metadata.get("commence_time"))
    if not forecast.get("captured_at") or not forecast.get("kickoff_at") or not metadata.get("commence_time"):
        return "missing_capture_timestamp"
    if not captured or not kickoff or not metadata_kickoff:
        return "invalid_capture_timestamp"
    if kickoff != metadata_kickoff:
        return "kickoff_mismatch"
    if captured >= kickoff:
        return "after_kickoff_capture"
    if not kickoff - timedelta(minutes=15) <= captured < kickoff - timedelta(minutes=5):
        return "outside_capture_window"
    provenance = forecast.get("provenance") if isinstance(forecast.get("provenance"), Mapping) else {}
    for source in ("market", "elo"):
        info = provenance.get(source) if isinstance(provenance.get(source), Mapping) else {}
        value = info.get("observed_at")
        if not value:
            return "missing_source_timestamp"
        observed = _timestamp(value)
        if not observed or observed > captured or observed >= kickoff:
            return "invalid_source_timestamp"
    if not isinstance(forecast.get("model_version"), str) or not forecast["model_version"].strip():
        return "missing_model_version"
    probabilities = forecast.get("probabilities") if isinstance(forecast.get("probabilities"), Mapping) else {}
    if any(_valid_vector(probabilities.get(method)) is None for method in METHODS):
        return "invalid_probability_vector"
    result_reason, score = _result_score(document)
    if result_reason:
        return result_reason
    return None


def evaluation_record(document):
    """Read both immutable forecast formats without rewriting stored records."""
    prediction = document.get("prediction") if isinstance(document.get("prediction"), Mapping) else {}
    record = prediction.get("evaluation_forecast")
    if not isinstance(record, Mapping) or "capture_source" in record:
        return record
    baselines = record.get("evaluation_baselines") if isinstance(record.get("evaluation_baselines"), Mapping) else {}
    market = baselines.get("bookmaker") if isinstance(baselines.get("bookmaker"), Mapping) else {}
    elo = baselines.get("elo") if isinstance(baselines.get("elo"), Mapping) else {}
    context = record.get("context") if isinstance(record.get("context"), Mapping) else {}
    metadata = document.get("metadata") if isinstance(document.get("metadata"), Mapping) else {}
    return {
        "capture_source": "freeze", "captured_at": record.get("frozen_at"),
        "kickoff_at": context.get("commence_time") or metadata.get("commence_time"),
        "model_version": record.get("model_version"),
        "probabilities": {"model": record.get("probabilities"), "market": market.get("probabilities"), "elo": elo.get("probabilities")},
        "provenance": {"market": market, "elo": elo},
        "engine_pair": record.get("engine_pair"),
    }


def _valid_engine_pair(forecast):
    from src.services.prediction import CLUB_MARKET_MODEL_VERSIONS, CLUB_MODEL_VERSION

    pair = forecast.get("engine_pair")
    version = forecast.get("model_version")
    if not isinstance(pair, Mapping) or version not in CLUB_MARKET_MODEL_VERSIONS:
        return None
    cutoff = _timestamp(forecast["kickoff_at"]) - timedelta(minutes=15)
    for name, field in (("market", "quote_observed_at"), ("elo", "elo_observed_at")):
        observed = _timestamp(pair.get(field))
        if (observed is None or observed > cutoff
            or observed != _timestamp(forecast["provenance"][name]["observed_at"])):
            return None
    for name, expected_version in zip(ENGINE_PAIR, (version, CLUB_MODEL_VERSION), strict=True):
        model = pair.get(name)
        if (not isinstance(model, Mapping) or model.get("model_version") != expected_version
            or not _score(model.get("tip")) or _valid_vector(model.get("probabilities")) is None):
            return None
    if pair["market_only"]["probabilities"] != forecast["probabilities"]["model"]:
        return None
    return pair


def _ucl_elo_calibration_metrics(documents):
    from src.services.club_elo_calibration import UCL_ELO_REFIT_VERSION, UCL_ELO_VERSIONS

    methods = ("baseline", "calibrated")
    by_version = {version: [] for version in UCL_ELO_VERSIONS}
    refit_pairs = []
    for document in documents:
        prediction = document.get("prediction")
        if not isinstance(prediction, Mapping) or prediction.get("algo_reconstructed") is True:
            continue
        record = prediction.get("elo_evaluation_forecast")
        if not isinstance(record, Mapping) or record.get("model_version") not in by_version:
            continue
        metadata = document.get("metadata")
        if not isinstance(metadata, Mapping) or _is_knockout(metadata):
            continue
        kickoff = _timestamp(metadata.get("commence_time"))
        captured = _timestamp(record.get("captured_at"))
        observed = _timestamp(record.get("elo_observed_at"))
        if (kickoff is None or captured is None or observed is None or kickoff != _timestamp(record.get("kickoff_at"))
                or not observed <= kickoff - timedelta(minutes=15) <= captured < kickoff - timedelta(minutes=5)):
            continue
        vectors = {name: _valid_vector(record.get(name)) for name in methods}
        reason, actual = _result_score(document)
        if reason or any(value is None for value in vectors.values()):
            continue
        home, away = _score(actual)
        outcome = "home" if home > away else "away" if away > home else "draw"
        version = record["model_version"]
        by_version[version].append((outcome, vectors))
        if version == UCL_ELO_REFIT_VERSION and (previous := _valid_vector(record.get("previous_calibration"))):
            refit_pairs.append((outcome, {"previous": previous, "refreshed": vectors["calibrated"]}))

    def summarize(rows, names):
        summary = {"matches": len(rows)}
        for name in names:
            brier = sum(sum((vector[name][key] - (key == outcome))**2 for key in OUTCOMES) for outcome, vector in rows)
            loss = -sum(math.log(max(vector[name][outcome], PROBABILITY_FLOOR)) for outcome, vector in rows)
            summary[name] = {"brier_score": brier / len(rows) if rows else None,
                             "log_loss": loss / len(rows) if rows else None}
        return summary

    return {
        **summarize([row for rows in by_version.values() for row in rows], methods),
        "by_model_version": {version: summarize(rows, methods) for version, rows in by_version.items()},
        "refit_comparison": summarize(refit_pairs, ("previous", "refreshed")),
    }


def _add_engine_pair_metrics(comparison, pair, actual):
    from src.math_engine import MathEngine

    home, away = _score(actual)
    outcome = "home" if home > away else "away" if home < away else "draw"
    for name, values in comparison.items():
        model = pair[name]
        predicted_home, predicted_away = _score(model["tip"])
        tendency = "home" if predicted_home > predicted_away else "away" if predicted_home < predicted_away else "draw"
        values["correct_tendencies"] += int(tendency == outcome)
        values["exact_scores"] += int((predicted_home, predicted_away) == (home, away))
        values["srf_points"] += MathEngine.calculate_actual_points(model["tip"], actual)
        values["log_loss"] -= math.log(max(model["probabilities"][outcome], PROBABILITY_FLOOR))


def _comparison_metrics(models):
    return {name: dict(correct_tendencies=0, exact_scores=0, srf_points=0, log_loss=0.) for name in models}


def _finalize_comparison(matches, comparison):
    for values in comparison.values():
        values["log_loss"] = values["log_loss"] / matches if matches else None
    return {"matches": matches, **comparison}


def _epl_goals_fallback_metrics(documents):
    from src.services.prediction import CLUB_GOALS_ONLY_VERSION, CLUB_MODEL_VERSION, _safe_elo

    versions = {"goals_and_xg": CLUB_GOALS_ONLY_VERSION, "previous_elo": CLUB_MODEL_VERSION}
    scores = _comparison_metrics(versions)
    matches = 0
    for document in documents:
        prediction = document.get("prediction")
        if not isinstance(prediction, Mapping) or prediction.get("algo_reconstructed") is True:
            continue
        record = prediction.get("goals_fallback_forecast")
        metadata = document.get("metadata")
        if (not isinstance(record, Mapping) or not isinstance(metadata, Mapping) or _is_knockout(metadata)
                or record.get("elo_source") != "clubelo" or _safe_elo(record.get("elo_ratings")) is None):
            continue
        kickoff = _timestamp(metadata.get("commence_time"))
        captured = _timestamp(record.get("captured_at"))
        observed = _timestamp(record.get("elo_observed_at"))
        model_at = _timestamp(record.get("goal_model_at"))
        checksum = record.get("goal_model_sha256")
        if (not isinstance(checksum, str) or len(checksum) != 64 or any(c not in "0123456789abcdef" for c in checksum)
                or not all((kickoff, captured, observed, model_at)) or kickoff != _timestamp(record.get("kickoff_at"))):
            continue
        if not max(observed, model_at) <= kickoff - timedelta(minutes=15) <= captured < kickoff - timedelta(minutes=5):
            continue
        pair = {name: record.get(name) for name in versions}
        if any(not isinstance(model, Mapping) or model.get("model_version") != versions[name]
               or not _score(model.get("tip")) or _valid_vector(model.get("probabilities")) is None
               for name, model in pair.items()):
            continue
        reason, actual = _result_score(document)
        if reason or not actual:
            continue
        _add_engine_pair_metrics(scores, pair, actual)
        matches += 1
    return _finalize_comparison(matches, scores)


def evaluate_archive(documents, *, competition=None) -> dict[str, Any]:
    """Score valid completed captures on one common sample; never fetch or write."""
    comp = get_competition(competition)
    completed = [
        document for document in documents
        if isinstance(document, Mapping)
        and isinstance(document.get("post_match_result"), Mapping)
        and document["post_match_result"].get("status") == "completed"
    ]
    scores = {method: {"brier": [], "log_loss": []} for method in METHODS}
    exclusions: dict[str, int] = {}
    captured_count = 0
    sample_count = 0
    comparison_count = 0
    comparison = _comparison_metrics(ENGINE_PAIR)
    for document in completed:
        prediction = document.get("prediction") if isinstance(document.get("prediction"), Mapping) else {}
        forecast = evaluation_record(document)
        if isinstance(forecast, Mapping):
            captured_count += 1
        reason = _exclusion(document, forecast if isinstance(forecast, Mapping) else None)
        if reason:
            exclusions[reason] = exclusions.get(reason, 0) + 1
            continue
        reason, actual = _result_score(document)
        if reason or actual is None:
            exclusions[reason or "invalid_result"] = exclusions.get(reason or "invalid_result", 0) + 1
            continue
        home, away = _score(actual)
        outcome = "home" if home > away else "away" if home < away else "draw"
        probabilities = forecast["probabilities"]
        sample_count += 1
        for method in METHODS:
            vector = _valid_vector(probabilities[method])
            p = vector[outcome]
            scores[method]["brier"].append(sum((vector[key] - (1.0 if key == outcome else 0.0)) ** 2 for key in OUTCOMES))
            scores[method]["log_loss"].append(-math.log(max(p, PROBABILITY_FLOOR)))
        pair = _valid_engine_pair(forecast) if comp.is_club_competition else None
        if pair:
            comparison_count += 1
            _add_engine_pair_metrics(comparison, pair, actual)

    metrics = {
        method: {
            "brier_score": sum(values["brier"]) / sample_count if sample_count else None,
            "log_loss": sum(values["log_loss"]) / sample_count if sample_count else None,
        }
        for method, values in scores.items()
    }
    return {
        "competition": comp.id,
        "completed_count": len(completed),
        "captured_count": captured_count,
        "common_sample_count": sample_count,
        "coverage_rate": sample_count / len(completed) if completed else None,
        "exclusions": exclusions,
        "metrics": metrics,
        **({"engine_comparison": _finalize_comparison(comparison_count, comparison)} if comp.is_club_competition else {}),
        **({"goals_fallback_comparison": _epl_goals_fallback_metrics(completed)} if comp.id == "epl2026" else {}),
        **({"elo_calibration": _ucl_elo_calibration_metrics(completed)} if comp.id == "ucl2026" else {}),
        "metric_definitions": {
            "brier_range": [0, 2],
            "brier_score": "Mean per-game sum of the three squared class errors; range 0-2.",
            "log_loss": "Mean negative natural logarithm of the probability assigned to the observed 90-minute class.",
            "probability_floor": PROBABILITY_FLOOR,
        },
    }
