#!/usr/bin/env python3
"""Conservative extraction from older readable JRA result PDFs.
All extracted values are candidates requiring reconciliation; does not infer IDs, finish,
popularities, same-time finishes, dead heats or missing/undecodable glyphs."""
import argparse,csv,datetime as dt,json,re,sqlite3,unicodedata
from pathlib import Path
import fitz
from source_format import PATTERN,VENUES,sha
JP={'sapporo':'札幌','hakodate':'函館','fukushima':'福島','niigata':'新潟','tokyo':'東京','nakayama':'中山','chukyo':'中京','kyoto':'京都','hanshin':'阪神','kokura':'小倉'}
def norm(t):return unicodedata.normalize('NFKC',t).strip()
def safe(t):return all(unicodedata.category(x) not in ('Cc','Cf','Co','Cn') and x!='�' for x in t)
def spans(page):
 return [s for b in page.get_text('dict', flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)['blocks'] for l in b.get('lines',[]) for s in l['spans'] if s['text'].strip()]
def sec(v):
 m=re.fullmatch(r'(\d+):(\d{2}\.\d)',v)
 if not m or float(m[2])>=60:return None
 return 60*int(m[1])+float(m[2])
def parse_file(path,expected_sha):
 m=PATTERN.fullmatch(path.name)
 if not m or sha(path)!=expected_sha:raise ValueError('filename or SHA mismatch')
 year,meeting,day=map(int,(m['year'],m['meeting'],m['day']));venue=m['venue'];vn=JP[venue];vc=VENUES[venue]
 races=[];runners=[]
 with fitz.open(path) as doc:
  title=f'第{meeting}回 {vn}競馬 第{day}日'
  text0=norm(doc[0].get_text())
  if re.sub(r'\s+','',title) not in re.sub(r'\s+','',text0):
   raise ValueError('PDF meeting/day title not confirmed')
  for pi,page in enumerate(doc,1):
   for side in (0,1):
    offset=0 if side==0 else 410.5
    items=[(s['bbox'][0]-offset,s['bbox'][1],norm(s['text']),s['font']) for s in spans(page) if offset<=s['bbox'][0]<offset+410]
    anchors=[y for x,y,t,f in items if 224<x<250 and t=='競走']
    for ay in sorted(set(anchors)):
     end_y=min([v for v in anchors if v>ay]+[float(page.rect.height)])
     block=[item for item in items if ay-5<=item[1]<end_y]
     header=[(x,y,t,f) for x,y,t,f in items if abs(y-ay)<=4]
     def only(z):
      return z[0] if len(z)==1 else None
     def ht(x1,x2,pattern):return only([t for x,y,t,f in header if x1<=x<x2 and re.fullmatch(pattern,t)])
     race_no=ht(207,231,r'[0-9]{1,2}')
     md=ht(35,77,r'\d{1,2}月\d{1,2}日')
     era_years={year-1988} if year<2019 else ({1,31} if year==2019 else {year-2018})
     allowed={f'({era}{vn}{meeting})' for era in era_years}|{f'({year}年{meeting}{vn})'}
     meeting_txt=only([t for x,y,t,f in header if t in allowed])
     day_txt=ht(178,203,rf'第{day}日')
     going=ht(95,136,r'良|稍重|重|不良')
     distance=ht(372,404,r'\d{1,2},\d{3}|\d{3,4}')
     surface=only([t for x,y,t,f in block if 345<=x<406 and ay<=y<=ay+22 and re.fullmatch(r'\((芝|ダート)[^)]*\)',t)])
     if not all([race_no,md,meeting_txt,day_txt,going,distance,surface]):continue
     rn=int(race_no)
     if not 1<=rn<=12: continue
     mon,dom=map(int,re.findall(r'\d+',md));date=dt.date(year,mon,dom).isoformat()
     race_id=f'{year}{vc}{meeting:02d}{day:02d}{rn:02d}'
     footer=[(y,int(re.search(r'\d+',t)[0])) for x,y,t,f in block if 30<x<110 and y>ay and re.fullmatch(r'\(\d{1,2}頭\)',t)]
     if not footer:continue
     fy,field=min(footer)
     cls=' '.join(t for x,y,t,f in sorted(header) if 250<x<360 and safe(t))
     payout_rows=[]
     for xx,yy,tt,ff in block:
      if fy<yy and 25<xx<90 and re.fullmatch(r'3\s*連複',tt):
       same=[(x,t,f) for x,y,t,f in block if abs(y-yy)<=4 and xx<x<225]
       amounts=[t for x,t,f in same if 160<x<225 and re.fullmatch(r'[\d,]+円',t)]
       raw_combo=[{'text':t,'font':f,'x':round(x,2)} for x,t,f in same if 73<x<155]
       payout_rows.append({'page_y':round(yy,2),'amount_raw':only(amounts),'combo_glyph_raw':raw_combo})
     result_start=len(runners)
     row_anchors=[(y,t) for x,y,t,f in block if 26<=x<40 and ay+30<y<fy and re.fullmatch(r'\d{1,2}',t) and 1<=int(t)<=18]
     for y,number in sorted(row_anchors):
      row=[(x,yy,t,f) for x,yy,t,f in block if abs(yy-y)<=3]
      def col(lo,hi,pat=None):
       found=[t for x,yy,t,f in sorted(row) if lo<=x<hi]
       if any(not safe(t) for t in found):return None
       if pat is not None:found=[t for t in found if re.fullmatch(pat,t)]
       return ''.join(found) if found else None
      no=number;name=col(38,107);sexage=col(104,123,r'[牡牝セ騸]\d{1,2}')
      sex=sexage[0] if sexage and re.fullmatch(r'[牡牝セ騸]\d{1,2}',sexage) else None
      age=int(sexage[1:]) if sex else None
      if age is None:
       av=col(114,123,r'\d{1,2}')
       age=int(av) if av and av.isdigit() and 1<int(av)<25 else None
      weight_options=[t for x,yy,t,f in row if 128<=x<148 and re.fullmatch(r'\d{2}(?:\.\d)?',t) and 'Go' in f]
      weight=only(weight_options);jockey=col(148,193);clock=col(330,355,r'\d+:\d{2}\.\d|〃')
      odds=col(373,402,r'\d+(?:\.\d)?')
      if not name or not re.search(r'[ぁ-んァ-ヶ一-龯]',name):name=None
      if not (sex or age or name or clock or odds):continue
      pop_glyph=[{'text':t,'font':f,'x':round(x,2)} for x,yy,t,f in row if 399<=x<410]
      runner=dict(race_id=race_id,date=date,venue=vn,horse_no=int(no),horse_name=name,sex=sex,age=age,weight_candidate=weight,jockey_name_candidate=jockey,clock_raw=clock,seconds_candidate=sec(clock or ''),win_odds_candidate=odds,pdf_row_order=len(runners)-result_start+1,popularity_glyph_raw=json.dumps(pop_glyph,ensure_ascii=True),pdf=path.name,page=pi,pdf_column=side,row_y=round(y,3),sha256=expected_sha,status='REVIEW_REQUIRED')
      runners.append(runner)
     rs=runners[result_start:]
     races.append(dict(race_id=race_id,date=date,venue=vn,distance=int(distance.replace(',','')),surface='芝' if surface.startswith('(芝') else 'ダート',going=going,race_class_candidate=cls,declared_field=field,extracted_runner_rows=len(rs),unique_horse_numbers=len({r['horse_no'] for r in rs}),trio_labeled_rows_raw=json.dumps(payout_rows,ensure_ascii=True),pdf=path.name,page=pi,pdf_column=side,sha256=expected_sha,status='REVIEW_REQUIRED' if field==len(rs)==len({r['horse_no'] for r in rs}) else 'FIELD_MISMATCH'))
 return races,runners
