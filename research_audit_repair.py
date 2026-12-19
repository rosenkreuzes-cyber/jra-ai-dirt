#!/usr/bin/env python3
"""Research-only audit of completed extraction and repair artifacts; no PDF/OCR rerun."""
import argparse,csv,gzip,hashlib,io,json,os,re,subprocess,sys,tempfile
from collections import Counter
from pathlib import Path
from datetime import datetime,timezone

SOURCE='v1-20261219'
AUDIT='v1-20261220'
BUCKET='sublime-bongo-510509-n4-research-pdf'
PROJECT='sublime-bongo-510509-n4'
REGION='asia-northeast1'
FIELDS=('clock_raw','horse_name','jockey_name_candidate','sex','weight_candidate','win_odds_candidate')
PREFIX='audit/'+AUDIT

def digest(raw):return hashlib.sha256(raw).hexdigest()
def jbytes(obj):return (json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(',',':'))+'\n').encode()
def require(ok,msg):
    if not ok:raise RuntimeError(msg)
def read_json(blob,zipped=False):
    raw=blob.download_as_bytes(if_generation_match=blob.generation)
    require((blob.metadata or {}).get('payload_sha256')==digest(raw),'checkpoint SHA mismatch '+blob.name)
    return json.loads(gzip.decompress(raw) if zipped else raw)
def get_summary(bucket,key):
    b=bucket.get_blob(key)
    require(b is not None,'summary missing '+key)
    return read_json(b)
def missing(v):return v is None or v==''
def runner_key(r):return r['race_id'],int(r['horse_no'])
def amount(t):
    if not isinstance(t,str) or not re.fullmatch(r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)円',t):return None
    n=int(t[:-1].replace(',',''))
    return n if n>=100 and n%10==0 else None

def explicit_combo(raw,field):
    # Do not map proprietary encoded/control glyphs or infer from finishing order.
    if not isinstance(raw,list) or any(not isinstance(x,dict) for x in raw):return None
    if any(not isinstance(x.get('text'),str) or not re.fullmatch(r'[0-9\s\-−–－]+',x['text']) or not str(x.get('font','')).startswith(('FutoMin','FutoGo','Heisei','Ryumin')) for x in raw):return None
    parts=[x['text'] for x in raw]
    if len(parts)==3 and all(re.fullmatch(r'\s*[0-9]{1,2}\s*',s) for s in parts):
        nums=[int(x) for x in parts]
    else:
        s=' '.join(parts).strip()
        if not re.fullmatch(r'\d{1,2}(?:\s*[-−–－]\s*|\s+)\d{1,2}(?:\s*[-−–－]\s*|\s+)\d{1,2}',s):return None
        nums=[int(x) for x in re.findall(r'\d+',s)]
    return tuple(sorted(nums)) if len(set(nums))==3 and set(nums)<=field else None

