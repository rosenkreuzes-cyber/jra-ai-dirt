#!/usr/bin/env python3
"""Research-only second pass. Candidate evidence only; never updates original or production."""
import csv,gzip,io,json,os,re,subprocess,tempfile,unicodedata
from collections import Counter
from pathlib import Path
import fitz
from PIL import Image
from extract import VERSION as SOURCE_VERSION, expected_inventory, digest, jbytes, zipjson
from parse_candidates import safe, norm

VERSION='v1-20261219'
PREFIX='repair/'+VERSION
FIELDS={'horse_name':(38,109),'sex':(110,123),'jockey_name_candidate':(149,193),
        'clock_raw':(335.5,355),'weight_candidate':(132,146),'win_odds_candidate':(374,402)}
JP=r'[ぁ-んァ-ヿ一-龯々ヶー]'
def clock(value):
    value=norm(value)
    m=re.fullmatch(r'(\d+):(\d{2}\.\d)',value)
    if m and float(m[2])<60:return 60*int(m[1])+float(m[2])
    if re.fullmatch(r'\d{2}\.\d',value) and 40<=float(value)<60:return float(value)
    return None

def valid(field,t):
    t=norm(t).replace(' ','')
    if not t or not safe(t):return None
    if field=='clock_raw':return t if clock(t) is not None or t=='〃' else None
    if field=='sex': 
        m=re.fullmatch(r'([牡牝セ騸])\d{1,2}',t)
        return m[1] if m else None
    if field=='horse_name':
        return t if re.fullmatch(rf'{JP}{{2,12}}',t) else None
    if field=='jockey_name_candidate':
        return t if re.fullmatch(rf'[▲△☆★◇◆]?(?:{JP}|[A-Za-z.・]){{2,14}}',t) else None
    if field=='weight_candidate':
        return t if re.fullmatch(r'\d{2}(?:\.[05])?',t) and 40<=float(t)<=70 else None
    if field=='win_odds_candidate':
        return t if re.fullmatch(r'\d+(?:\.\d)?',t) and float(t)>=1 else None
    return None

