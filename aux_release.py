"""Private GCS derived histories: immutable object + one atomic pointer.

Drive remains the source of truth. The pointer never changes model coefficients.
"""
import hashlib
import datetime as dt
import io
import json
import re
import tempfile
import sqlite3
from contextlib import closing
import zipfile
from pathlib import Path
from functools import lru_cache
from urllib.parse import quote
from threading import RLock

import drive_db_store as store
from aux_history import cutoff, require
from annual_policy import previous_day

POINTER = 'private171/history/current-2026.json'
NAMES = ('aux171.sqlite', 'history.sqlite')
LOCK = RLock()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pointer(session, bucket):
    response = session.get(store._bucket_object(bucket, POINTER), timeout=30)
    if response.status_code == 404:
        return None, 0
    response.raise_for_status()
    generation = response.json()['generation']
    r = session.get(store._bucket_object(bucket, POINTER),
                    params={'alt':'media','generation':generation}, timeout=30)
    r.raise_for_status()
    p = r.json()
    require(p['schema']==1 and p['year']==2026 and re.fullmatch(r'[a-f0-9]{64}',p['sha256']), '履歴ポインタ不正')
    return p, generation


def read_blob(session,bucket,p):
    response=session.get(store._bucket_object(bucket,f"private171/history/{p['sha256']}.zip"),params={'alt':'media'},timeout=120)
    response.raise_for_status(); data=response.content
    require(digest(data)==p['sha256'],'履歴ハッシュ不一致')
    return data


def extract(data, folder, p):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        require(sorted(z.namelist())==sorted(NAMES),'履歴ZIP内容不正')
        for name in NAMES:
            (folder/name).write_bytes(z.read(name))
    require(cutoff(folder/NAMES[0],'history')==p['through'] and cutoff(folder/NAMES[1],'past')==p['through'],'履歴基準日不一致')
    return folder


def check_pins(p, seed171, seed12):
    require(p['seed171']==seed171 and p['seed12']==seed12,'年次モデル・履歴の対応不一致')


@lru_cache(maxsize=2)
def _cached_folder(bucket, sha, through, seed171, seed12):
    p=dict(sha256=sha,through=through,seed171=seed171,seed12=seed12)
    with store._session() as session:
        return extract(read_blob(session,bucket,p), Path(tempfile.mkdtemp(prefix='jra-aux-')),p)


def current_folder(seed171, seed12):
    bucket=store.setting('ODDS_STAGING_BUCKET')
    require(bucket,'履歴保管先未設定')
    with store._session() as session:
        p,_=pointer(session,bucket)
    require(p is not None,'自動更新履歴未初期化')
    check_pins(p,seed171,seed12)
    return _cached_folder(bucket,p['sha256'],p['through'],seed171,seed12)


def publish(session,bucket,folder,through,generation,seed171,seed12):
    # The CAS is the only mutable object. On any error, readers retain the
    # previous complete pair; a staged but unreferenced ZIP is harmless.
    require(cutoff(folder/NAMES[0],'history')==through and cutoff(folder/NAMES[1],'past')==through,'両履歴未完了')
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
        for name in NAMES: z.write(folder/name,name)
    data=buf.getvalue(); sha=digest(data); name=f'private171/history/{sha}.zip'
    response=session.post(f'https://storage.googleapis.com/upload/storage/v1/b/{quote(bucket,safe="")}/o',params={'uploadType':'media','name':name,'ifGenerationMatch':0},data=data,headers={'Content-Type':'application/zip'},timeout=180)
    if response.status_code!=412: response.raise_for_status()
    p=dict(schema=1,year=2026,through=through,sha256=sha,seed171=seed171,seed12=seed12)
    require(read_blob(session,bucket,p)==data,'GCS書込み後照合失敗')
    response=store._bucket_put(session,bucket,POINTER,p,ifGenerationMatch=generation)
    response.raise_for_status()
    return p


def require_fresh(folder, race_date, base_through=None):
    # The legacy pointer year denotes the frozen 2026 seed, not the history end year.
    # Planned holidays and year-end gaps are handled by the shared calendar.
    day=dt.date.fromisoformat(str(race_date)); prev=previous_day(day)
    for name,table in zip(NAMES,('history','past')):
        with closing(sqlite3.connect((folder/name).resolve().as_uri()+"?mode=ro",uri=True)) as db:
            through=db.execute(f"select max(date) from {table}").fetchone()[0]
        require(through and prev.isoformat()<=through<day.isoformat(), '直前開催日の補助履歴未更新')
        if day.year == 2027 and base_through is not None:
            require(str(base_through)==through, '基礎指数と補助履歴の基準日不一致')
