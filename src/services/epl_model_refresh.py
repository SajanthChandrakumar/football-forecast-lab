"""Versioned EPL refits during maintenance; inference reads are side-effect free."""
from dataclasses import asdict
from datetime import datetime,timezone
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path

from src.competitions import competition_document_id,find_competition_document
from src.constants import TEAM_MAPPING
from src.services.club_forecast_candidate import ClubGoalsCandidate,GoalRates
from src.services.club_views import club_view_input_write
from src.services.epl_goal_training import fit_goal_rates
from src.services.input_validation import bounded_score
from src.services.snapshots import parse_time

SEED_PATH=Path(__file__).resolve().parents[1]/'models/epl_training_dec06.json'
MODEL_KEY='native_goal_model'
MODEL_VERSION='prediction-epl-elo-xg-v2'


def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _input_digest(seed_hash,day,observations):
    return _digest(dict(version=MODEL_VERSION,seed=seed_hash,date=day,observations=sorted(observations,key=lambda r:str(r['id']))))


@lru_cache(maxsize=1)
def _seed():
    content=SEED_PATH.read_bytes()
    return json.loads(content),hashlib.sha256(content).hexdigest()


def cached_epl_candidate(cache,*,now=None):
    if cache is None:return None
    try:
        document=find_competition_document(cache,'epl2026',MODEL_KEY) or {}
        model=document['payload'];fingerprint=document['fingerprint']
        current=parse_time(now or datetime.now(timezone.utc));available=parse_time(model['available_at'])
        if (model['version']!=MODEL_VERSION or model['competition']!='epl2026'
            or _digest(model)!=fingerprint or available>current
            or document['seed_sha256']!=model['seed_sha256']
            or document['input_sha256']!=model['input_sha256']
            or _input_digest(document['seed_sha256'],model['refit_date'],document['observations'])!=model['input_sha256']
            or not model['last_training_date']<model['refit_date']<=available.date().isoformat()):return None
        rates=GoalRates(**model['rates'])
        if (not rates.attack or rates.attack.keys()!=rates.weakness.keys() or rates.hosting
            or not all(math.isfinite(v) for v in (rates.base_home,rates.base_away,*rates.attack.values(),*rates.weakness.values()))):return None
        return ClubGoalsCandidate(rates,available,fingerprint)
    except (KeyError,TypeError,ValueError,OverflowError):return None