def write(path,rows,cols):
 with path.open('w',newline='',encoding='utf-8-sig') as f:
  w=csv.DictWriter(f,fieldnames=cols);w.writeheader();w.writerows(rows)
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--root',required=True,type=Path);ap.add_argument('--out',required=True,type=Path)
 a=ap.parse_args();a.out.mkdir(parents=True,exist_ok=True)
 c=sqlite3.connect((a.root/'manifest.sqlite').resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row
 rr=[];hh=[];issues=[]
 for r in c.execute("SELECT * FROM sources WHERE status='downloaded' ORDER BY year,filename"):
  p=a.root/'pdf'/str(r['year'])/r['filename']
  try:
   if r['encoding_status']!='text_candidate':raise ValueError('glyph/OCR review required; no automatic extraction')
   races,horses=parse_file(p,r['sha256'])
   rr.extend(races);hh.extend(horses)
   if len(races)!=12 or len({x['race_id'] for x in races})!=12: issues.append(dict(pdf=p.name,reason=f'{len(races)}/12 race identities recognized'))
   if any(r['status']=='FIELD_MISMATCH' for r in races):issues.append(dict(pdf=p.name,reason='runner count mismatch'))
  except Exception as e:issues.append(dict(pdf=p.name,reason=str(e)))
 write(a.out/'race_candidates.csv',rr,['race_id','date','venue','distance','surface','going','race_class_candidate','declared_field','extracted_runner_rows','unique_horse_numbers','trio_labeled_rows_raw','pdf','page','pdf_column','sha256','status'])
 write(a.out/'runner_candidates.csv',hh,['race_id','date','venue','horse_no','horse_name','sex','age','weight_candidate','jockey_name_candidate','clock_raw','seconds_candidate','win_odds_candidate','pdf_row_order','popularity_glyph_raw','pdf','page','pdf_column','row_y','sha256','status'])
 write(a.out/'review_queue.csv',issues,['pdf','reason'])
 print('CANDIDATES',len(rr),'races',len(hh),'runners','review_files',len(issues),'approved',0)
if __name__=='__main__':main()