def audit_doc(old,repair):
    from repair import valid
    require(old['approved']==repair['approved']==0,'unexpected approved upstream records')
    for f in ('year','pdf','sha256','source_object'):require(old[f]==repair[f],'document identity differs: '+f)
    require(old['version']==repair['source_version']==repair['version']==SOURCE,'version differs')
    c=Counter(pdfs=1,original_races=len(old['races']),original_runners=len(old['runners']))
    c['zero_race_docs']=int(not old['races'])
    c['incomplete_race_docs']=int(len(old['races'])!=12)
    c['nominal_12_race_gap']=max(0,12-len(old['races']))
    races={r['race_id']:r for r in old['races']};runners={runner_key(r):r for r in old['runners']}
    require(len(races)==len(old['races']) and len(runners)==len(old['runners']),'duplicate key within '+old['pdf'])
    horses={}
    for k,r in runners.items():
        require(k[0] in races and 1<=k[1]<=18,'orphan or invalid runner')
        require(r['sha256']==old['sha256'] and r['pdf']==old['pdf'],'runner source differs')
        horses.setdefault(k[0],set()).add(k[1])
        for f in FIELDS:c['missing_'+f]+=missing(r.get(f))
    for rid,r in races.items():
        require(r['sha256']==old['sha256'] and r['pdf']==old['pdf'],'race source differs')
        field=horses.get(rid,set())
        c['field_count_mismatch']+=int(len(field)!=int(r['declared_field']))
        if r.get('surface')!='ダート':continue
        c['dirt_races']+=1
        rows=json.loads(r.get('trio_labeled_rows_raw') or '[]')
        require(isinstance(rows,list),'invalid payout row array')
        if not rows:c['dirt_trio_no_labeled_row']+=1;continue
        c['dirt_trio_labeled_races']+=1
        amounts=[amount(x.get('amount_raw')) for x in rows]
        combos=[explicit_combo(x.get('combo_glyph_raw'),field) for x in rows]
        c['dirt_trio_labeled_rows']+=len(rows)
        c['dirt_trio_valid_amount_rows']+=sum(x is not None for x in amounts)
        c['dirt_trio_explicit_combo_rows']+=sum(x is not None for x in combos)
        c['dirt_trio_all_amounts_candidate']+=int(all(x is not None for x in amounts))
        c['dirt_trio_all_amount_combo_candidate']+=int(all(a is not None and b is not None for a,b in zip(amounts,combos)) and len(set(combos))==len(combos))
    seen=set()
    for p in repair['field_reviews']:
        k=runner_key(p);f=p['field'];pk=(*k,f)
        require(k in runners and f in FIELDS and pk not in seen and p.get('status')=='REVIEW_REQUIRED','repair key/status mismatch')
        seen.add(pk);r=runners[k]
        require(missing(r.get(f)) and p.get('old')==r.get(f),'repair targeted present data')
        require(p['page']==r['page'] and p['pdf_column']==r['pdf_column'] and p['row_y']==r['row_y'],'repair row geometry mismatch')
        candidate=p.get('candidate')
        if missing(candidate):
            c['unresolved_'+f]+=1;continue
        c['candidate_'+f]+=1
        method=p['method']
        if method=='PDF_CHARACTER_GEOMETRY':
            evidence=p['evidence'];raw=''.join(e['char'] for e in evidence)
            check=(f=='clock_raw' and raw==p['raw'] and valid(f,raw)==candidate and bool(evidence))
            if check:
                lo,top,hi,bottom=p['bbox']
                check=all(lo<=(e['bbox'][0]+e['bbox'][2])/2<hi for e in evidence)
            c['geometry_clock_evidence_pass' if check else 'geometry_clock_evidence_review']+=1
        elif method=='CROP_OCR':
            evidence=p['evidence'];raw=''.join(e['t'] for e in evidence)
            check=(bool(evidence) and min(e['conf'] for e in evidence)>=70 and valid(f,raw)==candidate)
            c['crop_ocr_evidence_pass' if check else 'crop_ocr_evidence_review']+=1
        else:raise RuntimeError('unknown repair method '+str(method))
    expected={(rid,no,f) for (rid,no),r in runners.items() for f in FIELDS if missing(r.get(f))}
    require(seen==expected,'missing/extra field proposals '+old['pdf'])
    for f in FIELDS:
        require(c['missing_'+f]==c['candidate_'+f]+c['unresolved_'+f],'candidate arithmetic mismatch '+f)
        for m in ('missing_','candidate_','unresolved_'):
            require(c[m+f]==repair['counts'].get(m+f,0),'reported repair total differs '+m+f)
    c['unlinked_ocr_rows']=sum(len(h['unlinked_rows']) for p in repair['ocr_pages'] for h in p['halves'])
    require(c['unlinked_ocr_rows']==repair['counts'].get('unlinked_ocr_rows',0),'OCR row count differs')
    return c,set(races),set(runners)

