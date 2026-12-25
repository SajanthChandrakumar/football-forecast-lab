"""Measured match xG must not be confused with the engine's forecast xG."""
from copy import deepcopy
from datetime import datetime, timedelta
import pytest

from src.services.epl_measured_xg import verified_fpl_xg, refresh_epl_measured_xg
from src.services.epl_model_refresh import cached_epl_candidate
from test_epl_model_refresh import NOW, cache, fixture, seed, refresh


@pytest.fixture(autouse=True)
def decision_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)
    monkeypatch.setattr('src.services.epl_model_refresh.datetime', Clock)
    monkeypatch.setattr('src.services.prediction.datetime', Clock)


def inputs():
    starters = [dict(id=i, stats=dict(minutes=90, starts=1, expected_goals='.1' if i<=11 else '.2',
                                  goals_scored=int(i in (1,12)), own_goals=int(i==13)),
                     explain=[dict(fixture=140, stats=[])]) for i in range(1,23)]
    official=dict(id=140, event=14, finished=True, kickoff_time='2026-12-08T15:00:00Z',
                  team_h=1, team_a=2, team_h_score=2, team_a_score=1,
                  stats=[dict(identifier='bps',h=[dict(element=i,value=1) for i in range(1,12)],
                              a=[dict(element=i,value=1) for i in range(12,23)])])
    return [official], dict(teams=[dict(id=1,name='Arsenal'),dict(id=2,name='Chelsea')]), dict(elements=starters), [dict(fixture(),actual_score='2:1')]


def test_complete_xg_pair_requires_matched_final_and_complete_match_specific_players():
    fs,b,g,refs=inputs();original=deepcopy((fs,b,g,refs))
    rows=verified_fpl_xg(fs,b,g,refs,observed_at=NOW)
    assert len(rows)==1 and rows[0]['id']=='new'
    assert rows[0]['xg']==pytest.approx([1.1,2.2]) and rows[0]['goals']==[2,1]
    assert rows[0]['source']=='fpl' and rows[0]['fpl_id']==140
    assert (fs,b,g,refs)==original


@pytest.mark.parametrize('corruption',['missing_player','duplicate_player','ambiguous_week','wrong_result','wrong_kickoff','wrong_team','unknown_side','bad_xg','future','not_final'])
def test_ambiguous_or_incomplete_measured_pairs_are_never_admitted(corruption):
    fs,b,g,refs=inputs()
    if corruption=='missing_player':g['elements'].pop()
    if corruption=='duplicate_player':g['elements'].append(deepcopy(g['elements'][0]))
    if corruption=='ambiguous_week':g['elements'][0]['explain'].append(dict(fixture=141,stats=[]))
    if corruption=='wrong_result':fs[0]['team_h_score']=3
    if corruption=='wrong_kickoff':fs[0]['kickoff_time']='2026-12-08T16:00:00Z'
    if corruption=='wrong_team':b['teams'][1]['name']='Liverpool'
    if corruption=='unknown_side':fs[0]['stats'][0]['h'].pop()
    if corruption=='bad_xg':g['elements'][0]['stats']['expected_goals']='NaN'
    if corruption=='future':refs[0]['commence_time']=fs[0]['kickoff_time']='2026-12-10T15:00:00Z'
    if corruption=='not_final':refs[0]['result_status']='AET'
    try:rows=verified_fpl_xg(fs,b,g,refs,observed_at=NOW)
    except ValueError:rows=[]
    assert rows==[]


