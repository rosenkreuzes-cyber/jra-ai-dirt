#!/usr/bin/env python3
"""Research-only: recover trio horse-number glyphs from exact reviewed CFF outline hashes.
No inference from finish order. Require source PDF SHA; separate payout and vote rows.
"""
import argparse,gzip,hashlib,io,json,os,re,subprocess,tempfile,unicodedata
from collections import Counter
from datetime import datetime,timezone
from pathlib import Path
SOURCE='v1-20261219'
VERSION='v1-20261220'
PREFIX='trio-glyph/'+VERSION
BUCKET='sublime-bongo-510509-n4-research-pdf'
PROJECT='sublime-bongo-510509-n4'
REGION='asia-northeast1'
REFS={'146174b7cc67378260f8eee1bd2ce5e1b80ae660523870a15c8936961e16d1d5': {'number': 16,
                                                                      'reference': {'bbox': [503.04400634765625,
                                                                                             374.8898010253906,
                                                                                             510.04400634765625,
                                                                                             381.8898010253906],
                                                                                    'gid': 3,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010108',
                                                                                    'xref': 127}},
 '23fd05db0188e524abd9b700428454e4d9120eadbb0f391a84990132e85eddad': {'number': 10,
                                                                      'reference': {'bbox': [495.4200134277344,
                                                                                             367.9579772949219,
                                                                                             502.4200134277344,
                                                                                             374.9579772949219],
                                                                                    'gid': 2,
                                                                                    'pdf': '2017-1sapporo1.pdf',
                                                                                    'race_id': '201701010102',
                                                                                    'xref': 181}},
 '2f6fc77186d2748d473e3e8bf942bf3b682fe0a0e31f0ace7dda8d71d4f79898': {'number': 2,
                                                                      'reference': {'bbox': [77.95600128173828,
                                                                                             374.7980041503906,
                                                                                             84.95600128173828,
                                                                                             381.7980041503906],
                                                                                    'gid': 1,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010101',
                                                                                    'xref': 175}},
 '45633a0963f8c30bbd405e450fc4775afb72fede7dbd500146f6850f5a47665c': {'number': 1,
                                                                      'reference': {'bbox': [77.95999908447266,
                                                                                             318.4580078125,
                                                                                             84.95999908447266,
                                                                                             325.4580078125],
                                                                                    'gid': 1,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010105',
                                                                                    'xref': 123}},
 '5c1e751169f13f910758151aee40753f6647fa470f939c5e6639a811cfef221c': {'number': 8,
                                                                      'reference': {'bbox': [495.4200134277344,
                                                                                             340.4579772949219,
                                                                                             502.4200134277344,
                                                                                             347.4579772949219],
                                                                                    'gid': 2,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010104',
                                                                                    'xref': 117}},
 '6222b1800170730cad2ded46f5c02adbc9a81c21b55b1e5beedc9bd68f37d907': {'number': 5,
                                                                      'reference': {'bbox': [84.95600128173828,
                                                                                             374.7980041503906,
                                                                                             91.95600128173828,
                                                                                             381.7980041503906],
                                                                                    'gid': 2,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010101',
                                                                                    'xref': 175}},
 '6fae939befd64e6918a5a068cf46c7d8e63c13f8279869116b3b2c5e70ac7736': {'number': 13,
                                                                      'reference': {'bbox': [91.95999908447266,
                                                                                             358.9579772949219,
                                                                                             98.95999908447266,
                                                                                             365.9579772949219],
                                                                                    'gid': 3,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010109',
                                                                                    'xref': 136}},
 '9ff26cea0eb886efd352406d3724b16ef24b980c1f17e9d930dc3e7433237177': {'number': 4,
                                                                      'reference': {'bbox': [502.4200134277344,
                                                                                             306.4580078125,
                                                                                             509.4200134277344,
                                                                                             313.4580078125],
                                                                                    'gid': 3,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010106',
                                                                                    'xref': 126}},
 'a295fb46de593d3c4fe81ab85b3e35a83b953b59ea7ce28010344fe41dea0046': {'number': 3,
                                                                      'reference': {'bbox': [495.4200134277344,
                                                                                             368.4579772949219,
                                                                                             502.4200134277344,
                                                                                             375.4579772949219],
                                                                                    'gid': 2,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010102',
                                                                                    'xref': 181}},
 'acf224020346af2eac512c82606893e524e12e3e0d7b2b63d4501734b1331f94': {'number': 11,
                                                                      'reference': {'bbox': [91.95999908447266,
                                                                                             336.9579772949219,
                                                                                             98.95999908447266,
                                                                                             343.9579772949219],
                                                                                    'gid': 5,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010103',
                                                                                    'xref': 120}},
 'c00fbe015db856c2214ea63004f513e5a680cf903482837ccbfcf745414b0cfc': {'number': 14,
                                                                      'reference': {'bbox': [503.04400634765625,
                                                                                             364.8843994140625,
                                                                                             510.04400634765625,
                                                                                             371.8843994140625],
                                                                                    'gid': 3,
                                                                                    'pdf': '2018-1sapporo1.pdf',
                                                                                    'race_id': '201801010104',
                                                                                    'xref': 110}},
 'd26a792f44829a77c2310de88721af068d1de3b3d77a4ad99ce05f5871f9de67': {'number': 12,
                                                                      'reference': {'bbox': [496.04400634765625,
                                                                                             374.8898010253906,
                                                                                             503.04400634765625,
                                                                                             381.8898010253906],
                                                                                    'gid': 2,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010108',
                                                                                    'xref': 127}},
 'e0a1e62eefab389af8b76fe7348eaa4ea0077e156cc2de816f1fdacf66bf019c': {'number': 9,
                                                                      'reference': {'bbox': [502.4200134277344,
                                                                                             368.4579772949219,
                                                                                             509.4200134277344,
                                                                                             375.4579772949219],
                                                                                    'gid': 3,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010102',
                                                                                    'xref': 181}},
 'f353d988b9318144aa97c80cca9cfbfd0329e5c11862b442503c1ea5de0c94f6': {'number': 15,
                                                                      'reference': {'bbox': [91.95600128173828,
                                                                                             374.9281005859375,
                                                                                             98.95600128173828,
                                                                                             381.9281005859375],
                                                                                    'gid': 3,
                                                                                    'pdf': '2022-1sapporo1.pdf',
                                                                                    'race_id': '202201010111',
                                                                                    'xref': 134}},
 'f8b8eb51b4fc695d4c8570b12f7d3c3fe84627d400a61f02b3b224d185503e54': {'number': 6,
                                                                      'reference': {'bbox': [91.95600128173828,
                                                                                             374.7980041503906,
                                                                                             98.95600128173828,
                                                                                             381.7980041503906],
                                                                                    'gid': 3,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010101',
                                                                                    'xref': 175}},
 'fc7c276f1d48d43698f4784ea7a9951a7eb128947d61a333855b7e0cb65e252c': {'number': 7,
                                                                      'reference': {'bbox': [84.95999908447266,
                                                                                             336.9579772949219,
                                                                                             91.95999908447266,
                                                                                             343.9579772949219],
                                                                                    'gid': 4,
                                                                                    'pdf': '2016-1sapporo1.pdf',
                                                                                    'race_id': '201601010103',
                                                                                    'xref': 120}}}

