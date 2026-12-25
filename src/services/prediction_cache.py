"""Bounded process-local reuse of pure club predictions, keyed by every input."""
from collections import OrderedDict
from copy import deepcopy
import json
from threading import RLock
import time

_cache = OrderedDict()
_lock = RLock()
_MAX_ENTRIES = 2048
_TTL_SECONDS = 24 * 60 * 60


def clear_prediction_cache():
    with _lock:
        _cache.clear()


def cached_prediction(service, competition, **inputs):
    from src.competitions import get_competition
    comp = get_competition(competition)
    if not comp.is_club_competition:
        return service.predict(competition=comp, **inputs)
    from src.services.source_freshness import source_status
    inputs = deepcopy(inputs)
    for name in ("odds", "elo"):
        source = inputs.get(name)
        if isinstance(source, dict):
            observed = source.get("observed_at") or (source.get("provenance") or {}).get("observed_at")
            source["status"] = source_status(source.get("status", "fresh"), observed)
    version = service.model_version_for(comp) if hasattr(service, "model_version_for") else service.model_version
    candidate = getattr(service, "club_candidate", None)
    fingerprint = candidate.fingerprint if candidate is not None else None
    goals = getattr(service, "club_goals_candidate", None)
    elo_calibration = getattr(service, "calibrate_ucl_elo", False)
    needs_decision_clock = elo_calibration or (goals is not None and inputs.get("candidate_teams"))
    if needs_decision_clock and not inputs.get("observed_at"):
        from src.services.prediction import _safe_odds
        # Eligibility changes at T-15 even if these values stay the same.
        if _safe_odds(inputs.get("odds")) is None:
            return service.predict(competition=comp, **inputs)
    goals_fingerprint = goals.fingerprint if goals is not None else None
    fallback = getattr(service, "club_goals_fallback", None)
    key = (id(service.math_engine), comp.id, version, fingerprint, goals_fingerprint,
           fallback.fingerprint if fallback is not None else None,
           getattr(service, "club_goals_only", False),
           getattr(service, "club_market_version", None), elo_calibration,
           getattr(service, "club_power_margin", False),
           getattr(service, "club_rho", None),
           json.dumps(inputs, sort_keys=True, default=str, separators=(",", ":")))
    # ponytail: serialize a cold calculation to avoid duplicate CPU work; shard only if measured contention warrants it.
    with _lock:
        previous = _cache.get(key)
        if previous and time.monotonic() - previous[0] < _TTL_SECONDS:
            _cache.move_to_end(key)
            return deepcopy(previous[1])
        result = service.predict(competition=comp, **inputs)
        _cache[key] = (time.monotonic(), deepcopy(result))
        _cache.move_to_end(key)
        while len(_cache) > _MAX_ENTRIES:
            _cache.popitem(last=False)
        return result
