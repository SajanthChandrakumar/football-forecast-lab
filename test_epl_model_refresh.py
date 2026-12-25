from copy import deepcopy
from datetime import datetime,timedelta,timezone
import pytest

from src.services.epl_model_refresh import refresh_epl_goal_model,cached_epl_candidate
from test_club_views import ViewCollection

NOW=datetime(2026,12,9,12,tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def decision_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)
    monkeypatch.setattr('src.services.epl_model_refresh.datetime',Clock)
    monkeypatch.setattr('src.services.prediction.datetime',Clock)


def seed():
    return dict(version='epl-training-v1',competition='epl2026',available_at='2026-12-07T12:00:00Z',rows=[
        dict(date='2026-10-01',home='Arsenal',away='Chelsea',goals=[1,1],xg=[1.2,1.1]),
        dict(date='2026-11-01',home='Chelsea',away='Arsenal',goals=[1,0],xg=[1.,.7]),
        dict(id='old',date='2026-12-06',kickoff='2026-12-06T15:00:00Z',home='Arsenal',away='Chelsea',goals=[1,1],xg=[1.3,.8])])


def fixture(key='new',day='2026-12-08',status='FT'):
    return dict(id=key,home_team='Arsenal',away_team='Chelsea',commence_time=day+'T15:00:00Z',
                completed=True,result_status=status,actual_score='6:0',is_ko_phase=False)


def cache():
    return ViewCollection([dict(_id='epl2026:matches_cache',source='espn',observed_at=NOW.isoformat(),data=[])])


def refresh(store,data,now=NOW):
    return refresh_epl_goal_model(store,seed=data,now=now,observed_at_fn=lambda:now)


def test_new_final_learns_once_and_partial_fixture_lists_do_not_erase_observations():
    data=seed();original=deepcopy(data);store=cache()
    assert refresh(store,data)['status']=='fresh'
    first=cached_epl_candidate(store,now=NOW)
    store.documents['epl2026:matches_cache']['data']=[fixture()]
    assert refresh(store,data)['status']=='fresh'
    updated=cached_epl_candidate(store,now=NOW)
    assert updated.fingerprint!=first.fingerprint
    assert updated.expected_goals('Arsenal','Chelsea')[0]>first.expected_goals('Arsenal','Chelsea')[0]
    for candidate in (first,updated):
        snapshot=store.documents['epl2026:native_goal_model:'+candidate.fingerprint]
        assert snapshot['fingerprint']==candidate.fingerprint
    writes=len(store.writes)
    assert refresh(store,data)['status']=='idle' and len(store.writes)==writes
    store.documents['epl2026:matches_cache']['data']=[]
    assert refresh(store,data)['status']=='idle'
    assert cached_epl_candidate(store,now=NOW).fingerprint==updated.fingerprint and data==original


def test_live_same_day_extra_time_conflicts_and_failed_fit_cannot_replace_good_model(monkeypatch):
    store=cache();data=seed();refresh(store,data)
    original=cached_epl_candidate(store,now=NOW).fingerprint
    store.documents['epl2026:matches_cache']['data']=[fixture('today','2026-12-09'),fixture('aet',status='AET'),dict(fixture('live'),completed=False)]
    assert refresh(store,data)['status']=='idle'
    assert cached_epl_candidate(store,now=NOW).fingerprint==original
    store.documents['epl2026:matches_cache']['data']=[dict(fixture('old','2026-12-06'),away_team='Liverpool')]
    assert refresh(store,data)['status']=='failed'
    assert cached_epl_candidate(store,now=NOW).fingerprint==original
    store.documents['epl2026:matches_cache']['data']=[]
    monkeypatch.setattr('src.services.epl_model_refresh.fit_goal_rates',lambda *_:(_ for _ in ()).throw(RuntimeError('solver failed')))
    assert refresh(store,data,NOW+timedelta(days=1))['status']=='failed'
    assert cached_epl_candidate(store,now=NOW).fingerprint==original


def test_cached_model_is_read_only_and_rejects_future_or_changed_payload():
    store=cache();refresh(store,seed());writes=len(store.writes)
    assert cached_epl_candidate(store,now=NOW) is not None and len(store.writes)==writes
    assert cached_epl_candidate(store,now=NOW-timedelta(seconds=1)) is None
    store.documents['epl2026:native_goal_model']['payload']['rates']['base_home']+=1
    assert cached_epl_candidate(store,now=NOW) is None