POP_REFS={'018f03e3cfb2af40037fafcc79cb95f1517b631d97470ce664e102a24bc77cb9': {'number': 7,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    2,
                                                                                    171,
                                                                                    7,
                                                                                    [402.9544982910156,
                                                                                     183.83799743652344,
                                                                                     409.4544982910156,
                                                                                     190.33799743652344]]},
 '1988eb17a8d916e6d402fb8cc7c1f6f6ef7d2262a4034bd7f1c3d72837242805': {'number': 9,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    9,
                                                                                    171,
                                                                                    9,
                                                                                    [402.9544982910156,
                                                                                     249.8380889892578,
                                                                                     409.4544982910156,
                                                                                     256.33807373046875]]},
 '2a8c284900a61a33254b94f2bb78d4af38185d5cd754f8a2e8f22fa71255739e': {'number': 15,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010108',
                                                                                    8,
                                                                                    128,
                                                                                    15,
                                                                                    [814.043701171875,
                                                                                     221.73020935058594,
                                                                                     820.543701171875,
                                                                                     228.23020935058594]]},
 '33fe8dd2448a6aea761725f43abcc32cb7143eae7d14106e4c4f063165e80320': {'number': 3,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    7,
                                                                                    171,
                                                                                    3,
                                                                                    [402.9544982910156,
                                                                                     260.8379821777344,
                                                                                     409.4544982910156,
                                                                                     267.3379821777344]]},
 '3af24586f5be200304630adca5dcce9995176cc0feeaa9297270795f7ff4adae': {'number': 5,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    1,
                                                                                    171,
                                                                                    5,
                                                                                    [402.9544982910156,
                                                                                     271.8379821777344,
                                                                                     409.4544982910156,
                                                                                     278.3379821777344]]},
 '495bb59b91b0f6a0cbaa85ff411093dcf95b046e7e8365e8d39811ef94a8035c': {'number': 6,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    10,
                                                                                    171,
                                                                                    6,
                                                                                    [402.9544982910156,
                                                                                     238.83799743652344,
                                                                                     409.4544982910156,
                                                                                     245.33799743652344]]},
 '522fa940c4a4ee87b81b8a2f2446ad762848ace9a77f107e63df597c51e3d561': {'number': 14,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010108',
                                                                                    11,
                                                                                    128,
                                                                                    14,
                                                                                    [814.043701171875,
                                                                                     167.56871032714844,
                                                                                     820.543701171875,
                                                                                     174.06871032714844]]},
 '5499fa843ba745b96c83b9a4036d87156f10b313fb84ae687c3b92c5ac1513ea': {'number': 1,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    3,
                                                                                    171,
                                                                                    1,
                                                                                    [402.9544982910156,
                                                                                     216.8380889892578,
                                                                                     409.4544982910156,
                                                                                     223.3380889892578]]},
 '7289676fb92f38240cda1543c85fd5d0c0a0f33100e4aa5f3726b21a7d0978e5': {'number': 13,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010108',
                                                                                    6,
                                                                                    128,
                                                                                    13,
                                                                                    [814.0438232421875,
                                                                                     177.75291442871094,
                                                                                     820.5438232421875,
                                                                                     184.25291442871094]]},
 '743052a738aabb53cd9b72defb5f9c3a0bf1560ea867a8cb189d57a3d0f039aa': {'number': 2,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    4,
                                                                                    171,
                                                                                    2,
                                                                                    [402.9544982910156,
                                                                                     205.83799743652344,
                                                                                     409.4544982910156,
                                                                                     212.33799743652344]]},
 'a5240e743d4458659c162720e8bbdab9c812450e68e4aeb4614e5814315b6b02': {'number': 4,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    5,
                                                                                    171,
                                                                                    4,
                                                                                    [402.9544982910156,
                                                                                     194.83799743652344,
                                                                                     409.4544982910156,
                                                                                     201.33799743652344]]},
 'abc7ee45399caa63f8207921c1250286bce365cffad45c6dc050351f7a998047': {'number': 10,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    8,
                                                                                    171,
                                                                                    10,
                                                                                    [402.9544982910156,
                                                                                     227.83799743652344,
                                                                                     409.4544982910156,
                                                                                     234.33799743652344]]},
 'c69ef8d0f748cc5ac669b1bc3d422c3fb2fe5c9c2529a128b5322d10014a1e1d': {'number': 11,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010102',
                                                                                    9,
                                                                                    177,
                                                                                    11,
                                                                                    [813.41845703125,
                                                                                     166.4980926513672,
                                                                                     819.91845703125,
                                                                                     172.9980926513672]]},
 'c8f53faf7856ffd72eaec0110f21d5c6d396ea1ade7e2dc94501737bdf3f7264': {'number': 16,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010108',
                                                                                    15,
                                                                                    128,
                                                                                    16,
                                                                                    [814.043701171875,
                                                                                     282.8354797363281,
                                                                                     820.543701171875,
                                                                                     289.3354797363281]]},
 'e7f2e06a1d1b346dede261087e7059f1277f05eac6a601589375522cebd1a147': {'number': 8,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010101',
                                                                                    6,
                                                                                    171,
                                                                                    8,
                                                                                    [402.9544982910156,
                                                                                     172.33799743652344,
                                                                                     409.4544982910156,
                                                                                     178.83799743652344]]},
 'eb5941bdb9478ccdee828cdf523958dd16ce391430b42ff108ad6e3d0474fe21': {'number': 12,
                                                                      'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010102',
                                                                                    11,
                                                                                    177,
                                                                                    12,
                                                                                    [813.41845703125,
                                                                                     210.4980010986328,
                                                                                     819.91845703125,
                                                                                     216.9980010986328]]}}