def characters(page):
    return [(s['bbox'][1],(c['bbox'][0]+c['bbox'][2])/2,c['c'],s['font'],c['bbox']) 
        for b in page.get_text('rawdict',flags=fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks']
        for l in b.get('lines',[]) for s in l['spans'] for c in s['chars']]

def tsv(img,psm,lang="jpn+eng"):
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/'ocr.png';img.save(p)
        result=subprocess.run(['tesseract',str(p),'stdout','-l',lang,'--psm',str(psm),'tsv'],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True,timeout=300,env={**os.environ,'OMP_THREAD_LIMIT':'2'})
    return [{'t':r['text'],'x':int(r['left']),'y':int(r['top']),'w':int(r['width']),'h':int(r['height']),'conf':float(r['conf'])}
        for r in csv.DictReader(io.StringIO(result.stdout.decode('utf-8')),delimiter='\t') if r['level']=='5' and r['text'].strip()]

def crop(page,box,dpi):
    pix=page.get_pixmap(matrix=fitz.Matrix(dpi/72,dpi/72),clip=fitz.Rect(*box),colorspace=fitz.csGRAY,alpha=False)
    return Image.frombytes('L',(pix.width,pix.height),pix.samples)

def make_proposal(row,field,method,raw,value,box,evidence,confidence=None):
    return {'race_id':row['race_id'],'horse_no':row['horse_no'],'page':row['page'],'pdf_column':row['pdf_column'],
        'row_y':row['row_y'],'field':field,'old':row.get(field),'raw':raw,'candidate':value,
        'method':method,'bbox':box,'evidence':evidence,'confidence':confidence,'status':'REVIEW_REQUIRED'}

def repair_fields(doc,rows):
    props=[];pending=[];counts=Counter();page_chars={}
    for row in rows:
        pi=row['page'];off=row['pdf_column']*410.5;y=row['row_y']
        if pi not in page_chars:page_chars[pi]=characters(doc[pi-1])
        ch=page_chars[pi]
        for field,(lo,hi) in FIELDS.items():
            if row.get(field) not in (None,''):continue
            counts['missing_'+field]+=1
            box=[off+lo,y-0.7,off+hi,y+9.0]
            selected=sorted((c for c in ch if abs(c[0]-y)<=3 and off+lo<=c[1]<off+hi),key=lambda c:c[1])
            raw=''.join(c[2] for c in selected)
            # Exact character-coordinate clock repair; never copy a previous runner's time.
            if field=='clock_raw':
                value=valid(field,raw)
                if value is not None:
                    props.append(make_proposal(row,field,'PDF_CHARACTER_GEOMETRY',raw,value,box,[{'char':c[2],'font':c[3],'bbox':c[4]} for c in selected]))
                    counts['candidate_'+field]+=1;counts['geometry_candidates']+=1;continue
            pending.append((row,field,box,raw))
    # Batch rendered crops into fixed, non-overlapping bands. OCR lines cannot shift rows.
    groups=[]
    for field in FIELDS:
        items=[q for q in pending if q[1]==field]
        groups.extend(items[i:i+32] for i in range(0,len(items),32))
    for group in groups:
        images=[crop(doc[row['page']-1],box,600) for row,field,box,raw in group]
        band=max(im.height for im in images)+24
        canvas=Image.new('L',(max(im.width for im in images)+24,band*len(images)),255)
        for i,im in enumerate(images):canvas.paste(im,(12,i*band+12))
        words=tsv(canvas,6,"jpn" if group[0][1] in ("sex","horse_name","jockey_name_candidate") else "eng")
        for i,(row,field,box,raw) in enumerate(group):
            here=sorted((w for w in words if i*band<=w['y'] and w['y']+w['h']<=(i+1)*band),key=lambda w:w['x'])
            observed=''.join(w['t'] for w in here)
            conf=min((w['conf'] for w in here),default=-1)
            val=valid(field,observed) if conf>=70 else None
            props.append(make_proposal(row,field,'CROP_OCR',raw,val,box,here,conf))
            if val is not None:counts['candidate_'+field]+=1;counts['crop_ocr_candidates']+=1
            else:counts['unresolved_'+field]+=1
    return props,counts

def ocr_half(page,side):
    off=side*410.5;box=(off,0,min(off+410.5,page.rect.width),page.rect.height)
    scale=350/72
    words=tsv(crop(page,box,350),11)
    for w in words:w['bbox']=[round(off+w['x']/scale,3),round(w['y']/scale,3),round(off+(w['x']+w['w'])/scale,3),round((w['y']+w['h'])/scale,3)]
    # Retain rows correlated with actual source geometry; no unproved race IDs or ranks.
    anchors=set()
    for y,x,t,f,b in characters(page):
        if off+28<=x<off+36 and y>95 and t.strip():anchors.add(round(y,2))
    groups=[]
    for y in sorted(anchors):
        near=[w for w in words if abs((w['bbox'][1]+w['bbox'][3])/2-(y+4))<=5]
        if not near:continue
        cols={}
        for field,(lo,hi) in {'horse_no':(26,39),**FIELDS}.items():
            chosen=sorted((w for w in near if off+lo<=w['bbox'][0] and w['bbox'][2]<=off+hi),key=lambda w:w['bbox'][0])
            if chosen:
                raw=''.join(w['t'] for w in chosen);confidence=min(w['conf'] for w in chosen)
                value=(raw if re.fullmatch(r'\d{1,2}',raw) and 1<=int(raw)<=18 else None) if field=='horse_no' else valid(field,raw)
                cols[field]={'raw':raw,'candidate':value if confidence>=70 else None,'confidence':confidence}
        if cols:groups.append({'row_y':y,'fields':cols,'status':'UNLINKED_OCR_ROW'})
    return {'side':side,'bbox':box,'words':words,'unlinked_rows':groups}

def analyze(pdf,old):
    out={'version':VERSION,'source_version':SOURCE_VERSION,'year':old['year'],'pdf':old['pdf'],'sha256':old['sha256'],
         'source_object':old['source_object'],'approved':0,'status':'REVIEW_REQUIRED','field_reviews':[],'ocr_pages':[]}
    with fitz.open(pdf) as doc:
        out['field_reviews'],counts=repair_fields(doc,old['runners'])
        # OCR missing half-pages of partial documents and every half-page flagged by v1.
        existing={(r['page'],r['pdf_column']) for r in old['races']}
        todo={(pi,side) for pi in old['ocr_pages'] for side in (0,1)}
        if len(old['races'])<12:todo.update({(pi,side) for pi in range(1,len(doc)+1) for side in (0,1)}-existing)
        for pi in sorted({p for p,s in todo}):
            print('REPAIR_OCR_PAGE',old['pdf'],pi,len({p for p,s in todo}),flush=True)
            halves=[ocr_half(doc[pi-1],side) for side in (0,1) if (pi,side) in todo]
            out['ocr_pages'].append({'page':pi,'halves':halves})
            counts['ocr_pages']+=1;counts['ocr_words']+=sum(len(h['words']) for h in halves)
            counts['unlinked_ocr_rows']+=sum(len(h['unlinked_rows']) for h in halves)
    counts['pdfs']=1;counts['original_races']=len(old['races']);counts['original_runners']=len(old['runners'])
    counts['original_zero_race_docs']=int(not old['races'])
    out['counts']=dict(counts)
    return out

def load(blob):
    data=blob.download_as_bytes(if_generation_match=blob.generation)
    if (blob.metadata or {}).get('payload_sha256')!=digest(data):raise RuntimeError('checkpoint checksum mismatch '+blob.name)
    return json.loads(gzip.decompress(data))

def save(bucket,key,data,ctype):
    from google.api_core.exceptions import PreconditionFailed
    if not key.startswith(PREFIX+'/'):raise RuntimeError('research output only')
    b=bucket.blob(key);b.metadata={'payload_sha256':digest(data)}
    try:b.upload_from_string(data,content_type=ctype,if_generation_match=0)
    except PreconditionFailed:
        if b.download_as_bytes()!=data:raise RuntimeError('immutable checkpoint differs '+key)

def main():
    from google.cloud import storage
    bucket=storage.Client().bucket(os.environ['RESEARCH_BUCKET'])
    if bucket.name!='sublime-bongo-510509-n4-research-pdf':raise RuntimeError('research bucket only')
    expected=expected_inventory(bucket)
    oldkeys={b.name:b for b in bucket.list_blobs(prefix='extract/'+SOURCE_VERSION+'/documents/') if b.name.endswith('/candidates.json.gz')}
    known={b.name:b for b in bucket.list_blobs(prefix=PREFIX+'/documents/')}
    if len(oldkeys)!=len(expected):raise RuntimeError('previous extraction inventory mismatch')
    total=Counter();years={}
    for i,(year,name,blob,h) in enumerate(expected,1):
        tail=f'/documents/{year}/{name}/{h}/'
        oldkey='extract/'+SOURCE_VERSION+tail+'candidates.json.gz'
        key=PREFIX+tail+'review.json.gz'
        print('REPAIR_START',i,len(expected),year,name,flush=True)
        if key in known:
            result=load(known[key])
            if result['sha256']!=h or result['version']!=VERSION or result['source_object']!=blob.name or result['approved']!=0:raise RuntimeError('repair checkpoint mismatch '+key)
        else:
            old=load(oldkeys[oldkey])
            if old['sha256']!=h or old['version']!=SOURCE_VERSION or old['source_object']!=blob.name or old['approved']!=0:raise RuntimeError('extract checkpoint mismatch '+oldkey)
            with tempfile.TemporaryDirectory() as d:
                pdf=Path(d)/name;blob.download_to_filename(str(pdf),if_generation_match=blob.generation)
                if digest(pdf.read_bytes())!=h:raise RuntimeError('PDF SHA mismatch '+name)
                result=analyze(pdf,old)
            save(bucket,key,zipjson(result),'application/gzip')
        total.update(result['counts']);years.setdefault(year,Counter()).update(result['counts'])
        print('REPAIR_DOC_COMPLETE',i,len(expected),year,name,json.dumps(result['counts'],sort_keys=True),flush=True)
    report={'version':VERSION,'source_version':SOURCE_VERSION,'source_inventory':len(expected),'totals':dict(total),
            'years':{str(y):dict(c) for y,c in years.items()},'approved_runners':0,'approved_payouts':0,'production_changed':False,'stage13_gate':'BLOCKED'}
    save(bucket,PREFIX+'/summary/quality.json',jbytes(report),'application/json')
    print('RESEARCH_REPAIR_COMPLETE',json.dumps(report,sort_keys=True),flush=True)

if __name__=='__main__':main()
