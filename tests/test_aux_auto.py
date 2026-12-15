"""Offline safety tests; no Drive/GCS/public requests."""
import datetime as dt
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from bs4 import BeautifulSoup
import requests
sys.modules.setdefault('streamlit',SimpleNamespace(secrets={}))
import aux_history as h
import aux_release as r
import race_services as races
import refresh_aux as refresh


class TestAux(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.folder=Path(self.tmp.name)
        self.a=self.folder/'aux171.sqlite'; self.b=self.folder/'history.sqlite'
        with sqlite3.connect(self.a) as c:
            c.execute('create table history(date text)'); c.execute("insert into history values('2026-12-13')")
        with sqlite3.connect(self.b) as c:
            c.execute('create table past(horse_id,date,opp,f,advance,late,cls,distance,venue,going,lp,top3,gap,surprise,unique(horse_id,date))')
            c.execute("insert into past values('old','2026-12-13',0,.5,0,0,1,1200,'中山','良',0,0,0,0)")
        self.card=dict(netkeiba_race_id='202606050501',race_date='2026-12-19',course='中山',target_distance=1200,race_title='1勝クラス',race_info=[],entries=[])
        self.detail=dict(race_id=self.card['netkeiba_race_id'],race_date=self.card['race_date'],venue='中山',distance=1200,going='良',source='netkeiba 確定全馬結果',runners=[])
        for i in range(1,5):
            e={'馬番':i,'馬名':f'馬{i}','馬ID':f'202310000{i}','jockey_id':f'0000{i}','age':3,'active':True,'weight':57.0,'騎手':f'騎手{i}'}
            self.card['entries'].append(e)
            self.detail['runners'].append(dict(horse_no=i,horse_id=e['馬ID'],horse_name=e['馬名'],jockey_id=e['jockey_id'],started=True,finish=i if i<4 else None,seconds=72+i/10 if i<4 else None,weight=57.0))
        self.summary=dict(race_id=self.detail['race_id'],race_date=self.detail['race_date'],top3=[1,2,3],trio_payout_100yen=1000)
        self.extra=dict(self.detail,**{k:self.summary[k] for k in ('top3','trio_payout_100yen')},runners=[dict(x,final_popularity=x['horse_no'],final_odds=2.0*x['horse_no'],last3f=36.0 if x['finish'] else None,passing='1-1' if x['finish'] else None) for x in self.detail['runners']]); self.extra['source']='netkeiba 確定個別成績'
    def tearDown(self): self.tmp.cleanup()
    def append(self): return h.append12(self.b,self.card,self.detail,self.summary,self.extra)
    def count(self):
        with sqlite3.connect(self.b) as c: return c.execute('select count(*) from past').fetchone()[0]
    def test_append_dnf_and_old(self):
        self.assertEqual(self.append(),4);self.assertEqual(self.count(),5)
        with sqlite3.connect(self.b) as c:
            self.assertEqual(c.execute("select f,gap,advance,late from past where horse_id='馬4_2023'").fetchone(),(None,None,None,None));self.assertEqual(c.execute("select f from past where horse_id='old'").fetchone(),(.5,))
    def test_duplicate_rollback(self):
        self.append()
        with self.assertRaises(sqlite3.IntegrityError):self.append()
        self.assertEqual(self.count(),5)
    def test_missing_final_data(self):
        self.extra['runners'][0]['last3f']=None
        with self.assertRaises(ValueError):self.append()
        self.assertEqual(self.count(),1)
    def test_duplicate_popularity(self):
        self.extra['runners'][1]['final_popularity']=1
        with self.assertRaises(ValueError):self.append()
        self.assertEqual(self.count(),1)
    def test_clock_conflict(self):
        self.extra['runners'][0]['seconds']+=1
        with self.assertRaises(ValueError):self.append()
        self.assertEqual(self.count(),1)
    def test_missing_race_runner(self):
        self.extra['runners'].pop()
        with self.assertRaises(ValueError):self.append()
    def test_parser(self):
        cols=('着順','馬番','馬名','斤量','タイム','騎手','人気','単勝オッズ','後3F','コーナー通過順')
        html='<table id="All_Result_Table"><tr>'+''.join(f'<th>{k}</th>' for k in cols)+'</tr>'
        for e in self.card['entries']:
            i=e['馬番']; vals=[str(i) if i<4 else '中止',i,f'<a href="/horse/{e["馬ID"]}/">{e["馬名"]}</a>',57,f'1:12.{i}' if i<4 else '',f'<a href="/jockey/{e["jockey_id"]}/">{e["騎手"]}</a>',i,2*i,'36.0' if i<4 else '', '1-1' if i<4 else '']
            html+='<tr>'+''.join(f'<td>{k}</td>' for k in vals)+'</tr>'
        html+='</table>'; soup=BeautifulSoup(html,'html.parser'); rows=races.result_parse_stage12_details(soup,self.card,[1,2,3]);self.assertEqual(rows[0]['last3f'],36);self.assertIsNone(rows[3]['last3f'])
        with self.assertRaises(ValueError):races.result_parse_stage12_details(BeautifulSoup(html.replace('後3F','不明'),'html.parser'),self.card,[1,2,3])
    def test_dates_no_missing_weekend(self):
        with patch.object(refresh.store,'read_records',return_value={}):
            self.assertEqual(refresh.dates_to_process('2026-12-13','2026-12-20'),[dt.date(2026,12,19),dt.date(2026,12,20)])
    def test_missing_whole_race_day_fails_closed(self):
        r.require_fresh(self.folder,'2026-12-19')
        with self.assertRaises(ValueError):r.require_fresh(self.folder,'2026-12-20')
    def test_hash_mismatch(self):
        class Response:
            content=b'wrong'
            def raise_for_status(self): pass
        with self.assertRaises(ValueError):r.read_blob(SimpleNamespace(get=lambda *a,**k:Response()),'b',{'sha256':'0'*64})
    def test_pins(self):
        with self.assertRaises(ValueError):r.check_pins({'seed171':'a','seed12':'b'},'a','c')
    def test_no_publish_if_dates_differ(self):
        with sqlite3.connect(self.b) as c:c.execute("update past set date='2026-12-12'")
        with self.assertRaises(ValueError):r.publish(None,'b',self.folder,'2026-12-13',0,'a','b')
    def test_publish_readback_failure_no_pointer_write(self):
        response=SimpleNamespace(status_code=200,raise_for_status=lambda:None)
        with patch.object(r,'read_blob',return_value=b'bad'),patch.object(r.store,'_bucket_put') as put:
            with self.assertRaises(ValueError):r.publish(SimpleNamespace(post=lambda *a,**k:response),'b',self.folder,'2026-12-13',1,'a','b')
            put.assert_not_called()
    def test_cas_failure_does_not_retry_unconditionally(self):
        state={};response=SimpleNamespace(status_code=200,raise_for_status=lambda:None)
        def post(*a,**kw):state['data']=kw['data'];return response
        def conflict(*a,**kw):
            self.assertEqual(kw['ifGenerationMatch'],'7');raise requests.HTTPError('412')
        with patch.object(r,'read_blob',side_effect=lambda *a:state['data']),patch.object(r.store,'_bucket_put',side_effect=conflict) as put:
            with self.assertRaises(requests.HTTPError):r.publish(SimpleNamespace(post=post),'b',self.folder,'2026-12-13','7','a','b')
            self.assertEqual(put.call_count,1)

if __name__=='__main__':unittest.main()