SEX_REFS={'db370d5b15e3e26df3a2dea319b35bd350cac05f29df00a121ae213303ac0e0c': {'reference': ['2016-1sapporo1.pdf',
                                                                                    '201601010104',
                                                                                    7,
                                                                                    119,
                                                                                    5,
                                                                                    [521.6699829101562,
                                                                                     126.78809356689453,
                                                                                     528.6699829101562,
                                                                                     133.7880859375]],
                                                                      'sex': '騸'}}

def need(condition,message):
    if not condition:raise RuntimeError(message)
def digest(x):return hashlib.sha256(x).hexdigest()
def jbytes(x):return (json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(',',':'))+'\n').encode()
def norm(t):return unicodedata.normalize('NFKC',t).strip()
def txt(s):return norm(''.join(chr(c[0]) for c in s['chars']))
def money(s):
    if not isinstance(s,str) or not re.fullmatch(r'(?:\d+|\d{1,3}(?:,\d{3})+)円',s):return None
    n=int(s[:-1].replace(',',''))
    return n if n>=100 and n%10==0 else None
def known_font(s):return s['font'].startswith(('FutoMin','FutoGo','Ryumin','Heisei'))
def sig(doc,xref,gid,cache):
    if (xref,gid) in cache:return cache[xref,gid]
    from fontTools.cffLib import CFFFontSet
    from fontTools.pens.recordingPen import RecordingPen
    if xref not in cache:
        n,ext,typ,raw=doc.extract_font(xref)
        if ext!='cff':cache[xref]=None
        else:
            try:
                c=CFFFontSet();c.decompile(io.BytesIO(raw),None);cache[xref]=c[c.fontNames[0]]
            except Exception:cache[xref]=None
    top=cache[xref];h=None
    if top is not None and 0<gid<len(top.charset):
        try:
            p=RecordingPen();top.CharStrings[top.charset[gid]].draw(p)
            if p.value:h=digest(json.dumps(p.value,separators=(',',':')).encode())
        except Exception:pass
    cache[xref,gid]=h
    return h

