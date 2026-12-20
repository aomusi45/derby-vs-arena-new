"""Export only race-ready fields of archived player champions; no owner identifiers."""
import json, os, math
from pathlib import Path
from weekly_awards import list_docs, ROOT, ranking, week_start, doc_get
from datetime import datetime, timezone, date
from registered_horses import _firestore_value
from champion_horses import load_runner, STATS
import registered_horses

FEED='dbf-champion-feed-v1.json'
KEYS=STATS+('name','sex','coatType','age','growth','tactic','bestDistance','aptMin','aptMax','health','temperament','going')

def owner_rider_fields(r):
    if r.get('df32MainJockey') != 'オーナー騎手': return {}
    t=r.get('df462OwnerJockey')
    if not isinstance(t,dict): return {}
    p=t.get('points'); keys=('early','speed','burst','guts','sustain','stamina')
    if not isinstance(p,dict) or any(type(p.get(k)) is not int or not 0<=p[k]<=20 for k in keys): return {}
    wins=t.get('g1Wins')
    if type(wins) is not int or wins<0 or sum(p[k] for k in keys)>5*min(12,wins//10): return {}
    name=r.get('df463MainJockeyName')
    if not isinstance(name,str) or not name.strip() or len(name)>60: return {}
    return {'arenaOwnerPoints':{k:p[k] for k in keys},'arenaOwnerRider':name.strip()}

def candidate_for_week(token, week, identity, expected):
    index=(date.fromisoformat(week)-date(1970,1,1)).days//7
    for key in (f'{identity}_{index}', identity):
        doc=doc_get(token,'vs_weekly_candidate_payloads/'+key)
        if doc and all(doc.get('fields',{}).get(k,{}).get('stringValue')==v for k,v in expected.items()):
            return doc
    return None

def weekly_rows(token, week):
    rows=[]
    for rank, horse in enumerate(ranking(token,week)[:10],1):
        identity=horse['rankingId']
        if not identity.startswith('p_'): continue
        expected={'weekStart':week,'rankingId':identity,'horseName':horse['horseName'],'ownerName':horse['ownerName']}
        doc=candidate_for_week(token,week,identity,expected)
        if not doc: continue
        f=doc['fields']
        r=_firestore_value(f['roster'])
        if r.get('name')!=horse['horseName'] or r.get('sex') not in ('牡','牝','セ') or r.get('tactic') not in ('逃げ','先行','差し','追込'): continue
        row={k:r[k] for k in KEYS}
        row.update(owner_rider_fields(r))
        row['going']={k:r['going'][k] for k in ('良','稍重','重','不良')}
        if any(type(row[k]) not in (int,float) or not math.isfinite(row[k]) or not 0<=row[k]<=500 for k in STATS): continue
        if not 800<=row['aptMin']<=row['aptMax']<=4000: continue
        rows.append({'rank':rank,'ownerName':horse['ownerName'],'runner':row})
    return rows

def build(token):
    rows=[]
    for doc in list_docs(token,'vs_weekly_awards'):
        f=doc['fields']
        if not f.get('rankingId',{}).get('stringValue','').startswith('p_'): continue
        week=f['weekStart']['stringValue']
        if f.get('hasReplayHorse',{}).get('booleanValue',False):
            saved=load_runner(token,week)
            r=saved['runner']
        else:
            identity=f['rankingId']['stringValue']
            expected={k:f[k]['stringValue'] for k in ('weekStart','rankingId','horseName','ownerName')}
            candidate=candidate_for_week(token,week,identity,expected)
            if not candidate: continue
            cf=candidate.get('fields',{})
            if any(cf.get(k,{}).get('stringValue')!=f.get(k,{}).get('stringValue') for k in ('weekStart','rankingId','horseName','ownerName')): continue
            r=_firestore_value(cf['roster'])
            if r.get('name')!=f['horseName']['stringValue'] or r.get('sex') not in ('牡','牝','セ') or r.get('tactic') not in ('逃げ','先行','差し','追込'): continue
            if any(type(r.get(k)) not in (int,float) or not math.isfinite(r[k]) or not 0<=r[k]<=500 for k in STATS): continue
            saved={'generation':int(f['generation']['integerValue'])}
        row={k:r[k] for k in KEYS}
        row.update(owner_rider_fields(r))
        row['going']={k:r['going'][k] for k in ('良','稍重','重','不良')}
        for k in STATS+('bestDistance','aptMin','aptMax','health','temperament','age'):
            if type(row[k]) not in (int,float) or not math.isfinite(row[k]): raise ValueError('Invalid numeric field '+k)
        if not 800<=row['aptMin']<=row['aptMax']<=4000: raise ValueError('Invalid aptitude')
        rows.append({'weekStart':week,'generation':saved['generation'],'ownerName':f['ownerName']['stringValue'],'runner':row})
    now=datetime.now(timezone.utc)
    week=week_start(now)
    return {'version':1,'champions':sorted(rows,key=lambda r:r['generation']),'weekly':{'weekStart':week,'asOfMs':int(now.timestamp()*1000),'horses':weekly_rows(token,week)}}

def main():
    token=registered_horses._access_token(os.environ['FIREBASE_SERVICE_ACCOUNT_JSON'])
    result=build(token)
    path=ROOT/FEED
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    tmp.replace(path)
    print('Exported archived player champions:',len(result['champions']))

if __name__=='__main__': main()