def refresh_epl_goal_model(cache,*,now=None,seed=None,observed_at_fn=None):
    """Use only previous-day confirmed ESPN finals; retain last good snapshot on failure."""
    try:
        current=parse_time(now or datetime.now(timezone.utc));day=current.date().isoformat()
        data,seed_hash=_seed() if seed is None else (seed,_digest(seed))
        if data['version']!='epl-training-v1' or data['competition']!='epl2026':raise ValueError('Invalid bootstrap')
        if parse_time(data['available_at'])>current:return {'status':'unavailable','reason':'bootstrap_not_yet_available'}
        source=find_competition_document(cache,'epl2026','matches_cache') or {}
        if source.get('source')!='espn':return {'status':'unavailable','reason':'unverified_fixture_source'}
        source_time=parse_time(source['observed_at'])
        if source_time>current:raise ValueError('Future fixture observation')
        # A failed read must never look like an empty state and erase learned results.
        previous=cache.find_one({'_id':competition_document_id('epl2026',MODEL_KEY)}) or {}
        if previous and (previous.get('seed_sha256')!=seed_hash or cached_epl_candidate(cache,now=current) is None):
            raise ValueError('Invalid previous model state')
        rows=[dict(r) for r in data['rows']]
        ids={str(r['id']):i for i,r in enumerate(rows) if r.get('id') is not None}
        if len(ids)!=sum(r.get('id') is not None for r in rows):raise ValueError('Duplicate bootstrap ID')
        names={''.join(c for c in TEAM_MAPPING.get(r[s],r[s]).casefold() if c.isalnum()):r[s] for r in rows for s in ('home','away')}
        def name(value):
            mapped=TEAM_MAPPING.get(value,value)
            key=''.join(c for c in mapped.casefold() if c.isalnum())
            if key not in names:raise ValueError('Unknown fixture team')
            return names[key]
        observations={str(r['id']):dict(r) for r in previous.get('observations',[])}
        measured_source=cache.find_one({'_id':competition_document_id('epl2026','measured_xg')}) or {}
        measured_rows=measured_source.get('data') or []
        measured={}
        if (measured_source.get('source')=='fpl' and _digest(measured_rows)==measured_source.get('sha256')
            and parse_time(measured_source['observed_at'])<=current):
            for row in measured_rows:
                key=str(row['id'])
                if key in measured:raise ValueError('Duplicate measured event')
                if row.get('source')=='fpl' and parse_time(row['observed_at'])<=current:
                    measured[key]=row
        admitted=set()
        for fixture in source.get('data') or []:
            if (fixture.get('completed') is not True or fixture.get('result_status')!='FT'
                or fixture.get('is_ko_phase') or fixture.get('stage') not in (None,'league')):continue
            kickoff=parse_time(fixture['commence_time'])
            if kickoff.date().isoformat()>=day:continue
            if source_time<kickoff:raise ValueError('Final observed before kickoff')
            key=str(fixture.get('id') or fixture.get('event_id') or '')
            if not key or key in admitted:raise ValueError('Missing or duplicate fixture ID')
            admitted.add(key)
            goals=list(map(int,bounded_score(fixture['actual_score']).split(':')))
            observed=dict(id=key,date=kickoff.date().isoformat(),kickoff=kickoff.isoformat(),
                          home=name(fixture['home_team']),away=name(fixture['away_team']),goals=goals,xg=goals)
            pair=measured.get(key)
            if pair is not None:
                if (pair['goals']!=goals or parse_time(pair['kickoff'])!=kickoff
                    or pair['date']!=observed['date'] or name(pair['home'])!=observed['home']
                    or name(pair['away'])!=observed['away'] or parse_time(pair['observed_at'])<kickoff):
                    pair=None
                else:
                    observed.update(xg=pair['xg'],xg_source='fpl',xg_observed_at=pair['observed_at'],
                                    xg_fpl_id=pair['fpl_id'],xg_source_sha256=pair['source_sha256'])
            known=observations.get(key) or (rows[ids[key]] if key in ids else None)
            if known:
                if any(known[k]!=observed[k] for k in ('date','home','away')):raise ValueError('Fixture identity changed')
                if known.get('kickoff') and parse_time(known['kickoff'])!=kickoff:raise ValueError('Fixture kickoff changed')
                # A known measured pair is retained when its independently checked result is unchanged.
                if known['goals']==goals:
                    if pair is None:continue
                    if known.get('xg_source')!='fpl' and known['xg']!=known['goals']:continue
                    if (known.get('xg_source')=='fpl'
                        and parse_time(pair['observed_at'])<parse_time(known['xg_observed_at'])):continue
                    if known.get('xg_source')=='fpl' and known['xg']==observed['xg']:continue
            observations[key]=observed
        identities={(r['date'],r['home'],r['away']):str(r.get('id') or '') for r in rows}
        for key,row in sorted(observations.items()):
            identity=row['date'],row['home'],row['away']
            if identity in identities and identities[identity]!=key:raise ValueError('Conflicting fixture identity')
            if key in ids:rows[ids[key]]=row
            else:ids[key]=len(rows);rows.append(row)
            identities[identity]=key
        eligible=[r for r in rows if r['date']<day]
        input_hash=_input_digest(seed_hash,day,list(observations.values()))
        if previous.get('input_sha256')==input_hash:return {'status':'idle','fingerprint':previous['fingerprint']}
        rates=fit_goal_rates(eligible,day)
        completed=parse_time(observed_at_fn() if observed_at_fn else (current if now is not None else datetime.now(timezone.utc)))
        if completed<current:raise ValueError('Model completion predates start')
        model=dict(version=MODEL_VERSION,competition='epl2026',available_at=completed.isoformat(),
                   refit_date=day,last_training_date=max(r['date'] for r in eligible),training_games=len(eligible),rates=asdict(rates),
                   input_sha256=input_hash,seed_sha256=seed_hash)
        fingerprint=_digest(model)
        document=dict(payload=model,fingerprint=fingerprint,input_sha256=input_hash,seed_sha256=seed_hash,
                      observations=sorted(observations.values(),key=lambda r:str(r['id'])))
        query={'_id':competition_document_id('epl2026',MODEL_KEY)}
        if previous:query['fingerprint']=previous['fingerprint']
        with club_view_input_write(cache,'epl2026'):
            cache.update_one({'_id':competition_document_id('epl2026',MODEL_KEY+':'+fingerprint)},
                             {'$setOnInsert':document},upsert=True)
            result=cache.update_one(query,{'$set' if previous else '$setOnInsert':document},upsert=not bool(previous))
        if previous and not getattr(result,'matched_count',0):return {'status':'skipped','reason':'model_changed_during_fit'}
        if not previous and getattr(result,'upserted_id',None) is None:return {'status':'skipped','reason':'model_created_during_fit'}
        return {'status':'fresh','fingerprint':fingerprint,'last_training_date':model['last_training_date'],'training_games':len(eligible)}
    except Exception as exc:
        # Do not leak provider payloads/URLs or overwrite the previous valid model.
        return {'status':'failed','error':type(exc).__name__}