def decode_group(doc,page,spans,cache,field,lo,hi):
    evidence=[]
    for s in sorted(spans,key=lambda s:s['bbox'][0]):
        if not s['font'].startswith('EdiF'):return None,[]
        xrefs={x[0] for x in page.get_fonts(full=True) if x[3].split('+')[-1]==s['font']}
        if len(xrefs)!=1:return None,[]
        xref=xrefs.pop()
        for _,gid,origin,bbox in s['chars']:
            if not lo<=bbox[0]<bbox[2]<=hi:return None,[]
            h=sig(doc,xref,gid,cache);ref=REFS.get(h)
            evidence.append({'font':s['font'],'xref':xref,'gid':gid,'bbox':list(bbox),'outline_sha256':h,'number':ref['number'] if ref else None})
    nums=[x['number'] for x in evidence]
    if len(nums)!=3 or any(x is None for x in nums) or len(set(nums))!=3 or not set(nums)<=field:return None,evidence
    if nums!=sorted(nums):return None,evidence
    if any(evidence[i]['bbox'][0]>=evidence[i+1]['bbox'][0] for i in range(2)):return None,evidence
    return nums,evidence

def inspect_race(doc,r,field,runner_order,traces,cache):
    page=doc[r['page']-1];off=410.5*r['pdf_column']
    trace=traces[r['page']]
    rows=json.loads(r.get('trio_labeled_rows_raw') or '[]')
    result={'race_id':r['race_id'],'page':r['page'],'pdf_column':r['pdf_column'],'rows':[],
            'status':'REVIEW_REQUIRED','source':'PDF_CFF_OUTLINE_AND_TEXTTRACE'}
    for old in rows:
        y=float(old['page_y'])
        near=[s for s in trace if abs(s['bbox'][1]-y)<=2.4 and off<=s['bbox'][0]<off+410]
        label=[s for s in near if off+25<s['bbox'][0]<off+78 and known_font(s) and re.sub(r'\s+','',txt(s))=='3連複']
        gg=[s for s in near if off+73<s['bbox'][0]<off+155 and s['font'].startswith('EdiF')]
        oldglyph=old.get('combo_glyph_raw',[])
        linked=bool(gg) and len(gg)==len(oldglyph) and all(abs(s['bbox'][0]-off-float(o['x']))<=0.1 and s['font']==o['font'] and len(s['chars'])==len(o['text'])
              for s,o in zip(sorted(gg,key=lambda s:s['bbox'][0]),sorted(oldglyph,key=lambda o:o['x'])))
        combo,ev=decode_group(doc,page,gg,cache,field,off+73,off+155) if len(label)==1 and linked else (None,[])
        # Amount from ordinary Japanese text on the SAME labeled payout row only.
        monetary=[(s['bbox'],txt(s)) for s in near if off+155<s['bbox'][0] and s['bbox'][2]<off+231 and known_font(s) and money(txt(s)) is not None]
        amt=money(monetary[0][1]) if len(label)==1 and len(monetary)==1 else None
        previous=money(old.get('amount_raw'))
        if previous is not None and amt!=previous:amt=None
        # Independent printed combination in the succeeding "3連複票数" line.
        # The next race header bounds the search; ambiguous/multiline layouts stay pending.
        headers=[s['bbox'][1] for s in trace if s['bbox'][1]>y and off+224<s['bbox'][0]<off+250 and known_font(s) and txt(s)=='競走']
        end=min(headers+[y+115])
        votes=[s for s in trace if y+3<s['bbox'][1]<end and off+25<s['bbox'][0]<off+90 and known_font(s) and re.sub(r'\s+','',txt(s))=='3連複票数']
        vc=None;ve=[]
        if len(votes)==1:
            vy=votes[0]['bbox'][1]
            # Refund rows insert return-ticket counts, shifting the winning glyphs right.
            # Anchor to the actual printed 的中 label, not a fixed x coordinate.
            win=[s for s in trace if abs(s['bbox'][1]-vy)<=2 and off+95<s['bbox'][0]<off+235
                 and known_font(s) and txt(s).endswith('的中')]
            if len(win)==1:
                start=win[0]['bbox'][2]
                vg=[s for s in trace if abs(s['bbox'][1]-vy)<=2 and start<s['bbox'][0]<start+24 and s['font'].startswith('EdiF')]
                vc,ve=decode_group(doc,page,vg,cache,field,start,start+35)
        # Row order is a diagnostic only, never used to fill numbers; payout and vote table are independent printed entries.
        agreement=combo is not None and combo==vc
        rank_match=combo is not None and len(runner_order)>=3 and set(combo)==set(runner_order[:3])
        result['rows'].append({'page_y':y,'combo':combo,'amount_yen':amt,'original_amount_candidate':previous,
            'amount_evidence':[{'bbox':list(b),'text':t} for b,t in monetary],
            'payout_glyph_evidence':ev,'votes_combo':vc,'votes_glyph_evidence':ve,
            'votes_agree':agreement,'top3_row_order_agrees':rank_match,
            'status':'TWO_PRINTED_COMBINATIONS_AGREE' if agreement and amt is not None else ('COMBO_AMOUNT_CANDIDATE' if combo is not None and amt is not None else 'REVIEW_REQUIRED')})
    return result

