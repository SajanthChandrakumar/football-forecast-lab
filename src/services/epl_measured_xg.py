"""Verified post-match FPL xG; public prediction reads never contact this provider."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math

import requests

from src.competitions import competition_document_id
from src.constants import TEAM_MAPPING
from src.services.input_validation import bounded_score
from src.services.snapshots import parse_time

BASE_URL = 'https://fantasy.premierleague.com/api/'
ALIASES = {'Man Utd':'Manchester United','Man City':'Manchester City','Spurs':'Tottenham Hotspur',
           "Nott'm Forest":'Nottingham Forest','Wolves':'Wolverhampton Wanderers'}


def _team(name):
    name = ALIASES.get(name, name)
    return ''.join(c for c in TEAM_MAPPING.get(name,name).casefold() if c.isalnum())


def _digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def verified_fpl_xg(fixtures, bootstrap, live, references, *, observed_at):
    """Return complete pairs only, matching independent regulation results and kickoff."""
    current = parse_time(observed_at)
    names = {row['id']: row['name'] for row in bootstrap['teams']}
    independent = {}
    for row in references:
        if (row.get('completed') is not True or row.get('result_status') != 'FT'
                or row.get('is_ko_phase') or row.get('stage') not in (None,'league')):
            continue
        key = parse_time(row['commence_time']), _team(row['home_team']), _team(row['away_team'])
        if key in independent: raise ValueError('Ambiguous independent match')
        independent[key] = row
    eligible, sides, blocked = {}, {}, set()
    for row in fixtures:
        if row.get('finished') is not True: continue
        kickoff = parse_time(row['kickoff_time'])
        if kickoff.date() >= current.date(): continue
        key = kickoff, _team(names[row['team_h']]), _team(names[row['team_a']])
        ref = independent.get(key)
        goals = [row['team_h_score'], row['team_a_score']]
        if (ref is None or any(type(v) is not int or v < 0 for v in goals)
                or goals != list(map(int,bounded_score(ref['actual_score']).split(':')))):
            continue
        fid = row['id']
        if fid in eligible: raise ValueError('Duplicate FPL fixture')
        eligible[fid] = row, ref
        attribution = {}
        for stat in row.get('stats') or []:
            for side in ('h','a'):
                for item in stat.get(side) or []:
                    player = item['element']
                    if player in attribution and attribution[player] != side:
                        raise ValueError('Player attributed to both sides')
                    attribution[player] = side
        sides[fid] = attribution
    players, seen, minutes = defaultdict(list), set(), {}
    for player in live['elements']:
        pid = player['id']
        if pid in seen: raise ValueError('Duplicate live player')
        seen.add(pid)
        stats = player['stats']
        minutes[pid] = stats.get('minutes',0)
        if not (stats.get('minutes') or stats.get('starts') or stats.get('played')): continue
        explanations = player.get('explain') or []
        ids = {item['fixture'] for item in explanations}
        if len(explanations) != 1:
            blocked.update(ids & eligible.keys())
            continue
        fid = explanations[0]['fixture']
        if fid not in eligible: continue
        side = sides[fid].get(pid)
        try:
            xg = float(stats['expected_goals'])
            starts = stats['starts']
            goals, own = stats['goals_scored'], stats['own_goals']
            if (side is None or type(minutes[pid]) is not int or minutes[pid]<0
                    or isinstance(stats['expected_goals'],bool) or not math.isfinite(xg) or xg < 0
                    or type(starts) is not int or starts not in (0,1)
                    or any(type(v) is not int or v < 0 for v in (goals,own))):
                raise ValueError('Invalid or unattributed player values')
        except (KeyError,TypeError,ValueError):
            blocked.add(fid)
            continue
        players[fid].append((side,starts,xg,goals,own,pid))
    result = []
    for fid, (official, ref) in eligible.items():
        if fid in blocked: continue
        teams = [[p for p in players[fid] if p[0] == side] for side in ('h','a')]
        if any(sum(p[1] for p in team) != 11 for team in teams): continue
        # Catch missing substitutes, including ones whose xG would otherwise disappear silently.
        explained = {p[5] for team in teams for p in team}
        if not set(sides[fid]).issubset(seen): continue
        if any(pid not in explained for pid in sides[fid] if minutes[pid]>0): continue
        goals = [official['team_h_score'],official['team_a_score']]
        reconciled = [sum(p[3] for p in teams[i])+sum(p[4] for p in teams[1-i]) for i in range(2)]
        if reconciled != goals: continue
        xg = [math.fsum(p[2] for p in team) for team in teams]
        if sum(xg) == 0: continue  # Missing historical xG is sometimes encoded as all zeros.
        result.append(dict(id=str(ref.get('id') or ref['event_id']),date=parse_time(ref['commence_time']).date().isoformat(),
                           kickoff=parse_time(ref['commence_time']).isoformat(),home=ref['home_team'],away=ref['away_team'],
                           goals=goals,xg=xg,source='fpl',fpl_id=fid,gameweek=official['event'],observed_at=current.isoformat()))
    return result


def refresh_epl_measured_xg(cache, fixtures, *, now=None, request_get=None):
    """Bounded free-provider refresh, keeping the last good source on failure."""
    current = parse_time(now or datetime.now(timezone.utc))
    key = competition_document_id('epl2026','measured_xg')
    calls = 0
    try:
        previous = cache.find_one({'_id':key}) or {}
        if previous.get('data') and _digest(previous['data']) != previous.get('sha256'):
            raise ValueError('Corrupt measured source')
        attempt = previous.get('last_attempt') or {}
        if attempt.get('observed_at'):
            elapsed = current-parse_time(attempt['observed_at'])
            interval = timedelta(days=1) if attempt.get('status')=='fresh' else timedelta(hours=1)
            if timedelta(0) <= elapsed < interval: return {'status':'idle','provider_calls':0}
        def fetch(path):
            nonlocal calls
            calls += 1
            response = (request_get or requests.get)(BASE_URL+path,timeout=20)
            response.raise_for_status()
            return response.json()
        official = fetch('fixtures/')
        # A week is complete only if every independently matched past fixture has a measured pair.
        completed_weeks = set(previous.get('completed_weeks') or [])
        checked = dict(previous.get('checked_weeks') or {})
        due = {r['event'] for r in official if r.get('finished') is True and r.get('event') is not None
               and parse_time(r['kickoff_time']).date()<current.date()}-completed_weeks
        # An incomplete newest week must not starve the older missing weeks forever.
        due = sorted(due,key=lambda week:(checked.get(str(week),''),-week))[:2]
        rows = {str(r['id']):r for r in previous.get('data') or []}
        bootstrap = fetch('bootstrap-static/') if due else None
        for week in due:
            week_fixtures = [r for r in official if r.get('event')==week]
            live = fetch(f'event/{week}/live/')
            observed = current if now is not None else datetime.now(timezone.utc)
            checked[str(week)] = observed.isoformat()
            verified = verified_fpl_xg(week_fixtures,bootstrap,live,fixtures,observed_at=observed)
            hashes = dict(fixtures=_digest(official),teams=_digest(bootstrap['teams']),players=_digest(live))
            for row in verified: rows[row['id']] = row | {'source_sha256':hashes}
            expected = {r['id'] for r in week_fixtures if r.get('finished') is True}
            if (expected and expected=={r['fpl_id'] for r in rows.values() if r['gameweek']==week}
                    and all(r.get('finished') is True for r in week_fixtures)):
                completed_weeks.add(week)
        observed = current if now is not None else datetime.now(timezone.utc)
        data = sorted(rows.values(),key=lambda r:r['id'])
        cache.update_one({'_id':key},{'$set':dict(source='fpl',data=data,sha256=_digest(data),
                        observed_at=observed.isoformat(),completed_weeks=sorted(completed_weeks),
                        checked_weeks=checked,
                        last_attempt=dict(status='fresh',observed_at=observed.isoformat()))},upsert=True)
        return {'status':'fresh','provider_calls':calls,'measured_matches':len(data),'observed_at':observed.isoformat()}
    except Exception as exc:
        cache.update_one({'_id':key},{'$set':{'last_attempt':dict(status='failed',observed_at=current.isoformat())}},upsert=True)
        return {'status':'failed','provider_calls':calls,'error':type(exc).__name__}
