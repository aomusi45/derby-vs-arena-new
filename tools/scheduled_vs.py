#!/usr/bin/env python3
"""Record one official G1 in Chromium and publish a two-hour replay manifest.

The *existing* DBF physics and replay code run in a temporary derived page;
only the selected race's name/course metadata are substituted. If recording
fails no race is published. No placeholder or randomly invented replay is made.
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import os
import re
import shutil
import socketserver
import tempfile
import threading
import time
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
import registered_horses

ROOT = Path(__file__).resolve().parents[1]
SLOT_MS = 1_200_000
DAY_MS = 86_400_000
PAPER_MS = 30_000
RECORD_NAME = 'derby-fantasy-official-vs-replay'


def load_catalog() -> dict:
    data = json.loads((ROOT / 'race_catalog.json').read_text(encoding='utf-8'))
    if data['version'] != 1 or data['intervalMinutes'] != 20 or not data['races']:
        raise ValueError('公式GⅠ番組表が不正です')
    return data


def cycle_card(slot: int, catalog: dict) -> dict:
    anchor = int(datetime.fromisoformat(catalog['cycleStartsAt']).timestamp() * 1000) // SLOT_MS
    return catalog['races'][(slot - anchor) % len(catalog['races'])]


def price_for(place: int, card: dict) -> int:
    ratios = [1, .40, .25, .15, .10]
    if not 1 <= place <= 5:
        return 0
    # Avoid floating-point surprises on round(): all ratios are exact integer / 100.
    rate100 = [100, 40, 25, 15, 10][place - 1]
    return (card['firstPrizeYen'] * rate100 + 50) // 100


def build_game(card: dict) -> str:
    paths = [ROOT / f'vs_replay_engine_part{i}.txt' for i in (1, 2)]
    if any(not p.is_file() for p in paths):
        raise FileNotFoundError('既存のVSエンジン2ファイルが必要です。レース計算を作り直しません。')
    original = ''.join(p.read_text(encoding='utf-8') for p in paths)
    name = json.dumps(card['name'], ensure_ascii=False)
    venue = json.dumps(card['venue'], ensure_ascii=False)
    # The newspaper-first boot calls chooseMonthlyRace(), which can choose a
    # different race from the scheduled card. Select the scheduled G1 explicitly
    # before prepareNewRace(), otherwise the VS race may run at the wrong distance.
    scheduled_card = (
        "const initialCard=monthlyRaceCards(GRADED_MONTH_CORRECTIONS[" + name + "]||" +
        str(int(card['month'])) + ").find(r=>"
        "r.name===" + name + "&&r.venue===" + venue +
        "&&r.distance===" + str(int(card['distance'])) +
        "&&r.layout===" + json.dumps(card['layout'], ensure_ascii=False) +
        "&&r.surface==='芝'&&r.grade==='GⅠ');"
    )
    replacements = [
        ('const initialCard=chooseMonthlyRace();', scheduled_card),
        (
            'let currentRace=GRADED_RACES_V78[0];',
            'let currentRace=GRADED_RACES_V78.find(r=>r.name==='+name+')||GRADED_RACES_V78[0];'
        ),
        (
            "currentRace={name:'VS対戦レース',venue:'東京',surface:'芝',grade:'VS',distance,",
            'currentRace={name:'+name+',venue:'+venue+",surface:'芝',grade:'GⅠ',distance,"
        ),
        (
            "month:calendarMonth,layout:'本',weightRule:'定量',ages:'4+',classType:'vs'};",
            'month:'+str(card['month'])+',layout:'+json.dumps(card['layout'],ensure_ascii=False)+
            ',weightRule:'+json.dumps(card['weightRule'],ensure_ascii=False)+
            ',ages:'+json.dumps(card['ages'],ensure_ascii=False)+
            ',female:'+('true' if card['female'] else 'false')+",classType:'vs'};"
        ),
        (
            "$('courseInfo').textContent=`VS対戦競馬場｜芝${distance}m｜馬場：${going}｜${STARTERS}頭`;",
            "$('courseInfo').textContent=`"+card['venue']+"競馬場｜芝${distance}m｜馬場：${going}｜${STARTERS}頭`;"
        ),
        (
            "document.querySelector('.race-title').firstChild.textContent='VS対戦レース ';",
            "document.querySelector('.race-title').firstChild.textContent="+name+"+' ';"
        ),
        (
            "document.querySelector('.race-title .g1').textContent='VS';",
            "document.querySelector('.race-title .g1').textContent='GⅠ';"
        ),
    ]
    for old, new in replacements:
        count = original.count(old)
        if count != 1:
            raise ValueError(f'エンジンの対応部分が変更されています（{count}件）：{old[:65]}')
        original = original.replace(old, new, 1)
    # V13: boost the final normalized COM abilities, after the existing -10.
    # Stability is explicitly excluded; player snapshots are untouched.
    old_stats = "for(const key of keySet)h[key]=Math.max(0,clamp(numeric(stats[key],80),0,500)-(row.isCom?10:0));"
    new_stats = old_stats + "\n  if(row.isCom===true)for(const key of keySet)if(key!=='stability')h[key]*=1.3;"
    if original.count(old_stats) != 1:
        raise ValueError('Official VS COM ability adjustment point mismatch')
    original = original.replace(old_stats, new_stats, 1)
    # V468 owner jockey: race-only snapshot adjustment, after rider assignment.
    owner_patches = [('function assignRaceRiders(chosen,card){', 'const DF461_RACE_KEYS={early:\'early\',speed:\'sp\',burst:\'kick\',guts:\'grit\',sustain:\'sustain\',stamina:\'sta\'};\nfunction df461Redistribute(h,points){\n const keys=Object.keys(DF461_RACE_KEYS),out={...h};\n const total=keys.reduce((a,k)=>a+(Number(points?.[k])||0),0);\n if(!total)return out;\n const zero=keys.filter(k=>!Number(points?.[k]));const donors=zero.length?zero:keys;\n for(const k of keys){const stat=DF461_RACE_KEYS[k];out[stat]=Number(h[stat])+(Number(points?.[k])||0)-(donors.includes(k)?total/donors.length:0);}\n return out;\n}\nfunction df461ApplyVsSkills(h,skills){\n const out={...h},keys=Object.keys(DF461_RACE_KEYS),rates=[3,5,7,10],totals=Array(6).fill(0),seen=[];\n for(const n of Array.isArray(skills)?skills:[]){\n  if(seen.length>=4||!n||!Number.isInteger(n.col)||!Number.isInteger(n.row)||n.col<0||n.col>5||n.row<0||n.row>3)break;\n  const prev=seen[seen.length-1];\n  if((!prev&&n.row!==0)||(prev&&(Math.abs(prev.col-n.col)>1||Math.abs(prev.row-n.row)>1))||seen.some(x=>x.col===n.col&&x.row===n.row))break;\n  seen.push(n);totals[n.col]+=rates[n.row];\n }\n keys.forEach((k,i)=>{if(totals[i])out[DF461_RACE_KEYS[k]]=Number(h[DF461_RACE_KEYS[k]])*(1+totals[i]/100);});\n return out;\n}\nconst DF483_COM_SKILLS=Object.freeze({"J.モレイロ":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"竹豊":[{"col":5,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"C.ルメイル":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"C.デムーラ":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"M.バルザローネ":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"河田将雅":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"横川典弘":[{"col":5,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"戸﨑圭太":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"横川武史":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"D.レイン":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"横川和生":[{"col":4,"row":0},{"col":5,"row":1},{"col":4,"row":2},{"col":3,"row":3}],"阪井瑠星":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"M.デムーラ":[{"col":2,"row":0},{"col":3,"row":1},{"col":4,"row":2},{"col":3,"row":3}],"T.マーカント":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"池副謙一":[{"col":2,"row":0},{"col":3,"row":1},{"col":4,"row":2},{"col":3,"row":3}],"松川弘平":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"北邑友一":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"岩多望来":[{"col":2,"row":0},{"col":3,"row":1},{"col":4,"row":2},{"col":3,"row":3}],"田邊裕信":[{"col":5,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"鮫嶋克駿":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"A.プーシアン":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"岩多康誠":[{"col":3,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"西邑淳也":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"F.ゴンサルベズ":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"三裏皇成":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"津邑明秀":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"吉多隼人":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"濱中俊":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"萩野極":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"内多博幸":[{"col":3,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"古河吉洋":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"管原明良":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"石河裕紀人":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"丹井祐次":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"M.ディル":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"佐々本大輔":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"吉邑誠之助":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"酒居学":[{"col":3,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"福英明":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":4,"row":3}],"末若風馬":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"杉源誠人":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"松元大輝":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"髙杉吏麒":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"冨田暁":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":3,"row":3}],"田川旺佑":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"源優介":[{"col":1,"row":0},{"col":2,"row":1},{"col":3,"row":2},{"col":2,"row":3}],"田川貫太":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"石箸脩":[{"col":4,"row":0},{"col":3,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"今邑聖奈":[{"col":0,"row":0},{"col":1,"row":1},{"col":2,"row":2},{"col":1,"row":3}],"藤掛貴志":[{"col":3,"row":0},{"col":4,"row":1},{"col":3,"row":2},{"col":2,"row":3}]});\nfunction df483ComVsStats(h){\n if(h.df462VsApplied||!h.dfV30VsHorse||!Object.prototype.hasOwnProperty.call(DF483_COM_SKILLS,h.jockey))return h;\n return {...df461ApplyVsSkills(h,DF483_COM_SKILLS[h.jockey]),df462VsApplied:true};\n}\nfunction arenaOwnerStats(h){if(h.df462OwnerAssigned!==true)return df483ComVsStats(h);if(h.df462VsApplied||!h.dfV30VsHorse||h.isCom||h.df462OwnerAssigned!==true||h.df32MainJockey!==\'オーナー騎手\'||!h.df462OwnerJockey)return h;const points=Object.fromEntries(Object.keys(DF461_RACE_KEYS).map(k=>[k,Math.max(0,Math.min(20,Math.floor(Number(h.df462OwnerJockey.points?.[k])||0)))]));if(Object.values(points).reduce((a,b)=>a+b,0)>60)return h;return {...df461ApplyVsSkills(df461Redistribute(h,points),h.df462OwnerJockey.skills),df462VsApplied:true};}\nfunction assignRaceRiders(chosen,card){'), ('  const history=[horse.df32MainJockey,', "  horse.df462OwnerAssigned=false;\n  const ownerKey='arena-owner:'+horse.df462RiderKey;\n  if(horse.dfV30VsHorse&&!horse.isCom&&horse.df32MainJockey==='オーナー騎手'&&horse.df462OwnerJockey&&horse.df462RiderKey&&!used.has(ownerKey)){used.add(ownerKey);horse.df462OwnerAssigned=true;horse.jockey=horse.df463MainJockeyName||'オーナー騎手';horse.jockeyHistory=false;horse.jockeySkills={...horse.df32MainJockeySkills,name:horse.jockey};continue;}\n  const history=[horse.df32MainJockey,"), ("df32MainJockey:row.df32MainJockey||'',df32MainJockeySkills:row.df32MainJockeySkills||null,isCom:!!row.isCom", "df32MainJockey:row.df32MainJockey||'',df32MainJockeySkills:row.df32MainJockeySkills||null,df462OwnerJockey:row.df462OwnerJockey||null,df463MainJockeyName:row.df463MainJockeyName||'',df462RiderKey:row.df462RiderKey||null,isCom:!!row.isCom"), ('DEF=picked.map((h,i)=>({...makeStarter(h.name,i,h),', 'DEF=picked.map((h,i)=>({...makeStarter(h.name,i,arenaOwnerStats(h)),'), (".sort((a,b)=>['startSkill','paceSkill','calmSkill','timingSkill','finishSkill','escapeSkill','frontSkill','stalkSkill','closerSkill'].reduce((v,k)=>v+Number(b[k])-Number(a[k]),0))", '.sort((a,b)=>b.skillTotal-a.skillTotal)')]
    for old, new in owner_patches:
        if original.count(old) != 1:
            raise ValueError("Owner jockey engine patch mismatch: " + old[:80])
        original = original.replace(old, new, 1)
    # Only the official production's roster SOURCE is switched. The original
    # physics, motion, camera, finish and recorder remain untouched.
    # Arena-only S/SS equal-weight lottery. Do not change the normal game's
    # special-horse gate, fixed race placements, ability data or racing physics.
    injection = r"""const field=(()=>{
      const incoming=Array.isArray(window.__dfOfficialEntries)?window.__dfOfficialEntries:[];
      const card=currentRace;
      const ageAllowed=(age)=>Number.isInteger(age)&&(
        card.ages==='2'?age===2:card.ages==='3'?age===3:
        card.ages==='3+'?age>=3:card.ages==='4+'?age>=4:false);
      const selected=incoming.filter(x=>x&&x.runner&&
        ['牡','牝','セ'].includes(x.runner.sex)&&ageAllowed(x.runner.age)&&
        (!card.female||x.runner.sex==='牝')).slice(0,18);
      const usedNames=new Set(selected.map(x=>x.runner.name));
      const field=selected.map(x=>({...x.runner,registrationId:x.registrationId,
        ownerName:x.ownerName||'',df462RiderKey:x.ownerUid||'',isCom:false}));
      const officialAge=(horse)=>{
        const [debut,last]=registryAgeLimits(horse);
        const age=card.ages==='2'?2:card.ages==='3'?3:
          card.ages==='4+'?Math.max(4,debut):Math.max(3,debut);
        if(age<debut||age>last||age>8)return null;
        return age;
      };
      const blocked=new Set(window.__dfV21BlockedCom||[]);
      const candidates=[];
      const reserveTemplates=[];
      for(const h of HORSE_DB){
        if(h.overallRank!=='S'&&h.overallRank!=='SS')continue;
        if(h.surface!==card.surface||(card.female&&h.sex!=='牝'))continue;
        
        const age=officialAge(h);
        if(age===null)continue;
        // Original historical shortest/longest starts, each with the normal
        // 200m aptitude allowance. No regular-season star/priority lottery.
        const lo=Number.isFinite(h.coreMin)?Math.max(600,h.coreMin-200):h.aptMin;
        const hi=Number.isFinite(h.coreMax)?h.coreMax+200:h.aptMax;
        if(!Number.isFinite(lo)||!Number.isFinite(hi)||
           card.distance<lo||card.distance>hi)continue;
        reserveTemplates.push({h,age});
        if(!usedNames.has(h.name)&&!blocked.has(h.name))candidates.push({h,age,name:h.name});
      }
      // Uniform selection without replacement: S and SS get no extra weight.
      for(let i=candidates.length-1;i>0;i--){
        const j=Math.floor(Math.random()*(i+1));
        [candidates[i],candidates[j]]=[candidates[j],candidates[i]];
      }
      // V24: fill shortages with separately named reserve COM horses.
      // Each reserve has its own existing name-based career identity.
      const reservedNames=new Set([...usedNames,...blocked,...candidates.map(x=>x.name),...HORSE_DB.map(x=>x.name)]);
      if(field.length+candidates.length<18&&reserveTemplates.length){
        for(let i=reserveTemplates.length-1;i>0;i--){
          const j=Math.floor(Math.random()*(i+1));
          [reserveTemplates[i],reserveTemplates[j]]=[reserveTemplates[j],reserveTemplates[i]];
        }
        for(let i=0;field.length+candidates.length<18;i++){
          const {h,age}=reserveTemplates[i%reserveTemplates.length];
          let n=1,name;
          do{name=h.name+'・予備'+n++;}while(reservedNames.has(name));
          reservedNames.add(name);
          candidates.push({h,age,name});
        }
      }
      for(const {h,age,name} of candidates){
        if(field.length>=18)break;
        field.push({
          name,sex:h.sex,coatType:h.coatType,tactic:h.tactic,age,
          growth:h.growth,bestDistance:h.bestDistance,
          aptMin:h.aptMin,aptMax:h.aptMax,
          // The game V98 normal-race COM snapshot uses the permanent
          // DF37 seven-stat table, then applies the V67 race-only -10.
          // Match by originalName, never by the displayed horse name.
          ...(()=>{
            const original=String(h.originalName||'');
            const fixed=DF37_NORMAL_COM_STATS.find(row=>row[0]===original);
            if(!fixed)throw Error('COM fixed race stats missing: '+original);
            const keys=['speed','sta','kick','early','sustain','grit','stability'];
            return Object.fromEntries(keys.map((key,i)=>[key,Math.max(0,Number(fixed[i+1])-10)]));
          })(),
          health:h.health,temperament:h.temperament,
          going:{...h.goingAptitude},g1Wins:h.g1Wins,
          form:75,fatigue:0,earnedPrize:0,isCom:true
        });
        usedNames.add(name);
      }
      // Never fall back to the normal game's A-rank/star-priority field:
      // that would silently violate the S+ and distance-aptitude rule.
      if(field.length<2)throw Error('公式VSのS以上・適性馬が2頭未満です');
      window.__dfOfficialComSelection={race:card.name,distance:card.distance,
        eligible:candidates.length,selected:field.filter(x=>x.isCom).length};
      for(let i=field.length-1;i>0;i--){
        const j=Math.floor(Math.random()*(i+1));
        [field[i],field[j]]=[field[j],field[i]];
      }
      window.__dfOfficialSelectedOrder=field.filter(x=>x.registrationId).map(x=>({
        registrationId:x.registrationId,name:x.name,ownerName:x.ownerName||''}));
      return field;
    })();"""
    if original.count('const field=fromPreparedField();') != 1:
        raise ValueError('公式出走馬フィールドの接続箇所が変更されています')
    original = original.replace('const field=fromPreparedField();', injection, 1)
    return original


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        return


class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


async def record_in_browser(card: dict, entrants: list[dict] | None = None, blocked_com: list[str] | None = None) -> dict:
    from playwright.async_api import async_playwright

    html = build_game(card)
    with tempfile.TemporaryDirectory(prefix='dfvs-') as dirname:
        page_file = Path(dirname) / 'record.html'
        page_file.write_text(html, encoding='utf-8')
        server = ThreadedServer(('127.0.0.1', 0), partial(QuietHandler, directory=dirname))
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        url = f'http://127.0.0.1:{server.server_address[1]}/record.html'
        try:
            async with async_playwright() as p:
                browser_path=(shutil.which('google-chrome') or shutil.which('google-chrome-stable')
                              or shutil.which('chromium') or shutil.which('chromium-browser'))
                if not browser_path:
                    raise RuntimeError('GitHub runner にChrome/Chromiumがありません。')
                browser = await p.chromium.launch(headless=True, executable_path=browser_path, args=[
                    '--no-sandbox', '--enable-webgl', '--enable-unsafe-swiftshader',
                    '--use-gl=angle', '--use-angle=swiftshader', '--disable-gpu-sandbox',
                    '--disable-dev-shm-usage'
                ])
                try:
                    context = await browser.new_context(viewport={'width': 960, 'height': 720},
                                                       device_scale_factor=1)
                    # Playwright sets the official entrants before the original
                    # module initializes. None/[] preserves existing COM fields.
                    await context.add_init_script(script='window.__dfOfficialEntries='+
                        json.dumps(entrants or [],ensure_ascii=False,separators=(',',':'))+';')
                    await context.add_init_script(script='window.__dfV21BlockedCom='+json.dumps(blocked_com or [],ensure_ascii=False)+';')
                    page = await context.new_page()
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)[:250]))
                    await page.goto(url, wait_until='domcontentloaded', timeout=120_000)
                    started = time.monotonic()
                    while time.monotonic() - started < 240:
                        probe = await page.evaluate('''() => ({
                          status:document.querySelector('#dfOfficialProductionStatus')?.textContent||'',
                          ready:!!window.__raceReady3D,
                          error:window.__df47BootError||'',
                          startReady:typeof window.__df47Start3D==='function'
                        })''')
                        if probe['error'] or '記録準備に失敗' in probe['status']:
                            raise RuntimeError('DBFレース生成失敗：'+str(probe))
                        if '再生できます' in probe['status']:
                            record = await page.evaluate('''async () => await window.DFOfficialVSReplay.latest()''')
                            if not isinstance(record, dict):
                                raise RuntimeError('完走記録を読み戻せませんでした。')
                            if entrants:
                                selected = await page.evaluate('''() => window.__dfOfficialSelectedOrder || []''')
                                expected = {x['registrationId']:x['runner']['name'] for x in entrants}
                                if len(selected) != len(entrants) or any(
                                        expected.get(x.get('registrationId')) != x.get('name')
                                        for x in selected):
                                    raise ValueError('登録馬がレースエンジンへ渡されていません')
                                names = [h.get('name') for h in record.get('field',[])]
                                for registered in selected:
                                    if registered['name'] not in names:
                                        raise ValueError('登録馬が完走記録に存在しません: '+registered['name'])
                                stamp_record_owners(record, entrants)
                                record['registrations']=[x['registrationId'] for x in selected]
                                record['horseTokens']=[x['horseToken'] for x in entrants]
                                by_id={x['registrationId']:x for x in entrants}
                                record['horseKeys']=[by_id[x['registrationId']]['horseKey'] for x in selected]
                                record['rankingIds']=[hashlib.sha256(('dbf-ranking-v1|'+by_id[x['registrationId']]['horseKey']).encode()).hexdigest()[:32] for x in selected]
                            return record
                        if probe['startReady'] and not probe['ready']:
                            await page.evaluate('''() => window.__df47Start3D()''')
                        await asyncio.sleep(1)
                    raise TimeoutError('ゲーム内の完走記録作成が時間切れです：'+
                                       str(probe)+' / '+str(errors[:3]))
                finally:
                    await browser.close()
        finally:
            server.shutdown()
            server.server_close()


def stamp_record_owners(record: dict, entrants: list[dict]) -> None:
    """Preserve user-supplied PUBLIC owner display names in genuine finished results.

    Identify horses by the recorder's registration receipt and/or verified
    horse number. Only use unique-name fallback when there are no collisions.
    COM horses never receive an owner. UID and source JSON remain private.
    """
    field = record.get('field', [])
    results = record.get('results', [])
    if not isinstance(field, list) or not isinstance(results, list):
        return
    by_receipt = {entry['registrationId']: entry for entry in entrants}
    names = {}
    for entry in entrants:
        names.setdefault(entry['runner']['name'], []).append(entry)
    field_names = [row.get('name') for row in field if isinstance(row, dict)]
    result_names = [row.get('name') for row in results if isinstance(row, dict)]

    def row_number(row):
        if not isinstance(row, dict):
            return None
        for key in ('no', 'number', 'horseNo', 'horseNumber'):
            value = row.get(key)
            if type(value) is int and 1 <= value <= 18:
                return value
        return None

    by_number = {}
    by_unique_name = {}
    for item in field:
        if not isinstance(item, dict):
            continue
        entry = by_receipt.get(item.get('registrationId'))
        name = item.get('name')
        if entry is None and isinstance(name, str) and field_names.count(name) == 1 and len(names.get(name, [])) == 1:
            entry = names[name][0]
        if not entry or entry['runner']['name'] != name:
            continue
        owner = entry.get('ownerName', '')
        if not owner:
            continue
        item['ownerName'] = owner
        number = row_number(item)
        if number is not None:
            by_number[number] = (name, owner)
        if field_names.count(name) == 1 and result_names.count(name) == 1:
            by_unique_name[name] = owner

    for row in results:
        if not isinstance(row, dict):
            continue
        # Only a verified Firestore registration may supply a public owner.
        row.pop('ownerName', None)
        name, number = row.get('name'), row_number(row)
        found = by_number.get(number)
        if found is not None and found[0] == name:
            row['ownerName'] = found[1]
        elif name in by_unique_name:
            row['ownerName'] = by_unique_name[name]


def validate_record(record: dict, card: dict) -> None:
    if record.get('schema') != RECORD_NAME or record.get('version') != 2 or record.get('status') != 'complete':
        raise ValueError('保存データの形式が違います')
    race = record.get('race', {})
    if (race.get('name') != card['name'] or race.get('venue') != card['venue'] or
            race.get('distance') != card['distance'] or race.get('surface') != '芝'):
        raise ValueError('開催予定のGⅠと記録レースの条件が一致しません')
    field = record.get('field', [])
    frames = record.get('frames', [])
    results = record.get('results', [])
    if not 2 <= len(field) <= 18 or len(results) != len(field) or len(frames) < 2:
        raise ValueError('完走記録に馬・フレーム・結果が不足しています')
    if not 0 < record.get('durationMs', 0) < SLOT_MS-PAPER_MS:
        raise ValueError('レースが10分の開催枠に収まりません')
    if not isinstance(record.get('newspaper', {}).get('entries'), str):
        raise ValueError('競馬新聞が保存されていません')
    for place, row in enumerate(results, 1):
        if row.get('place') != place or not isinstance(row.get('name'), str) or not row['name']:
            raise ValueError('確定した着順が不正です')
        if not isinstance(row.get('timeSeconds'), (float, int)) or row['timeSeconds'] < 0:
            raise ValueError('走破タイムが不正です')


def metadata_for(record: dict, card: dict, slot: int) -> dict:
    ids=record.get('registrations',[])
    aliases=record.get('rankingIds',[])
    if len(ids)!=len(aliases):
        if ids: raise ValueError('出走馬とランキングIDの対応が不足しています')
    ranking_by_receipt=dict(zip(ids,aliases))
    source_field=record.get('field',[])
    def ranking_id(row):
        no=row.get('no')
        if type(no) is int and 1 <= no <= len(source_field):
            h=source_field[no-1]
            if h.get('registrationId') in ranking_by_receipt:
                return 'p_'+ranking_by_receipt[h['registrationId']]
        # COM horses have a permanent public game name as their stable identity.
        # Do not combine a player and a COM even if they share a name.
        if row.get('ownerName'):
            # Fallback for older recorders which omit registrationId from the
            # saved field; keep players and COM in distinct namespaces.
            src='legacy-player|'+row['ownerName']+'|'+row['name']
            return 'p_'+hashlib.sha256(src.encode()).hexdigest()[:32]
        return 'c_'+hashlib.sha256(('com|'+row['name']).encode()).hexdigest()[:32]
    def result_traits(row):
        no=row.get('no')
        if type(no) is not int or not 1 <= no <= len(source_field):
            return {}
        horse=source_field[no-1]
        sex,age=horse.get('sex'),horse.get('age')
        if horse.get('name')!=row.get('name') or sex not in ('牡','牝','セ') or type(age) is not int or not 2<=age<=8:
            return {}
        return {'sex':sex,'age':age}
    return {
        'registrations': record.get('registrations', []),
        'horseTokens': record.get('horseTokens', []),
        'horseKeys': record.get('horseKeys', []),
        'registrationSnapshotMs': record.get('registrationSnapshotMs', 0),
        'slot': slot,
        'intervalMinutes': 20,
        'file': f'races/{slot}.json.gz',
        'raceId': record['raceId'],
        'name': card['name'], 'venue': card['venue'],
        'distance': card['distance'], 'month': card['month'],
        'durationMs': record['durationMs'],
        'firstPrizeYen': card['firstPrizeYen'],
        'results': [{
            'place': row['place'], 'no': row['no'], 'name': row['name'],
            'timeSeconds': row['timeSeconds'], 'margin': row.get('margin', '―'),
            'prizeYen': price_for(row['place'], card),
            'rankingId': ranking_id(row),
            **result_traits(row),
            **({'ownerName': row['ownerName']} if row.get('ownerName') else {})
        } for row in record['results']]
    }


def has_expired(row: dict, at_ms: int) -> bool:
    # Replay expiry is two hours; backfill window remains independently 24 hours.
    interval = int(row.get('intervalMinutes', 10))
    if interval not in (10, 15, 20):
        raise ValueError('記録の開催間隔が不正です')
    completed = row['slot'] * interval * 60_000 + PAPER_MS + row['durationMs']
    return completed + 7_200_000 <= at_ms


def public_registration_summary(entries: list[dict], catalog: dict,
                                records: list[dict], as_of_ms: int,
                                published_at_ms: int | None = None) -> dict:
    """Only publish aggregate counts. Never publish personal IDs or horse stats.

    A recorded upcoming slot already has its final selected entrants; an
    unrecorded slot has only candidates. Both are labelled explicitly.
    """
    next_slot = ((int(time.time() * 1000) if published_at_ms is None else published_at_ms) // SLOT_MS) + 1
    card = cycle_card(next_slot, catalog)
    published = next((row for row in records if row.get('intervalMinutes') == 20
                      and row.get('slot') == next_slot), None)
    if published is not None:
        candidate_count = len(published.get('registrations', []))
        final = True
    else:
        candidate_count = len(registered_horses.choose(entries, card, next_slot, records, {}))
        final = False
    return {
        'version': 1,
        'registeredCount': registered_horses.unique_horse_count(entries),
        'asOfMs': as_of_ms,
        'nextSlot': next_slot,
        'nextCandidateCount': candidate_count,
        'nextFinal': final,
    }


def publish_record(record: dict | None, card: dict | None, slot: int, now_ms: int,
                   registered: list[dict] | None = None,
                   catalog: dict | None = None,
                   registered_at_ms: int | None = None) -> tuple[int, int]:
    manifest_path = ROOT / 'race_playlist.json'
    current = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {'version': 2,'records': []}
    if current.get('version') != 2:
        raise ValueError('旧版のレース一覧は使用できません')
    # V27: never remove unaccounted records before the final successful push.
    records = list(current.get('records', []))
    if record is not None:
        if card is None:
            raise ValueError('レース条件が必要です')
        validate_record(record, card)
        target = ROOT / 'races' / f'{slot}.json.gz'
        target.parent.mkdir(exist_ok=True)
        payload = json.dumps(record, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
        if len(payload) > 45_000_000:
            raise ValueError('保存記録が45MBを超えています')
        with target.open('wb') as f:
            with gzip.GzipFile(fileobj=f, mode='wb', compresslevel=6, mtime=0) as gz:
                gz.write(payload)
        records = [r for r in records if r['slot'] != slot]
        records.append(metadata_for(record, card, slot))
    records.sort(key=lambda x: x['slot'])

    manifest = {'version': 2, 'records': records}
    if current.get('selectionHistory'):
        manifest['selectionHistory'] = current['selectionHistory']
    # Preserve the previous valid snapshot if Firebase is temporarily unreachable.
    snapshot = current.get('registrationSummary')
    if registered is not None and catalog is not None and registered_at_ms is not None:
        try:
            snapshot = public_registration_summary(registered, catalog, records, registered_at_ms)
        except Exception as error:
            print('WARNING: entry count summary unavailable:', repr(error), flush=True)
    if isinstance(snapshot, dict):
        manifest['registrationSummary'] = snapshot
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    keep = {row['file'] for row in records}
    for file in (ROOT/'races').glob('*.json.gz'):
        if file.relative_to(ROOT).as_posix() not in keep:
            file.unlink()
    return len(records), len(list((ROOT/'races').glob('*.json.gz')))


def scheduled_slot(now_ms: int) -> int:
    """For the :08/:23/:38/:53 cron, do not skip a race if GitHub starts late.

    Before the next 20-minute boundary, record the upcoming race. If the runner starts
    after that boundary (up to the next scheduled preparation), record the
    still-current race rather than skipping it for the following slot.
    This never creates two slots in one run.
    """
    current = now_ms // SLOT_MS
    elapsed = now_ms % SLOT_MS
    return current + (1 if elapsed >= 13 * 60_000 else 0)


def pending_record_slots(now_ms: int, catalog: dict, records: list[dict]) -> list[int]:
    """Prioritize the next scheduled race, then backfill the newest missing slot.

    Bound each invocation to two recordings so a long backlog cannot block the
    next 20-minute GitHub Actions run. Only repair slots still within 24 hours.
    A repeated/late workflow is idempotent and will not overwrite valid races.
    """
    primary = scheduled_slot(now_ms)
    from replay_history import load_history
    valid = {row['slot'] for row in records
             if row.get('intervalMinutes') == 20 and (ROOT / row['file']).is_file()}
    valid.update(row['slot'] for row in load_history(ROOT, now_ms) if row.get('intervalMinutes') == 20)
    anchor = int(datetime.fromisoformat(catalog['cycleStartsAt']).timestamp()*1000)//SLOT_MS
    old_ends = [r['slot']*15*60_000+15*60_000 for r in records if r.get('intervalMinutes')==15]
    earliest = max(anchor, (now_ms-DAY_MS+SLOT_MS-1)//SLOT_MS, (max(old_ends)+SLOT_MS-1)//SLOT_MS if old_ends else 0)
    current = now_ms//SLOT_MS
    pending = []
    if primary not in valid:
        pending.append(primary)
    # The current slot must not be treated as a missed slot if it is the primary.
    for slot in range(current, earliest-1, -1):
        if len(pending)>=2:
            break
        if slot!=primary and slot not in valid:
            pending.append(slot)
    return pending


RESTRICTED_COM_RACES={'ジャパンカップ','宝塚記念','有馬記念','日本ダービー','天皇賞（春）','天皇賞（秋）'}


def blocked_com_names(card,existing,careers,cutoff,slot):
    from weekly_awards import read_history,make_id
    if card['name'] not in RESTRICTED_COM_RACES:return []
    state={}
    for doc in careers:
        f=doc['fields']; identity=doc['name'].rsplit('/',1)[-1]
        state[identity]=[f['horseName']['stringValue'],int(f.get('lastSlot',{}).get('integerValue','0')) * int(f.get('lastSlotInterval',{}).get('integerValue','15')) // 20,
                         int(f.get('count',{}).get('integerValue','0')),
                         {r['raceName'] for r in read_history(f.get('cycleRaceResults'))}]
    # Include recorded but not yet credited races (including upcoming slots).
    # For historical backfill, conservatively retain pending names across boundaries.
    backfill=any(m.get("intervalMinutes")==20 and m["slot"]>slot for m in existing)
    for meta in sorted(existing,key=lambda r:r['slot']):
        if meta.get('intervalMinutes')!=20 or meta['slot']<cutoff:continue
        for row in meta.get('results',[]):
            identity=make_id(row)
            if not identity.startswith('c_'):continue
            item=state.setdefault(identity,[row['name'],0,0,set()])
            if meta['slot']<=item[1]:continue
            item[3].add(meta['name'])
            item[2]+=1
            if item[2]==10 and not backfill:
                item[2]=0;item[3].clear()
    return sorted({item[0] for item in state.values() if card['name'] in item[3]})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--slot', type=int, help='test/manual exact epoch 20-minute slot')
    parser.add_argument('--record-file', type=Path, help='test-only: use genuine saved record JSON instead of Chromium')
    args = parser.parse_args()
    now_ms = int(time.time()*1000)
    catalog = load_catalog()
    if args.slot is not None:
        slots = [args.slot]
    else:
        manifest = json.loads((ROOT/'race_playlist.json').read_text(encoding='utf-8'))
        if manifest.get('version') != 2:
            raise ValueError('開催記録一覧の版が不正です')
        slots = pending_record_slots(now_ms, catalog, manifest['records'])
    # Reuse the existing one-time server-side Firestore read; never expose entries.
    # A missing secret / failed read is "unknown", not falsely "zero registered".
    registered = None
    registered_at_ms = None
    if os.getenv('FIREBASE_SERVICE_ACCOUNT_JSON', '').strip():
        try:
            registered = registered_horses.load(slots=slots+[int(now_ms//SLOT_MS)+1])
            from horse_appearance_ledger import load_counts
            usage_counts = load_counts()
            for entry in registered:
                entry['appearances'] = usage_counts.get(entry['horseKey'], 0)
            registered_at_ms = int(time.time() * 1000)
            print('Official VS registered horses loaded:',len(registered),flush=True)
        except Exception as error:
            # Never run registered horses without a trustworthy lifetime usage count.
            registered = None
            # Never stop the established race because the registration DB is down.
            print('WARNING: registration database unavailable, COM-only race continues:',
                  repr(error),flush=True)
    else:
        print('VS registration: secret missing; aggregate count unavailable.',flush=True)
    from weekly_awards import initialize_v21_reset,reset_cutoff,active_com_careers
    secret=os.getenv('FIREBASE_SERVICE_ACCOUNT_JSON','').strip()
    if not secret:raise RuntimeError('V21 COM restriction requires Firebase credentials')
    token=registered_horses._access_token(secret)
    initialize_v21_reset(token,json.loads((ROOT/'race_playlist.json').read_text(encoding='utf-8'))['records'])
    cutoff=reset_cutoff(token)
    if not slots:
        print('Current race already recorded; checking replay retention.', flush=True)
        print('Remaining records:', publish_record(None,None,scheduled_slot(now_ms),now_ms,
              registered,catalog,registered_at_ms), flush=True)
        return
    print('Recording slots (scheduled, missing):', slots, flush=True)
    for i,slot in enumerate(slots):
        card = cycle_card(slot, catalog)
        print('G1 slot:', datetime.fromtimestamp(slot*SLOT_MS/1000,timezone.utc).isoformat(), card['name'], flush=True)
        try:
            existing = json.loads((ROOT/'race_playlist.json').read_text(encoding='utf-8'))['records']
            import horse_appearance_ledger
            usage=horse_appearance_ledger.load_usage() if registered else {}
            entrants = registered_horses.choose(registered or [],card,slot,existing,usage)
            print('Registered entrants for',card['name'],':',len(entrants),flush=True)
            blocked=(blocked_com_names(card,existing,active_com_careers(token),cutoff,slot)
                     if card['name'] in RESTRICTED_COM_RACES else [])
            if args.record_file:
                record = json.loads(args.record_file.read_text(encoding='utf-8'))
            else:
                try:
                    record = await record_in_browser(card,entrants,blocked)
                except Exception:
                    if not entrants:
                        raise
                    # A new registered horse must never stop the established
                    # COM-only 20-minute event. Keep the original race running.
                    import traceback
                    traceback.print_exc()
                    print('WARNING: registered roster failed; retrying established COM field.',flush=True)
                    record = await record_in_browser(card,[],blocked)
            if record.get('registrations') and registered_at_ms is not None:
                record['registrationSnapshotMs'] = registered_at_ms
            print('Recording finished:',record.get('durationMs'),'ms',len(record.get('results',[])),'horses', flush=True)
            print('Remaining records:',publish_record(record,card,slot,now_ms,
                  registered,catalog,registered_at_ms), flush=True)
        except Exception:
            if i==0 or args.slot is not None:
                raise
            # A failed historical backfill must not suppress publication of the
            # successfully recorded upcoming race. Expose the full failure in logs.
            import traceback
            traceback.print_exc()
            print('Warning: missed slot will be retried by a later run:',slot,flush=True)


if __name__=='__main__':
    asyncio.run(main())