def single_glyph(doc,page,s,cache,refs):
    if len(s['chars'])!=1 or not s['font'].startswith('EdiF'):return None
    xrefs={x[0] for x in page.get_fonts(full=True) if x[3].split('+')[-1]==s['font']}
    if len(xrefs)!=1:return None
    xref=xrefs.pop();_,gid,_,box=s['chars'][0];h=sig(doc,xref,gid,cache)
    return {'font':s['font'],'xref':xref,'gid':gid,'bbox':list(box),'outline_sha256':h,'reference':refs.get(h)}

def inspect_runners(doc,old,traces,cache,counts):
    # Restrict to source horse-number column and same physical row, then decode exact CFF shapes.
    # Popularity is never derived from win odds; odds ordering is only a diagnostic.
    bypage={}
    for pi,trace in traces.items():
        for side in (0,1):
            off=side*410.5
            anchors=[s for s in trace if off+26<=s['bbox'][0]<off+40 and known_font(s) and re.fullmatch(r'\d{1,2}',txt(s))]
            sg=[s for s in trace if off+109<s['bbox'][0]<off+115 and s['font'].startswith('EdiF')]
            pg=[s for s in trace if off+399<s['bbox'][0]<off+410 and s['font'].startswith('EdiF')]
            bypage[pi,side]=(anchors,sg,pg)
    fields={r['race_id']:int(r['declared_field']) for r in old['races']}
    results=[];races={}
    for row in old['runners']:
        counts['runner_rows']+=1
        missing_sex=row.get('sex') in (None,'')
        counts['sex_missing']+=missing_sex
        no=int(row['horse_no']);rid=row['race_id'];pi=row['page'];side=row['pdf_column'];page=doc[pi-1];off=410.5*side;y=row['row_y']
        anchors,sg,pg=bypage[pi,side]
        matches=[s for s in anchors if abs(s['bbox'][1]-y)<=2.4 and int(txt(s))==no]
        out={'race_id':rid,'horse_no':no,'page':pi,'pdf_column':side,'row_y':y,'sex_candidate':None,'popularity_candidate':None,'status':'REVIEW_REQUIRED'}
        if len(matches)==1:
            if missing_sex:
                sex=[s for s in sg if abs(s['bbox'][1]-y)<=2.4]
                if len(sex)==1:
                    e=single_glyph(doc,page,sex[0],cache,SEX_REFS)
                    if e:
                        out['sex_evidence']=e
                        if e['reference']:out['sex_candidate']=e['reference']['sex']
            pop=[s for s in pg if abs(s['bbox'][1]-y)<=2.4]
            original=[o for o in json.loads(row.get('popularity_glyph_raw') or '[]') if str(o.get('font','')).startswith('EdiF')]
            # The old text reader dropped whitespace-like control codes. The actual same-row
            # trace is valid evidence even when the old raw field was empty.
            linked=len(pop)==1 and (not original or (len(original)==1 and abs(pop[0]['bbox'][0]-off-float(original[0]['x']))<=0.1 and pop[0]['font']==original[0]['font'] and len(original[0]['text'])==1))
            if linked:
                e=single_glyph(doc,page,pop[0],cache,POP_REFS)
                if e:
                    out['popularity_evidence']=e
                    if e['reference'] and 1<=e['reference']['number']<=fields[rid]:
                        out['popularity_candidate']=e['reference']['number']
        counts['sex_candidate_rows']+=out['sex_candidate'] is not None
        counts['sex_unresolved_rows']+=missing_sex and out['sex_candidate'] is None
        counts['popularity_candidate_rows']+=out['popularity_candidate'] is not None
        counts['popularity_unresolved_rows']+=out['popularity_candidate'] is None
        if out['sex_candidate'] is not None or out['popularity_candidate'] is not None:results.append(out)
        races.setdefault(rid,[]).append((out['popularity_candidate'],row.get('win_odds_candidate')))
    for rid,entries in races.items():
        ranks=[p for p,odds in entries if p is not None]
        counts['popularity_duplicate_rank_races']+=len(ranks)!=len(set(ranks))
        counts['popularity_full_unique_races']+=len(ranks)==len(entries)==len(set(ranks))
        pairs=[]
        for rank,odds in entries:
            try:
                if rank is not None and odds not in ('',None):pairs.append((rank,float(odds)))
            except (TypeError,ValueError):pass
        pairs.sort()
        counts['popularity_odds_inversion_races']+=any(a[1]>b[1] for a,b in zip(pairs,pairs[1:]) if a[0]<b[0])
    return results