def test_cached_source_upgrades_goal_fallback_once_and_failures_keep_learned_data():
    fs,b,g,refs=inputs();store=cache();store.documents['epl2026:matches_cache']['data']=refs
    refresh(store,seed());before=cached_epl_candidate(store,now=NOW)
    payloads={'fixtures/':fs,'bootstrap-static/':b,'event/14/live/':g}
    calls=[]
    def fetch(url,**kwargs):
        key=url.split('/api/')[1];calls.append(key)
        value=deepcopy(payloads[key])
        return type('Response',(),{'raise_for_status':lambda _:None,'json':lambda _:value})()
    result=refresh_epl_measured_xg(store,refs,now=NOW,request_get=fetch)
    assert result['status']=='fresh' and result['measured_matches']==1
    assert refresh(store,seed())['status']=='fresh'
    after=cached_epl_candidate(store,now=NOW)
    assert after.fingerprint!=before.fingerprint
    assert store.documents['epl2026:native_goal_model']['observations'][0]['xg']==pytest.approx([1.1,2.2])
    assert refresh(store,seed())['status']=='idle'
    assert refresh_epl_measured_xg(store,refs,now=NOW,request_get=fetch)['status']=='idle'
    assert len(calls)==3
    old=deepcopy(store.documents['epl2026:measured_xg'])
    def fail(*args,**kwargs):raise RuntimeError('offline')
    assert refresh_epl_measured_xg(store,refs,now=NOW+timedelta(days=1),request_get=fail)['status']=='failed'
    assert store.documents['epl2026:measured_xg']['data']==old['data']
    store.documents['epl2026:matches_cache']['data']=[]
    assert refresh(store,seed(),NOW+timedelta(days=1))['status']=='fresh'
    assert store.documents['epl2026:native_goal_model']['observations'][0]['xg']==pytest.approx([1.1,2.2])


def test_authenticated_maintenance_collects_measured_values_before_future_predictions(monkeypatch):
    from src.math_engine import MathEngine
    from src.services.maintenance import run_maintenance
    from src.services.epl_model_refresh import _digest
    from test_club_views import ViewCollection
    fs,b,g,refs=inputs();data=seed()
    monkeypatch.setattr('src.services.epl_model_refresh._seed',lambda:(data,_digest(data)))
    engine=MathEngine.__new__(MathEngine);engine.team_forms={}
    upcoming=dict(fixture('next','2026-12-12'),completed=False,result_status=None,actual_score=None)
    class MaintenanceCollection(ViewCollection):
        def insert_one(self,document):
            if document['_id'] in self.documents:raise RuntimeError('duplicate key')
            self.documents[document['_id']]=deepcopy(document)
        def delete_one(self,query):
            row=self.documents.get(query['_id'])
            if row and all(row.get(k)==v for k,v in query.items()):self.documents.pop(query['_id'])
    store=MaintenanceCollection([dict(_id='epl2026:matches_cache',data=[]),
                          dict(_id='epl2026:odds_discovery_state',observed_at=NOW.isoformat())])
    payloads={'fixtures/':fs,'bootstrap-static/':b,'event/14/live/':g}
    def fetch(url,**kwargs):
        value=deepcopy(payloads[url.split('/api/')[1]])
        return type('Response',(),{'raise_for_status':lambda _:None,'json':lambda _:value})()
    def measured(collection,fixtures,*,now=None):
        return refresh_epl_measured_xg(collection,fixtures,now=now,request_get=fetch)
    class Provider:
        def get_competition_odds(self,*args,**kwargs):return []
    saved=dict(user_tip='1:0',model_tip='0:2',top_tip='0:2',frozen_at='2026-12-08T14:45:00Z')
    archive=MaintenanceCollection([dict(_id='new',metadata=dict(home_team='Arsenal',away_team='Chelsea',
                  commence_time=refs[0]['commence_time']),prediction=deepcopy(saved))])
    result=run_maintenance(store,Provider(),competition='epl2026',now=NOW,math_engine=engine,
                           archive_collections=archive,fixture_fetcher=lambda **_:[*refs,upcoming],measured_xg_refresher=measured)
    assert 'measured_xg_status' in result,result
    assert result['measured_xg_status']['measured_matches']==1
    model=store.documents['epl2026:native_goal_model']
    assert model['observations'][0]['xg']==pytest.approx([1.1,2.2])
    future=next(r for r in store.documents['epl2026:matches_cache']['data'] if r['id']=='next')
    assert future['input_provenance']['team_strength']['model_sha256']==model['fingerprint']
    assert archive.documents['new']['prediction']==saved