def run_audit():
    # Re-use existing authoritative inventory reader and protected research bucket.
    from google.cloud import storage
    from google.api_core.exceptions import PreconditionFailed
    from extract import expected_inventory
    bucket=storage.Client().bucket(os.environ['RESEARCH_BUCKET'])
    require(bucket.name==BUCKET,'research bucket only')
    inventory=expected_inventory(bucket)
    oldprefix='extract/'+SOURCE+'/documents/'
    newprefix='repair/'+SOURCE+'/documents/'
    original={b.name:b for b in bucket.list_blobs(prefix=oldprefix) if b.name.endswith('/candidates.json.gz')}
    repaired={b.name:b for b in bucket.list_blobs(prefix=newprefix) if b.name.endswith('/review.json.gz')}
    require(len(inventory)==len(original)==len(repaired)==3158,'inventory mismatch')
    summary=get_summary(bucket,'repair/'+SOURCE+'/summary/quality.json')
    extract_summary=get_summary(bucket,'extract/'+SOURCE+'/summary/quality.json')
    require(summary['source_inventory']==extract_summary['source_inventory']==3158,'summary inventory mismatch')
    total=Counter();years={};race_ids=set();runner_ids=set();docs=[]
    for i,(y,name,b,h) in enumerate(inventory,1):
        tail=f'{y}/{name}/{h}/'
        old=read_json(original[oldprefix+tail+'candidates.json.gz'],True)
        review=read_json(repaired[newprefix+tail+'review.json.gz'],True)
        require(old['sha256']==h and old['source_object']==b.name and old['pdf']==name and old['year']==y,'inventory checkpoint mismatch')
        c,rs,hs=audit_doc(old,review)
        require(not race_ids.intersection(rs) and not runner_ids.intersection(hs),'cross-PDF duplicate ID')
        race_ids.update(rs);runner_ids.update(hs)
        years.setdefault(y,Counter()).update(c);total.update(c)
        docs.append(dict(year=y,pdf=name,sha256=h,**dict(c)))
        if i%25==0 or i==len(inventory):print('RESEARCH_AUDIT_PROGRESS',i,len(inventory),len(race_ids),len(runner_ids),flush=True)
    for f in FIELDS:
        for m in ('missing_','candidate_','unresolved_'):
            require(total[m+f]==summary['totals'].get(m+f,0),'global summary mismatch '+m+f)
    for f in ('original_races','original_runners','unlinked_ocr_rows','pdfs'):
        require(total[f]==summary['totals'][f],'global mismatch '+f)
    require(len(race_ids)==extract_summary['unique_races'] and len(runner_ids)==extract_summary['unique_runner_keys'],'old unique count mismatch')
    report={'version':AUDIT,'source_version':SOURCE,'totals':dict(total),'years':{str(y):dict(c) for y,c in years.items()},
            'verification':'CHECKPOINT_IDENTITY_AND_CANDIDATE_EVIDENCE_ONLY','approved_runners':0,'approved_payouts':0,
            'stage13_gate':'BLOCKED','production_changed':False,'nominal_race_gap_note':'12 races per PDF is a nominal upper bound, not an assertion of missing actual races; cancellations and shortened cards require official verification'}
    cols=['year','pdf','sha256']+sorted(set().union(*(set(d) for d in docs))-{'year','pdf','sha256'})
    buf=io.StringIO(newline='');w=csv.DictWriter(buf,fieldnames=cols);w.writeheader();w.writerows(docs)
    def save(key,raw,ctype):
        b=bucket.blob(PREFIX+'/summary/'+key);b.metadata={'payload_sha256':digest(raw)}
        try:b.upload_from_string(raw,content_type=ctype,if_generation_match=0)
        except PreconditionFailed:require(b.download_as_bytes()==raw,'audit immutable output differs')
    save('document_audit.csv.gz',gzip.compress(buf.getvalue().encode('utf-8-sig'),mtime=0),'application/gzip')
    save('quality.json',jbytes(report),'application/json')
    print('RESEARCH_AUDIT_COMPLETE',json.dumps(report,ensure_ascii=False,sort_keys=True),flush=True)

def launch():
    import yaml
    def g(*args):return ['gcloud',*args,'--project',PROJECT,'--region',REGION,'--quiet']
    job=yaml.safe_load(subprocess.check_output(g('run','jobs','describe','jra-research-repair','--format=export'),text=True))
    task=job['spec']['template']['spec']['template']['spec']
    c=task['containers'][0]
    require(task.get('serviceAccountName')=='jra-research-collector@'+PROJECT+'.iam.gserviceaccount.com','unexpected research service account')
    require(any(e.get('name')=='RESEARCH_BUCKET' and e.get('value')==BUCKET for e in c.get('env',[])),'wrong research bucket')
    require(c['image'].startswith((REGION+'-docker.pkg.dev/'+PROJECT+'/','gcr.io/'+PROJECT+'/','asia.gcr.io/'+PROJECT+'/','us.gcr.io/'+PROJECT+'/')),'unexpected research image')
    name='jra-research-audit-'+datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    job['metadata']={'name':name}
    task['maxRetries']=0
    script=Path(__file__).read_text(encoding='utf-8')
    require(len(script.encode())<32000,'Cloud Run argument too large')
    c['command']=['python'];c['args']=['-u','-c',script,'--worker']
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/'job.yaml';p.write_text(yaml.safe_dump(job,sort_keys=False));p.chmod(0o600)
        subprocess.run(g('run','jobs','replace',str(p)),check=True)
    subprocess.run(g('run','jobs','execute',name,'--async'),check=True)
    print('RESEARCH_AUDIT_EXECUTION_REQUESTED',name,flush=True)
    print('PRODUCTION_NOT_CHANGED',flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser();group=p.add_mutually_exclusive_group(required=True);group.add_argument('--launch',action='store_true');group.add_argument('--worker',action='store_true')
    a=p.parse_args()
    if a.launch:launch()
    else:run_audit()
