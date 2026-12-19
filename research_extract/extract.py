#!/usr/bin/env python3
"""Research-only official PDF staging. Never writes to pdf/, indexes/, Drive or production DB."""
import csv, gzip, hashlib, io, json, os, re, tempfile, unicodedata
from collections import Counter
from pathlib import Path
import fitz
from source_format import parse_index, sha
from parse_candidates import parse_file

VERSION='v1-20261219'
PREFIX='extract/'+VERSION
COUNTS={2016:288,2017:288,2018:288,2019:288,2020:287,2021:288,2022:288,2023:288,2024:288,2025:288,2026:279}
RACE_COLS=['race_id','date','venue','distance','surface','going','race_class_candidate','declared_field','extracted_runner_rows','unique_horse_numbers','trio_labeled_rows_raw','pdf','page','pdf_column','sha256','status']
RUNNER_COLS=['race_id','date','venue','horse_no','horse_name','sex','age','weight_candidate','jockey_name_candidate','clock_raw','seconds_candidate','win_odds_candidate','pdf_row_order','popularity_glyph_raw','pdf','page','pdf_column','row_y','sha256','status']
REVIEW_COLS=['year','pdf','sha256','source_object','reason','race_candidates','runner_candidates','ocr_pages']
def jbytes(obj):return (json.dumps(obj,ensure_ascii=True,sort_keys=True,separators=(',',':'))+'\n').encode()
def digest(data):return hashlib.sha256(data).hexdigest()
def zipjson(obj):return gzip.compress(jbytes(obj),mtime=0)
def raw_pages(pdf):
    result=[]
    with fitz.open(pdf) as doc:
        for i,p in enumerate(doc,1):
            spans=[]
            for b in p.get_text('dict',flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']:
                for line in b.get('lines',[]):
                    for s in line['spans']:
                        spans.append({k:s[k] for k in ('text','font','bbox','origin','size','flags') if k in s})
            text=p.get_text()
            # Not a correctness claim. Unreadable or empty pages are sent to review.
            japanese=sum('\u3040'<=ch<='\u30ff' or '\u4e00'<=ch<='\u9fff' for ch in text)
            suspicious=sum(ch=='\ufffd' or (unicodedata.category(ch)=='Cc' and ch not in '\n\r\t') for ch in text)
            ocr=not text.strip() or japanese<50 or suspicious>max(20,len(text)*.15)
            result.append({'page':i,'size':[p.rect.width,p.rect.height],'text':text,'spans':spans,'ocr_candidate':ocr})
    return result

def extract_document(pdf, expected_sha, source_object):
    if sha(pdf)!=expected_sha:raise ValueError('input sha256 mismatch')
    with pdf.open('rb') as f:
        if f.read(5)!=b'%PDF-':raise ValueError('not PDF')
    year=int(pdf.name[:4]); pages=raw_pages(pdf)
    if not pages:raise ValueError('PDF has no pages')
    reasons=[];races=[];runners=[]
    try:races,runners=parse_file(pdf,expected_sha)
    except Exception as exc:reasons.append('parser_review: '+str(exc)[:400])
    rid=[r['race_id'] for r in races]
    if len(rid)!=12 or len(set(rid))!=12:reasons.append(f'race_count_or_identity_review:{len(rid)}/12')
    if any(r['status']=='FIELD_MISMATCH' for r in races):reasons.append('runner_count_mismatch')
    runner_keys=[(r['race_id'],r['horse_no']) for r in runners]
    if len(runner_keys)!=len(set(runner_keys)):reasons.append('duplicate_runner_key')
    # Raw row ordering and monetary/glyph candidates are not official rank/payout.
    missing=Counter()
    for r in runners:
        for field in ('horse_name','sex','age','weight_candidate','jockey_name_candidate','clock_raw','win_odds_candidate'):
            if r.get(field) in (None,''):missing[field]+=1
    if missing:reasons.append('missing_candidate_fields')
    ocr_pages=[p['page'] for p in pages if p['ocr_candidate']]
    if not races:ocr_pages=sorted(set(ocr_pages)|set(p['page'] for p in pages))
    if ocr_pages:reasons.append('ocr_or_glyph_review')
    # No automatic verification of finish, IDs, popularities, combinations or payouts.
    reasons.append('official_finish_id_market_payout_reconciliation_required')
    row={'version':VERSION,'year':year,'pdf':pdf.name,'sha256':expected_sha,
         'source_object':source_object,'pages':len(pages),'ocr_pages':ocr_pages,
         'status':'REVIEW_REQUIRED','approved':0,'reasons':sorted(set(reasons)),
         'missing_candidate_fields':dict(missing),'races':races,'runners':runners}
    return row,pages

def expected_inventory(bucket):
    expected=[]
    for y,n in COUNTS.items():
        objects=list(bucket.list_blobs(prefix=f'indexes/{y}/'))
        choices=[]
        for b in objects:
            m=re.fullmatch(rf'indexes/{y}/([0-9a-f]{{64}})\.html',b.name)
            if not m:continue
            raw=b.download_as_bytes(if_generation_match=b.generation)
            if digest(raw)!=m[1]:raise RuntimeError('index SHA mismatch '+b.name)
            rows=parse_index(y,raw.decode('ascii',errors='replace'))
            if len(rows)==n:choices.append({x[4].rsplit('/',1)[-1]:x[4] for x in rows})
        if not choices or any(x!=choices[0] for x in choices):raise RuntimeError('annual index mismatch '+str(y))
        want=choices[0]
        actual={b.name.rsplit('/',1)[-1]:b for b in bucket.list_blobs(prefix=f'pdf/{y}/') if b.name.endswith('.pdf')}
        if set(want)!=set(actual) or len(actual)!=n:raise RuntimeError(f'PDF inventory mismatch {y}: expected={n} actual={len(actual)}')
        for name in sorted(want):
            b=actual[name]; meta=b.metadata or {}
            if not meta:b.reload(if_generation_match=b.generation);meta=b.metadata or {}
            h=meta.get('sha256','')
            if not re.fullmatch(r'[0-9a-f]{64}',h) or meta.get('source')!=want[name] or b.name!=f'pdf/{y}/{name}':raise RuntimeError('source metadata mismatch '+b.name)
            expected.append((y,name,b,h))
        print('EXTRACT_INVENTORY_OK',y,n,flush=True)
    if len(expected)!=3158:raise RuntimeError('total inventory mismatch')
    return expected

def upload_immutable(bucket,key,data,ctype='application/json',metadata=None):
    from google.api_core.exceptions import PreconditionFailed
    if not key.startswith(PREFIX+'/'):raise RuntimeError('invalid output path')
    b=bucket.blob(key); b.metadata={'payload_sha256':digest(data),**(metadata or {})}
    try:b.upload_from_string(data,content_type=ctype,if_generation_match=0)
    except PreconditionFailed:
        if b.download_as_bytes()!=data:raise RuntimeError('immutable output differs '+key)
    return b

def checked_result(bucket,key,sha256,source_object,known):
    if key not in known:return None
    blob=known[key]; data=blob.download_as_bytes(if_generation_match=blob.generation)
    if (blob.metadata or {}).get('payload_sha256')!=digest(data):raise RuntimeError('checkpoint checksum mismatch '+key)
    obj=json.loads(gzip.decompress(data))
    if obj.get('version')!=VERSION or obj.get('sha256')!=sha256 or obj.get('source_object')!=source_object or obj.get('approved')!=0:raise RuntimeError('checkpoint data mismatch '+key)
    return obj

def main():
    from google.cloud import storage
    bucket=storage.Client().bucket(os.environ['RESEARCH_BUCKET'])
    if bucket.name!='sublime-bongo-510509-n4-research-pdf':raise RuntimeError('research bucket only')
    expected=expected_inventory(bucket);known={b.name:b for b in bucket.list_blobs(prefix=PREFIX+'/')}
    print('EXTRACT_INVENTORY_COMPLETE',len(expected),flush=True)
    counts=Counter();per_year={};race_ids=set();runner_ids=set();duplicate_races=0;duplicate_runners=0
    with tempfile.TemporaryDirectory() as wd:
        root=Path(wd)
        with gzip.open(root/'races.csv.gz','wt',encoding='utf-8-sig',newline='') as rf,gzip.open(root/'runners.csv.gz','wt',encoding='utf-8-sig',newline='') as hf,gzip.open(root/'review.csv.gz','wt',encoding='utf-8-sig',newline='') as qf:
            rw=csv.DictWriter(rf,fieldnames=RACE_COLS);rw.writeheader()
            hw=csv.DictWriter(hf,fieldnames=RUNNER_COLS);hw.writeheader()
            qw=csv.DictWriter(qf,fieldnames=REVIEW_COLS);qw.writeheader()
            for i,(year,name,blob,h) in enumerate(expected,1):
                base=f'{PREFIX}/documents/{year}/{name}/{h}'
                key=base+'/candidates.json.gz'; rawkey=base+'/raw_pages.json.gz'
                row=checked_result(bucket,key,h,blob.name,known)
                if row is not None and rawkey not in known:raise RuntimeError('missing raw evidence '+rawkey)
                if row is None:
                    pdf=root/name;blob.download_to_filename(str(pdf),if_generation_match=blob.generation)
                    row,pages=extract_document(pdf,h,blob.name)
                    if int((blob.metadata or {}).get('pages','0'))!=row['pages']:raise RuntimeError('page count mismatch '+blob.name)
                    upload_immutable(bucket,rawkey,zipjson(pages),'application/gzip',{'source_sha256':h})
                    upload_immutable(bucket,key,zipjson(row),'application/gzip',{'source_sha256':h})
                    pdf.unlink()
                    print('EXTRACT',i,year,name,len(row['races']),len(row['runners']),len(row['ocr_pages']),flush=True)
                else:print('EXTRACT_RESUME',i,year,name,flush=True)
                rw.writerows(row['races']);hw.writerows(row['runners'])
                qw.writerow({'year':year,'pdf':name,'sha256':h,'source_object':blob.name,'reason':';'.join(row['reasons']),'race_candidates':len(row['races']),'runner_candidates':len(row['runners']),'ocr_pages':','.join(map(str,row['ocr_pages']))})
                y=per_year.setdefault(year,Counter())
                for target in (y,counts):
                    target.update({'pdfs':1,'pages':row['pages'],'race_candidates':len(row['races']),'runner_candidates':len(row['runners']),'pdfs_zero_races':int(not row['races']),'pdfs_incomplete_races':int(len({r['race_id'] for r in row['races']})!=12),'races_field_mismatch':sum(r['status']=='FIELD_MISMATCH' for r in row['races']),'ocr_candidate_docs':int(bool(row['ocr_pages']))})
                    for f,n in row['missing_candidate_fields'].items():target['missing_'+f]+=n
                for r in row['races']:
                    k=r['race_id'];duplicate_races+=k in race_ids;race_ids.add(k)
                for r in row['runners']:
                    k=(r['race_id'],r['horse_no']);duplicate_runners+=k in runner_ids;runner_ids.add(k)
        # deterministic gzip: re-encode without filename/timestamp for idempotent output.
        for name in ('races.csv.gz','runners.csv.gz','review.csv.gz'):
            raw=gzip.decompress((root/name).read_bytes())
            upload_immutable(bucket,PREFIX+'/summary/'+name,gzip.compress(raw,mtime=0),'application/gzip')
    report={'version':VERSION,'source_inventory':3158,'totals':dict(counts),'years':{str(k):dict(v) for k,v in per_year.items()},'unique_races':len(race_ids),'unique_runner_keys':len(runner_ids),'duplicate_races':duplicate_races,'duplicate_runners':duplicate_runners,'approved_runners':0,'approved_payouts':0,'stage13_gate':'BLOCKED','production_changed':False}
    upload_immutable(bucket,PREFIX+'/summary/quality.json',jbytes(report))
    for y,v in per_year.items():print('EXTRACT_YEAR_COMPLETE',y,json.dumps(dict(v),ensure_ascii=True,sort_keys=True),flush=True)
    print('RESEARCH_EXTRACT_COMPLETE',json.dumps(report,ensure_ascii=True,sort_keys=True),flush=True)
if __name__=='__main__':main()