def analyze(pdf,old):
    import fitz
    need(digest(pdf.read_bytes())==old['sha256'],'PDF source SHA mismatch '+pdf.name)
    fields={};orders={}
    for row in sorted(old['runners'],key=lambda r:(r['race_id'],r['pdf_row_order'])):
        fields.setdefault(row['race_id'],set()).add(int(row['horse_no']))
        orders.setdefault(row['race_id'],[]).append(int(row['horse_no']))
    results=[];counts=Counter(pdfs=1)
    with fitz.open(pdf) as doc:
        dirt=[r for r in old['races'] if r.get('surface')=='ダート']
        traces={pi:doc[pi-1].get_texttrace() for pi in ({x['page'] for x in dirt}|{x['page'] for x in old['runners']})}
        cache={}
        for r in dirt:
            q=inspect_race(doc,r,fields.get(r['race_id'],set()),orders.get(r['race_id'],[]),traces,cache)
            counts['dirt_races']+=1;rows=q['rows']
            counts['labeled_rows']+=len(rows)
            for t in rows:
                counts['combo_candidate_rows']+=t['combo'] is not None
                counts['amount_candidate_rows']+=t['amount_yen'] is not None
                counts['recovered_amount_rows']+=t['amount_yen'] is not None and t['original_amount_candidate'] is None
                counts['votes_agree_rows']+=t['votes_agree']
                counts['top3_order_agrees_rows']+=t['top3_row_order_agrees']
                counts['unrecognized_glyphs']+=sum(e['number'] is None for e in t['payout_glyph_evidence'])
            counts['all_combo_amount_candidate_races']+=bool(rows) and all(t['combo'] is not None and t['amount_yen'] is not None for t in rows)
            counts['all_two_printed_combo_agree_races']+=bool(rows) and all(t['votes_agree'] and t['amount_yen'] is not None for t in rows)
            results.append(q)
        runner_glyphs=inspect_runners(doc,old,traces,cache,counts)
    return {'year':old['year'],'pdf':old['pdf'],'sha256':old['sha256'],'source_object':old['source_object'],'version':VERSION,'source_version':SOURCE,
            'counts':dict(counts),'races':results,'runner_glyph_candidates':runner_glyphs,'approved_payouts':0,'approved_runners':0}

