"""JRA official source name/index validation. No network calls."""
import re, hashlib
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
ROOT='https://www.jra.go.jp/datafile/seiseki/report/'
VENUES={'sapporo':'01','hakodate':'02','fukushima':'03','niigata':'04','tokyo':'05','nakayama':'06','chukyo':'07','kyoto':'08','hanshin':'09','kokura':'10'}
PATTERN=re.compile(r'(?P<year>20\d{2})-(?P<meeting>[1-9]\d*)(?P<venue>'+ '|'.join(VENUES)+r')(?P<day>[1-9]\d*)\.pdf',re.I)
USER_AGENT='JRA-Historical-Research/1.0'
class Links(HTMLParser):
    def __init__(self): super().__init__(); self.links=[]
    def handle_starttag(self,tag,attrs):
        if tag=='a':
            href=dict(attrs).get('href','')
            if href: self.links.append(href)

def sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()

def parse_index(year, html):
    parser=Links();parser.feed(html)
    rows={}
    rejected=[]
    for h in parser.links:
        url=urljoin(ROOT+f'{year}.html',h);p=urlsplit(url)
        name=Path(p.path).name; m=PATTERN.fullmatch(name)
        if not m or m['year']!=str(year): continue
        if p.hostname!='www.jra.go.jp' or p.scheme!='https' or p.path!=f'/datafile/seiseki/report/{year}/{name}' or p.query or p.fragment:
            rejected.append(url); continue
        row=(year,VENUES[m['venue'].lower()],int(m['meeting']),int(m['day']),url,name)
        if name in rows and rows[name]!=row: raise ValueError('Conflicting URL')
        rows[name]=row
    if rejected: raise ValueError('Unexpected annual PDF URL')
    if not rows: raise ValueError('No official results PDF links detected')
    return sorted(rows.values())

