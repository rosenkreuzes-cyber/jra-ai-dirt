"""Staging probe: official JRA popularity, using only published navigation tokens."""
from collections import Counter
from datetime import date
import re
import time
from urllib.parse import unquote
import requests
from bs4 import BeautifulSoup

MENU = "https://www.jra.go.jp/keiba/"
RESULT = "https://www.jra.go.jp/JRADB/accessS.html"
TOKEN = re.compile(r"pw01s(?:li|kl|rl|de)[0-9A-Za-z]+/[0-9A-Fa-f]{2}")

def tokens(soup):
    out = []
    for a in soup.find_all("a"):
        attrs = unquote(" ".join(str(a.get(k, "")) for k in ("href", "onclick")))
        for token in TOKEN.findall(attrs):
            if token not in out:
                out.append(token)
    return out

def unique(items, label):
    items = list(dict.fromkeys(items))
    if len(items) != 1:
        raise ValueError(f"JRA {label}: expected one link, got {len(items)}")
    return items[0]

def compact(s):
    return re.sub(r"\s+", "", s)

class Official:
    def __init__(self):
        self.http = requests.Session()
        self.pages = {}
    def close(self):
        self.http.close()
    def page(self, token=None):
        if token not in self.pages:
            if token is not None and not TOKEN.fullmatch(token):
                raise ValueError("invalid JRA navigation token")
            time.sleep(1)
            r = self.http.get(MENU if token is None else RESULT,
                              params=None if token is None else {"CNAME": token},
                              timeout=30)
            r.raise_for_status()
            if not r.url.startswith("https://www.jra.go.jp/"):
                raise ValueError("unexpected JRA redirect")
            self.pages[token] = BeautifulSoup(r.content, "html.parser")
        return self.pages[token]
    def resolve(self, rid, day):
        rid = str(rid)
        d = date.fromisoformat(str(day))
        if not re.fullmatch(r"\d{12}", rid) or rid[:4] != str(d.year):
            raise ValueError("invalid race key")
        base = rid[4:6]+rid[:4]+rid[6:10]
        stamp = d.strftime("%Y%m%d")
        meeting = re.compile(r"pw01srl\d{2}"+base+stamp+r"/[0-9A-Fa-f]{2}")
        race = re.compile(r"pw01sde\d{2}"+base+rid[10:]+stamp+r"/[0-9A-Fa-f]{2}")
        menu = tokens(self.page())
        roots = [x for x in menu if x.startswith("pw01sli")]
        for root in roots:
            found = [x for x in tokens(self.page(root)) if meeting.fullmatch(x)]
            if found:
                m = unique(found, "meeting")
                return unique([x for x in tokens(self.page(m)) if race.fullmatch(x)], "race")
        # Past-results calendar: use the published month's own parameter mapping.
        for root in [x for x in menu if x.startswith("pw01skl")]:
            cal = self.page(root)
            mm = d.strftime("%y%m")
            month = d.strftime("%Y%m")
            scripts = " ".join(x.get_text() for x in cal.find_all("script"))
            codes = re.findall(r'objParam\s*\[\s*["\']'+mm+r'["\']\s*\]\s*=\s*["\']([0-9A-Fa-f]{2})["\']', scripts)
            links = [x for x in tokens(cal) if x.startswith("pw01skl") and month in x]
            if not links and codes:
                links = ["pw01skl10"+month+"/"+unique(codes, "calendar month")]
            for link in links:
                found = [x for x in tokens(self.page(link)) if meeting.fullmatch(x)]
                if found:
                    m = unique(found, "archived meeting")
                    return unique([x for x in tokens(self.page(m)) if race.fullmatch(x)], "archived race")
        raise ValueError("JRA published meeting link not found: "+rid)
    def correct(self, extra):
        runners = [r for r in extra["runners"] if r["started"]]
        counts = Counter(r["final_odds"] for r in runners)
        if max(counts.values(), default=0) < 2:
            return extra
        token = self.resolve(extra["race_id"], extra["race_date"])
        result = correct_from_page(extra, self.page(token))
        result["jra_popularity_source"] = RESULT+"?CNAME="+token
        return result

def correct_from_page(extra, soup):
    expected = {r["horse_no"]: r for r in extra["runners"]}
    started = {i:r for i,r in expected.items() if r["started"]}
    tables = []
    for t in soup.find_all("table"):
        h = t.find("thead")
        if h and all(x in compact(h.get_text()) for x in ("着順","馬番","馬名","単勝人気")):
            tables.append(t)
    if len(tables) != 1:
        raise ValueError("JRA result table missing or ambiguous")
    t = tables[0]
    headers = [compact(h.get_text()) for h in t.find("thead").find_all("th")]
    ix = {k:headers.index(k) for k in ("馬番","馬名","単勝人気","着順","タイム")}
    seen = set()
    pops = {}
    for tr in t.find_all("tr"):
        cells = tr.find_all("td", recursive=False)
        if not cells:
            continue
        if len(cells) != len(headers):
            raise ValueError("JRA result row width mismatch")
        vals = [compact(x.get_text()) for x in cells]
        no = int(vals[ix["馬番"]])
        if no in seen or no not in expected:
            raise ValueError("JRA horse number mismatch")
        seen.add(no)
        r = expected[no]
        if vals[ix["馬名"]] != compact(r["horse_name"]):
            raise ValueError("JRA horse name mismatch")
        if no not in started:
            if vals[ix["着順"]] not in ("取消","除外"):
                raise ValueError("JRA scratch mismatch")
            continue
        if r["finish"] is not None:
            if vals[ix["着順"]] != str(r["finish"]):
                raise ValueError("JRA finish mismatch")
            m = re.fullmatch(r"(\d+):(\d{2}\.\d)", vals[ix["タイム"]])
            if not m or abs(int(m[1])*60+float(m[2])-r["seconds"]) > 0.0001:
                raise ValueError("JRA time mismatch")
        elif vals[ix["着順"]] not in ("中止","失格"):
            raise ValueError("JRA nonfinish mismatch")
        pops[no] = int(vals[ix["単勝人気"]])
    if seen != set(expected) or sorted(pops.values()) != list(range(1,len(started)+1)):
        raise ValueError("JRA full field or popularity mismatch")
    old_by_odds = {}
    new_by_odds = {}
    for i,r in started.items():
        old_by_odds.setdefault(r["final_odds"], []).append(r["final_popularity"])
        new_by_odds.setdefault(r["final_odds"], []).append(pops[i])
    if {k:sorted(v) for k,v in old_by_odds.items()} != {k:sorted(v) for k,v in new_by_odds.items()}:
        raise ValueError("JRA difference extends outside equal-odds groups")
    return dict(extra, runners=[dict(r, final_popularity=pops[r["horse_no"]])
                                if r["started"] else dict(r) for r in extra["runners"]])