def read_checkpoint(blob):
    raw=blob.download_as_bytes(if_generation_match=blob.generation)
    need((blob.metadata or {}).get('payload_sha256')==digest(raw),'checkpoint SHA mismatch '+blob.name)
    return json.loads(gzip.decompress(raw))

def worker():
    from google.cloud import storage
    from google.api_core.exceptions import PreconditionFailed
    from extract import expected_inventory
    bucket=storage.Client().bucket(os.environ['RESEARCH_BUCKET'])
    need(bucket.name==BUCKET,'research bucket only')
    inv=expected_inventory(bucket)
    before='extract/'+SOURCE+'/documents/'
    originals={b.name:b for b in bucket.list_blobs(prefix=before) if b.name.endswith('/candidates.json.gz')}
    existing={b.name:b for b in bucket.list_blobs(prefix=PREFIX+'/documents/') if b.name.endswith('/candidate.json.gz')}
    need(len(originals)==len(inv)==3158,'inventory mismatch')
    def save(key,data,ctype):
        need(key.startswith(PREFIX+'/'),'research prefix only')
        b=bucket.blob(key);b.metadata={'payload_sha256':digest(data)}
        try:b.upload_from_string(data,content_type=ctype,if_generation_match=0)
        except PreconditionFailed:need(b.download_as_bytes()==data,'immutable output differs')
    total=Counter();years={};seen=set()
    for i,(year,name,b,h) in enumerate(inv,1):
        tail=f'{year}/{name}/{h}/'
        key=PREFIX+'/documents/'+tail+'candidate.json.gz'
        old=read_checkpoint(originals[before+tail+'candidates.json.gz'])
        need(old['version']==SOURCE and old['sha256']==h and old['source_object']==b.name and old['pdf']==name and old['year']==year and old['approved']==0,'source identity mismatch')
        if key in existing:obj=read_checkpoint(existing[key])
        elif not old['runners'] and not any(q['surface']=='ダート' for q in old['races']):
            obj={'year':year,'pdf':name,'sha256':h,'source_object':b.name,'version':VERSION,'source_version':SOURCE,'counts':{'pdfs':1},'races':[],'runner_glyph_candidates':[],'approved_payouts':0,'approved_runners':0}
            save(key,gzip.compress(jbytes(obj),mtime=0),'application/gzip')
        else:
            with tempfile.TemporaryDirectory() as tmp:
                p=Path(tmp)/name;b.download_to_filename(str(p),if_generation_match=b.generation);obj=analyze(p,old)
            save(key,gzip.compress(jbytes(obj),mtime=0),'application/gzip')
        need(obj['year']==year and obj['pdf']==name and obj['sha256']==h and obj['source_object']==b.name and obj['version']==VERSION and obj['approved_payouts']==obj['approved_runners']==0,'checkpoint identity mismatch')
        for q in obj['races']:
            need(q['race_id'] not in seen,'duplicate race');seen.add(q['race_id'])
        total.update(obj['counts']);years.setdefault(year,Counter()).update(obj['counts'])
        if i%10==0 or i==len(inv):print('TRIO_GLYPH_PROGRESS',i,len(inv),total['dirt_races'],total['all_combo_amount_candidate_races'],total['all_two_printed_combo_agree_races'],total['sex_candidate_rows'],total['popularity_candidate_rows'],flush=True)
    need(total['dirt_races']==len(seen)==17344,'dirt audit scope mismatch')
    need(total['runner_rows']==494216 and total['sex_missing']==23176,'runner audit scope mismatch')
    need(total['sex_missing']==total['sex_candidate_rows']+total['sex_unresolved_rows'],'sex candidate total mismatch')
    need(total['runner_rows']==total['popularity_candidate_rows']+total['popularity_unresolved_rows'],'popularity candidate total mismatch')
    report={'version':VERSION,'source_version':SOURCE,'reference_numbers':sorted(x['number'] for x in REFS.values()),'popularity_reference_numbers':sorted(x['number'] for x in POP_REFS.values()),'totals':dict(total),
            'years':{str(y):dict(c) for y,c in years.items()},'approved_payouts':0,'approved_runners':0,'stage13_gate':'BLOCKED','production_changed':False}
    save(PREFIX+'/summary/quality.json',jbytes(report),'application/json')
    print('TRIO_GLYPH_COMPLETE',json.dumps(report,ensure_ascii=False,sort_keys=True),flush=True)

