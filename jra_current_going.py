"""Current JRA race-day notice; follow the published POST navigation.
Never read a result, moisture estimate, turf status or another meeting's weather.
"""
import datetime as dt
import re
import unicodedata
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

ORIGIN="https://www.jra.go.jp"
MENU=ORIGIN+"/keiba/"
NOTICE=ORIGIN+"/JRADB/accessI.html"
JST=dt.timezone(dt.timedelta(hours=9))
VENUES={"01":"札幌","02":"函館","03":"福島","04":"新潟","05":"東京","06":"中山","07":"中京","08":"京都","09":"阪神","10":"小倉"}
LABELS={"良","稍重","重","不良"}
VOID={"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}


def compact(value):
    return re.sub(r"\s+","",unicodedata.normalize("NFKC",str(value)))


class Node:
    def __init__(self,tag,attrs=()):
        self.tag=tag;self.attrs=dict(attrs);self.children=[]
    def text(self):
        return " ".join(x.text() if isinstance(x,Node) else x for x in self.children)
    def has_class(self,name):
        return name in (self.attrs.get("class") or "").split()
    def walk(self,tag=None):
        for node in self.children:
            if isinstance(node,Node):
                if tag is None or node.tag==tag:
                    yield node
                yield from node.walk(tag)
    def cells(self):
        return [x for x in self.children if isinstance(x,Node) and x.tag in ("th","td")]


class Tree(HTMLParser):
    def __init__(self,html):
        super().__init__(convert_charrefs=True)
        self.root=Node("document");self.stack=[self.root]
        self.feed(html);self.close()
    def handle_starttag(self,tag,attrs):
        n=Node(tag,attrs);self.stack[-1].children.append(n)
        if tag not in VOID:self.stack.append(n)
    def handle_startendtag(self,tag,attrs):
        self.stack[-1].children.append(Node(tag,attrs))
    def handle_endtag(self,tag):
        for i in range(len(self.stack)-1,0,-1):
            if self.stack[i].tag==tag:
                self.stack=self.stack[:i];break
    def handle_data(self,data):
        self.stack[-1].children.append(data)


def decode(content):
    if isinstance(content,str):return content
    for encoding in ("utf-8-sig","cp932","euc_jp"):
        try:
            text=content.decode(encoding)
            if "開催お知らせ" in text or "開催情報" in text:return text
        except UnicodeDecodeError:pass
    raise ValueError("JRA開催ページの日本語文字コード・内容未確認")


def menu_token(html):
    root=Tree(decode(html)).root
    tokens=set()
    for a in root.walk("a"):
        if compact(a.text())!="開催お知らせ":continue
        # The site's real anchor is doAction('/JRADB/accessI.html','pw01ide01/...').
        m=re.search(r"""doAction\(\s*['"](/JRADB/accessI\.html)['"]\s*,\s*['"](pw01ide[0-9A-Za-z]+/[0-9A-Fa-f]{2})['"]\s*\)""",
                    a.attrs.get("onclick") or "")
        if m:tokens.add(m.group(2))
    if len(tokens)!=1:raise ValueError("JRA開催お知らせの公開ナビゲーション未確認")
    return tokens.pop()


def expected_meetings(rids):
    meetings={}
    for rid in rids:
        if not re.fullmatch(r"20\d{10}",rid) or rid[4:6] not in VENUES:
            raise ValueError("競走ID不正")
        venue=VENUES[rid[4:6]]
        meeting=(int(rid[6:8]),int(rid[8:10]))
        if not all(1<=n<=12 for n in meeting):raise ValueError("開催回次・日次不正")
        if venue in meetings and meetings[venue]!=meeting:raise ValueError("同場の開催回次・日次不一致")
        meetings[venue]=meeting
    return meetings


def parse_notice(html,day,meetings):
    """Require exact date/day-of-week, official current table, and matching venue meeting captions."""
    root=Tree(decode(html)).root
    if not any(compact(x.text())=="今週の開催お知らせ" for x in root.walk("h1")):
        raise ValueError("JRA開催お知らせ見出し未確認")
    weekday="月火水木金土日"[day.weekday()]
    wanted=f"{day.month}月{day.day}日({weekday}曜)開催情報"
    units=[]
    for u in root.walk("div"):
        if not u.has_class("kaisai_info_unit"):continue
        heads=[compact(h.text()) for h in u.walk("h2")]
        if heads in ([wanted],[f"{day.year}年"+wanted]):units.append(u)
    if len(units)!=1:raise ValueError("JRA開催お知らせの開催日・曜日不一致")
    unit=units[0]
    tables=list(unit.walk("table"))
    captions={}
    weather=[]
    for t in tables:
        cap=list(t.walk("caption"))
        if len(cap)!=1:continue
        name=compact(cap[0].text())
        if name=="現在の天候・馬場状態":weather.append(t)
        m=re.fullmatch(r"(?:第)?(\d{1,2})回(.+?)(?:第)?(\d{1,2})日",name)
        if m and m[2] in VENUES.values():
            captions.setdefault(m[2],[]).append((int(m[1]),int(m[3])))
    if len(weather)!=1:raise ValueError("当日・現在の天候馬場表未確認")
    table=weather[0]
    rows=[r for r in table.walk("tr") if r.cells()]
    headers=[r.cells() for r in rows if compact(r.cells()[0].text())=="競馬場"]
    fields=[r.cells() for r in rows if compact(r.cells()[0].text())=="馬場" and r.has_class("baba")]
    if len(headers)!=1 or len(fields)!=1 or len(headers[0])!=len(fields[0]):
        raise ValueError("JRA馬場表の競馬場列・馬場列不一致")
    names=[compact(n.text()) for n in headers[0][1:]]
    if len(names)!=len(set(names)) or not all(v in VENUES.values() for v in names):
        raise ValueError("JRA馬場表の競馬場識別不一致")
    result={}
    for venue,cell in zip(names,fields[0][1:]):
        if venue not in meetings or captions.get(venue)!=[meetings[venue]]:continue
        labels={}
        for li in cell.walk("li"):
            spans=list(li.walk("span"))
            caps=[compact(s.text()) for s in spans if s.has_class("cap")]
            values=[compact(s.text()) for s in spans if s.has_class("main")]
            if len(caps)!=1 or len(values)!=1 or caps[0] not in ("芝","ダート"):continue
            labels.setdefault(caps[0],[]).append(values[0])
        if len(labels.get("ダート",[]))==1 and labels["ダート"][0] in LABELS:
            result[venue]=labels["ダート"][0]
    return result


def checked_response(response,path,now):
    response.raise_for_status()
    u=urlsplit(response.url)
    if (u.scheme,u.hostname,u.path)!=("https","www.jra.go.jp",path):
        raise ValueError("JRA公式応答URL不一致")
    # Reject explicitly stale responses. Actual receipt, not an invented
    # publication timestamp, is used for the live current-state table.
    headers=response.headers
    if headers.get("Date"):
        server=parsedate_to_datetime(headers["Date"])
        if server.tzinfo is None or abs((now-server).total_seconds())>300:
            raise ValueError("JRA応答時刻が現在と不一致")
    if headers.get("Age") is not None and int(headers["Age"])>300:
        raise ValueError("JRA応答キャッシュが古い")
    return response.content


def read_current(day,rids,now,session_factory=None):
    """Return same-day readings keyed by exact race ID; no retry on denial."""
    day=dt.date.fromisoformat(str(day))
    if now().astimezone(JST).date()!=day or any(rid[:4]!=str(day.year) for rid in rids):
        raise ValueError("JRA当日取得以外は禁止")
    meetings=expected_meetings(rids)
    if session_factory is None:
        import requests
        session_factory=requests.Session
    with session_factory() as http:
        menu=http.get(MENU,timeout=(5,12))
        raw=checked_response(menu,"/keiba/",now())
        token=menu_token(raw)
        response=http.post(NOTICE,data={"cname":token},timeout=(5,12))
        received=now()
        raw=checked_response(response,"/JRADB/accessI.html",received)
    if received.astimezone(JST).date()!=day:
        raise ValueError("JRA開催日を跨いだ取得")
    result=parse_notice(raw,day,meetings)
    return {rid:(result[VENUES[rid[4:6]]],"JRA 開催お知らせ",None,NOTICE,received)
            for rid in rids if VENUES[rid[4:6]] in result}
