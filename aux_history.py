"""Append-only 2026 auxiliary history builder. No training or production writes."""
import math
import sqlite3
import re
from contextlib import closing
from pathlib import Path
from collections import Counter
from statistics import mean

import numpy as np
import pandas as pd

from stage12 import level


def require(condition, message):
    if not condition:
        raise ValueError(message)


def cutoff(path, table):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        require(db.execute('pragma quick_check').fetchone()[0] == 'ok', 'DB破損')
        return db.execute(f'select max(date) from {table}').fetchone()[0]


def verify(card, detail, summary, extra=None):
    rid, day = str(card['netkeiba_race_id']), str(card['race_date'])
    require(detail['race_id'] == rid and detail['race_date'] == day and
            detail['venue'] == card['course'] and detail['distance'] == card['target_distance'] and
            detail['source'] == 'netkeiba 確定全馬結果', f'確定結果条件不一致 {rid}')
    require(str(summary['race_id']) == rid and str(summary['race_date']) == day, '払戻ID不一致')
    entries = {e['馬番']: e for e in card['entries']}
    result = {h['horse_no']: h for h in detail['runners']}
    require(len(entries) == len(card['entries']) and len(result) == len(detail['runners']) and
            set(entries) == set(result), f'全馬不一致 {rid}')
    active = {no: h for no,h in result.items() if h['started']}
    require(len(active) >= 4, '出走頭数不足')
    for no,h in result.items():
        e = entries[no]
        require((h['horse_id'],h['horse_name'],h['jockey_id'],h['started']) ==
                (e['馬ID'],e['馬名'],e['jockey_id'],e['active']), f'馬・騎手不一致 {rid}/{no}')
        if h['started']:
            require(h['weight'] == e['weight'] and re.fullmatch(r'\d{5}', str(h['jockey_id'])) and
                    int(h['horse_id'][:4])+e['age']==int(day[:4]), '斤量・馬齢・騎手ID不一致')
            if h['finish'] is not None:
                require(45 <= h['seconds'] <= 300, '走破時計不正')
            else:
                require(h['seconds'] is None, '中止馬時計不正')
    top = {n for n,h in active.items() if h['finish'] in (1,2,3)}
    require(len(top)==3 and top==set(summary['top3']) and
            sorted(h['finish'] for h in active.values() if h['finish'] is not None)==
            list(range(1,1+sum(h['finish'] is not None for h in active.values()))), '確定着順不一致')
    if extra is None:
        return active
    require(extra.get('source') in ('netkeiba 確定個別成績','検証済み個別成績（オフライン）'), '個別成績出典未確認')
    for k in ('race_id','race_date','venue','distance','going'):
        require(extra[k]==detail[k], f'個別成績条件不一致 {rid}/{k}')
    require(extra['top3']==summary['top3'] and extra['trio_payout_100yen']==summary['trio_payout_100yen'], '払戻不一致')
    x={h['horse_no']:h for h in extra['runners']}
    require(len(x)==len(extra['runners']) and set(x)==set(result),'個別成績全馬不一致')
    for no,h in result.items():
        require(all(x[no].get(k)==h.get(k) for k in ('horse_id','horse_name','jockey_id','started','finish','seconds','weight')),f'個別成績不一致 {rid}/{no}')
    n=len(active)
    require(sorted(x[i]['final_popularity'] for i in active)==list(range(1,n+1)), '人気欠損・重複')
    ordered=sorted((x[i]['final_popularity'], x[i]['final_odds']) for i in active)
    require(all(math.isfinite(o) and o>0 for _,o in ordered) and
            all(a[1]<=b[1] for a,b in zip(ordered,ordered[1:])), '単勝オッズ不整合')
    for i in active:
        h=x[i]; p=h.get('passing'); kick=h.get('last3f')
        require(not p or (re.fullmatch(r'\d{1,2}(?:-\d{1,2}){1,3}',p) and all(1<=int(j)<=n for j in p.split('-'))), '個別通過順位不正')
        require(h['finish'] is None or (p and kick is not None and math.isfinite(kick)), '完走馬個別成績不足')
        require(kick is None or (math.isfinite(kick) and kick>0), '上がり3F不正')
    return {i:x[i] for i in active}


def append12(path, card, detail, summary, extra):
    active=verify(card,detail,summary,extra); n=len(active); day=detail['race_date']
    cls=level(' '.join([card['race_title'],*card['race_info']]))
    require(math.isfinite(cls),'クラス不明')
    winner=next(h['seconds'] for h in active.values() if h['finish']==1)
    with closing(sqlite3.connect(path)) as db, db:
        keys={i:h['horse_name']+'_'+h['horse_id'][:4] for i,h in active.items()}
        require(len(set(keys.values()))==n,'馬キー重複')
        strengths={}
        for i,key in keys.items():
            v=[r[0] for r in db.execute("select f from past where horse_id=? and date<? and date>=date(?,'-730 days') order by date desc limit 10",(key,day,day)) if r[0] is not None]
            strengths[i]=(sum(v)+1.5)/(len(v)+3)
        kicks={i:h['last3f'] for i,h in active.items() if h.get('last3f') is not None and 29<=h['last3f']<=55}
        # pandas rank(ascending=False,pct=True), average ties, exactly training formula.
        late=pd.Series(kicks,dtype=float).rank(ascending=False,pct=True).to_dict() if len(kicks)>=n*.8 else {}
        for i,h in active.items():
            f=(n-h['finish'])/(n-1) if h['finish'] is not None else None
            p=h.get('passing'); advance=(int(p.split('-')[-1])-h['finish'])/(n-1) if p and h['finish'] is not None else None
            gap=min(6,max(0,h['seconds']-winner))*1000/detail['distance'] if h['seconds'] is not None else None
            pop=h['final_popularity']; surprise=f-(n-pop)/(n-1) if f is not None else None
            vals=(keys[i],day,(sum(strengths.values())-strengths[i])/(n-1),f,advance,late.get(i),cls,detail['distance'],detail['venue'],detail['going'],-math.log(pop),int(i in summary['top3']),gap,surprise)
            db.execute('insert into past values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',vals)
    return n


def append171(path, card, detail, summary, score_fn, engine):
    active=verify(card,detail,summary); card=dict(card,target_going=detail['going'])
    inputs=[]; _,through=score_fn(card,{},inputs171=inputs)
    require(str(through)<detail['race_date'],'未来履歴混入')
    require({r['horse_no'] for r in inputs}==set(active),'採点出走馬不一致')
    x=pd.DataFrame(inputs)[engine.features].to_numpy(float); x[:,20:]=0
    probabilities=engine.expit(engine.predict(x,engine.ASSET['horse_model']))
    require(np.isfinite(probabilities).all(),'171補助残差不正')
    with closing(sqlite3.connect(path)) as db,db:
        for item,p in zip(inputs,probabilities):
            no=item['horse_no']; h=active[no]; top=int(no in summary['top3'])
            vals=(detail['race_date'],detail['race_id'],no,h['horse_name']+'_'+h['horse_id'][:4],h['finish'],'J:'+h['jockey_id'],detail['venue'],detail['distance'],detail['going'],top,float(top-p))
            db.execute('insert into history values(?,?,?,?,?,?,?,?,?,?,?)',vals)
            db.execute('delete from pending where race_id=? and horse_no=?',(detail['race_id'],no))
    return len(active)