def launch():
    import yaml
    def g(*args):return ['gcloud',*args,'--project',PROJECT,'--region',REGION,'--quiet']
    j=yaml.safe_load(subprocess.check_output(g('run','jobs','describe','jra-research-repair','--format=export'),text=True))
    t=j['spec']['template']['spec']['template']['spec'];c=t['containers'][0]
    need(t.get('serviceAccountName')=='jra-research-collector@'+PROJECT+'.iam.gserviceaccount.com','research service account mismatch')
    need(any(e.get('name')=='RESEARCH_BUCKET' and e.get('value')==BUCKET for e in c.get('env',[])),'research bucket mismatch')
    base=c['image']
    need(base.startswith((REGION+'-docker.pkg.dev/'+PROJECT+'/','gcr.io/'+PROJECT+'/','asia.gcr.io/'+PROJECT+'/','us.gcr.io/'+PROJECT+'/')),'research image mismatch')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')
    image=REGION+'-docker.pkg.dev/'+PROJECT+'/jra-odds/research-trio-glyph:'+stamp
    with tempfile.TemporaryDirectory() as d:
        p=Path(d);(p/'repair_trio_glyphs.py').write_bytes(Path(__file__).read_bytes())
        (p/'Dockerfile').write_text('FROM '+base+'\nRUN pip install --no-cache-dir fonttools==4.61.1\nCOPY repair_trio_glyphs.py /app/\nRUN python -m py_compile /app/repair_trio_glyphs.py\n')
        subprocess.run(['gcloud','builds','submit',str(p),'--tag',image,'--project',PROJECT,'--quiet'],check=True)
    h=subprocess.check_output(['gcloud','artifacts','docker','images','describe',image,'--project',PROJECT,'--format=value(image_summary.digest)'],text=True).strip()
    need(re.fullmatch(r'sha256:[0-9a-f]{64}',h) is not None,'image digest missing')
    name='jra-research-trio-glyph-'+stamp
    j['metadata']={'name':name};c['image']=image.rsplit(':',1)[0]+'@'+h;c['command']=['python'];c['args']=['-u','/app/repair_trio_glyphs.py','--worker'];t['maxRetries']=0
    with tempfile.TemporaryDirectory() as d:
        path=Path(d)/'job.yaml';path.write_text(yaml.safe_dump(j,sort_keys=False));path.chmod(0o600)
        subprocess.run(g('run','jobs','replace',str(path)),check=True)
    subprocess.run(g('run','jobs','execute',name,'--async'),check=True)
    print('TRIO_GLYPH_EXECUTION_REQUESTED',name,flush=True);print('PRODUCTION_NOT_CHANGED',flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser();group=p.add_mutually_exclusive_group(required=True);group.add_argument('--launch',action='store_true');group.add_argument('--worker',action='store_true')
    a=p.parse_args()
    if a.launch:launch()
    else:worker()