def test_incomplete_recent_weeks_do_not_starve_older_backfill():
    fs,b,g,refs=inputs();store=cache();weeks=[]
    for week in (12,13,14):
        row=deepcopy(fs[0]);row.update(id=week,event=week);weeks.append(row)
    calls=[]
    def fetch(url,**kwargs):
        path=url.split('/api/')[1];calls.append(path)
        value=weeks if path=='fixtures/' else b if path=='bootstrap-static/' else dict(elements=[])
        return type('Response',(),{'raise_for_status':lambda _:None,'json':lambda _:deepcopy(value)})()
    assert refresh_epl_measured_xg(store,refs,now=NOW,request_get=fetch)['provider_calls']==4
    assert calls[-2:]==['event/14/live/','event/13/live/']
    refresh_epl_measured_xg(store,refs,now=NOW+timedelta(days=1),request_get=fetch)
    assert 'event/12/live/' in calls[4:] and len(calls)==8


@pytest.mark.parametrize('invalid',['none','future','checksum','wrong_score'])
def test_unusable_measured_source_never_replaces_fallback(invalid):
    fs,b,g,refs=inputs();store=cache();store.documents['epl2026:matches_cache']['data']=refs
    payloads={'fixtures/':fs,'bootstrap-static/':b,'event/14/live/':g}
    def fetch(url,**kwargs):
        return type('Response',(),{'raise_for_status':lambda _:None,'json':lambda _:deepcopy(payloads[url.split('/api/')[1]])})()
    refresh_epl_measured_xg(store,refs,now=NOW,request_get=fetch)
    source=store.documents['epl2026:measured_xg']
    if invalid=='none':source['source']='forecast'
    if invalid=='future':source['observed_at']=(NOW+timedelta(hours=1)).isoformat()
    if invalid=='checksum':source['data'][0]['xg']=[9.,9.]
    if invalid=='wrong_score':
        from src.services.epl_measured_xg import _digest
        source['data'][0]['goals']=[3,1];source['sha256']=_digest(source['data'])
    assert refresh(store,seed())['status']=='fresh'
    assert store.documents['epl2026:native_goal_model']['observations'][0]['xg']==[2,1]


def test_existing_measured_seed_pair_is_not_replaced_by_another_source():
    fs,b,g,refs=inputs();data=seed();old=data['rows'][-1]
    old.update(id='new',date='2026-12-08',kickoff=refs[0]['commence_time'],goals=[2,1],xg=[2.5,.8])
    store=cache();store.documents['epl2026:matches_cache']['data']=refs
    payloads={'fixtures/':fs,'bootstrap-static/':b,'event/14/live/':g}
    def fetch(url,**kwargs):
        return type('Response',(),{'raise_for_status':lambda _:None,'json':lambda _:deepcopy(payloads[url.split('/api/')[1]])})()
    refresh(store,data);before=cached_epl_candidate(store,now=NOW).fingerprint
    refresh_epl_measured_xg(store,refs,now=NOW,request_get=fetch)
    assert refresh(store,data)['status']=='idle'
    assert cached_epl_candidate(store,now=NOW).fingerprint==before


def test_older_measured_observation_cannot_roll_back_a_learned_pair():
    from src.services.epl_measured_xg import _digest
    fs,b,g,refs=inputs();store=cache();store.documents['epl2026:matches_cache']['data']=refs
    payloads={'fixtures/':fs,'bootstrap-static/':b,'event/14/live/':g}
    def fetch(url,**kwargs):
        return type('Response',(),{'raise_for_status':lambda _:None,'json':lambda _:deepcopy(payloads[url.split('/api/')[1]])})()
    refresh_epl_measured_xg(store,refs,now=NOW,request_get=fetch);refresh(store,seed())
    before=cached_epl_candidate(store,now=NOW).fingerprint
    source=store.documents['epl2026:measured_xg']
    source['data'][0].update(xg=[9.,9.],observed_at=(NOW-timedelta(hours=1)).isoformat())
    source['sha256']=_digest(source['data'])
    assert refresh(store,seed())['status']=='idle'
    assert cached_epl_candidate(store,now=NOW).fingerprint==before