def test_prediction_factory_reads_updated_model_and_preserves_earlier_decisions():
    from src.math_engine import MathEngine
    from src.services.prediction import PredictionService
    store=cache();refresh(store,seed());writes=len(store.writes)
    service=PredictionService.for_competition(MathEngine.__new__(MathEngine),'epl2026',cache_collection=store)
    assert service.club_goals_candidate.fingerprint==cached_epl_candidate(store,now=NOW).fingerprint
    context=dict(stage='league',commence_time='2026-12-10T15:00:00Z')
    inputs=dict(odds=None,elo=None,competition='epl2026',context=context,candidate_teams=('Arsenal','Chelsea'))
    before=service.predict(**inputs,observed_at='2026-12-08T12:00:00Z')
    after=service.predict(**inputs,observed_at=NOW.isoformat())
    assert before['input_provenance']['team_strength']['model_sha256']==service.club_goals_fallback.fingerprint
    assert after['input_provenance']['team_strength']['model_sha256']==service.club_goals_candidate.fingerprint
    odds=dict(source='espn',observed_at='2026-12-08T12:00:00Z',odds=dict(home=1.8,draw=3.5,away=4.2))
    implicit=service.predict(**(inputs|{'odds':odds}))
    explicit=service.predict(**(inputs|{'odds':odds}),observed_at=odds['observed_at'])
    assert implicit['model_version']==explicit['model_version']
    assert implicit['input_provenance'].get('team_strength')==explicit['input_provenance'].get('team_strength')
    assert len(store.writes)==writes


def test_failed_model_read_and_corrupted_retained_results_never_replace_a_snapshot():
    class FailingRead(ViewCollection):
        fail=False
        def find_one(self,query,projection=None):
            if self.fail and query.get('_id')=='epl2026:native_goal_model':raise RuntimeError('temporary store error')
            return super().find_one(query,projection)
    store=FailingRead(list(cache().documents.values()));data=seed()
    store.documents['epl2026:matches_cache']['data']=[fixture()]
    refresh(store,data)
    previous=deepcopy(store.documents['epl2026:native_goal_model'])
    store.documents['epl2026:matches_cache']['data']=[];store.fail=True
    assert refresh(store,data,NOW+timedelta(days=1))['status']=='failed'
    assert store.documents['epl2026:native_goal_model']==previous
    store.fail=False
    store.documents['epl2026:native_goal_model']['observations'][0].update(goals=[20,0],xg=[20,0])
    assert cached_epl_candidate(store,now=NOW) is None
    assert refresh(store,data,NOW+timedelta(days=1))['status']=='failed'


def test_final_cannot_be_observed_before_its_kickoff():
    store=cache();data=seed();refresh(store,data)
    original=cached_epl_candidate(store,now=NOW).fingerprint
    store.documents['epl2026:matches_cache'].update(observed_at='2026-12-07T12:00:00Z',data=[fixture()])
    assert refresh(store,data)['status']=='failed'
    assert cached_epl_candidate(store,now=NOW).fingerprint==original


def test_fixture_maintenance_refreshes_future_inference_without_rewriting_saved_tips(monkeypatch):
    from src.math_engine import MathEngine
    from src.services.epl_model_refresh import _digest
    from src.services.maintenance import _refresh_fixtures,_persist_club_predictions,_sync_completed_results
    data=seed();monkeypatch.setattr('src.services.epl_model_refresh._seed',lambda:(data,_digest(data)))
    store=cache();engine=MathEngine.__new__(MathEngine);engine.team_forms={}
    past=fixture()
    upcoming=dict(fixture('next','2026-12-12'),completed=False,result_status=None,actual_score=None)
    archive=ViewCollection([dict(_id='new',metadata=dict(home_team='Arsenal',away_team='Chelsea',commence_time=past['commence_time']),
                                prediction=dict(user_tip='2:1',model_tip='0:1',top_tip='0:1',frozen_at='2026-12-08T14:45:00Z'))])
    tips=deepcopy(archive.documents['new']['prediction'])
    status=_refresh_fixtures(store,'epl2026',lambda **_:[past,upcoming],NOW)
    assert status['goal_model_status']['status']=='fresh'
    fixtures=store.documents['epl2026:matches_cache']['data']
    _sync_completed_results(archive,fixtures,'epl2026',cache_collection=store)
    preserved=deepcopy(next(x for x in fixtures if x['id']=='new'))
    assert _persist_club_predictions(store,'epl2026',engine,None)==1
    updated=next(x for x in store.documents['epl2026:matches_cache']['data'] if x['id']=='next')
    assert updated['input_provenance']['team_strength']['model_sha256']==cached_epl_candidate(store).fingerprint
    assert next(x for x in store.documents['epl2026:matches_cache']['data'] if x['id']=='new')==preserved
    assert archive.documents['new']['prediction']==tips
