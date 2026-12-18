"""Official JRA final-race schedule and published result readiness (JST).

Use the JRA day program as a lower bound only; it is a preliminary schedule.
The actual time and ordinary confirmed payout from each final result are
required. Never use a different provider to retry a blocked request.
"""
import datetime as dt
import re
import time
import unicodedata
from contextlib import closing
from urllib.parse import urlsplit

JST = dt.timezone(dt.timedelta(hours=9))
POST_GRACE = dt.timedelta(minutes=10)
POLL_INTERVAL = dt.timedelta(minutes=5)
MAX_ROUNDS = 8
VENUE_CODES = {"札幌":"01", "函館":"02", "福島":"03", "新潟":"04",
               "東京":"05", "中山":"06", "中京":"07", "京都":"08",
               "阪神":"09", "小倉":"10"}
VENUES = "|".join(VENUE_CODES)


class SettlementPending(RuntimeError):
    def __init__(self, message, next_at=None):
        super().__init__(message)
        self.next_at = next_at


def now():
    return dt.datetime.now(JST)


def access_limited(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    msg = str(exc).lower()
    return status in (403, 429) or any(x in msg for x in
        ("http 403", "http 429", "403 client error", "429 client error",
         "アクセスを制限", "アクセスが集中", "access denied", "captcha"))


def normalized(s):
    return unicodedata.normalize("NFKC", str(s))


def compact(s):
    return re.sub(r"\s+", "", normalized(s))


def day_text(day):
    return f"{day.year}年{day.month}月{day.day}日"


def parse_schedule(text, day):
    """Read the public program's venue/time tables; fail on incomplete races."""
    from annual_policy import race_count
    flat = compact(text)
    if not re.search(re.escape(day_text(day)) + r"(?:\([^)]*\))?競馬番組", flat):
        raise SettlementPending("JRA番組表の開催日不一致")
    if access_limited(flat):
        raise RuntimeError("JRAアクセスを制限されています")
    meeting_pattern = rf"(?<!\d)(\d{{1,2}})回({VENUES})(\d{{1,2}})日"
    headers = list(re.finditer(meeting_pattern + r"レース番号レース名・条件発走時刻", flat))
    observed = set(re.findall(meeting_pattern, flat))
    if not 1 <= len(headers) <= 3 or {h.groups() for h in headers} != observed:
        raise SettlementPending("JRA開催場・番組表数不一致")
    posts = {}
    seen_venues = set()
    for i, header in enumerate(headers):
        kai, venue, meet_day = header.groups()
        kai, meet_day = int(kai), int(meet_day)
        if venue in seen_venues or not (1<=kai<=9 and 1<=meet_day<=12):
            raise SettlementPending("JRA開催識別子不一致")
        seen_venues.add(venue)
        section=flat[header.end():headers[i+1].start() if i+1<len(headers) else len(flat)]
        rows = re.findall(r"(?<!\d)(\d{1,2})レース.*?(?<!\d)(\d{1,2})時(\d{2})分", section)
        n = race_count(day, venue)
        if [int(r[0]) for r in rows] != list(range(1,n+1)):
            raise SettlementPending(f"JRA番組表の競走数不一致 {venue}")
        times=[dt.datetime.combine(day,dt.time(int(h),int(m)),tzinfo=JST) for _,h,m in rows]
        if times != sorted(set(times)):
            raise SettlementPending(f"JRA番組表の競走順序不一致 {venue}")
        rid=f"{day.year:04d}{VENUE_CODES[venue]}{kai:02d}{meet_day:02d}{n:02d}"
        posts[rid]=(venue,times[-1])
    return posts


def final_posts(day):
    """The official calendar gives planned times, not evidence of completion."""
    import requests
    from bs4 import BeautifulSoup
    url=f"https://www.jra.go.jp/keiba/calendar{day.year}/{day.year}/{day:%m}/{day:%m%d}.html"
    with requests.Session() as http:
        response=http.get(url,timeout=30)
        response.raise_for_status()
        actual_url=urlsplit(response.url)
        if (actual_url.scheme!="https" or actual_url.netloc not in ("www.jra.go.jp","jra.jp","www.jra.jp")
                or actual_url.path!=urlsplit(url).path or actual_url.query):
            raise SettlementPending("JRA番組表のURL不一致")
        soup=BeautifulSoup(response.content,"html.parser")
        return parse_schedule(soup.get_text(" ",strip=True),day)


def parse_official_final(soup, day, venue, rid):
    """Read-only sanity check of actual published final result and normal trio.
    The existing official-popularity parser uses the same JRA result table.
    A payout/result mismatch, unconfirmed or special result remains pending.
    """
    text=normalized(soup.get_text(" ",strip=True))
    flat=compact(text)
    if access_limited(flat):
        raise RuntimeError("JRAアクセスを制限されています")
    if re.search(r"未確定|審議中|想定払戻|確定前",flat):
        raise SettlementPending("JRA最終競走未確定")
    if (not re.fullmatch(r"\d{12}",rid) or rid[:4]!=str(day.year)
            or rid[4:6]!=VENUE_CODES[venue]):
        raise ValueError("JRA最終競走識別子不一致")
    meeting=f"{int(rid[6:8])}回{venue}{int(rid[8:10])}日"
    identity=re.escape(day_text(day))+r"(?:\([^)]*\))?"+re.escape(meeting)
    starts=re.findall(identity+r"発走時刻[:：](\d{1,2})時(\d{2})分",flat)
    if len(set(starts))!=1:
        raise SettlementPending("JRA確定結果の開催日・開催場・発走時刻未確認")
    n=int(rid[-2:])
    if not (re.search(identity+rf"{n}レース",flat) or f"レース結果{n}レース" in flat):
        raise SettlementPending("JRA確定結果の競走番号未確認")
    h,m=map(int,starts[0])
    post=dt.datetime.combine(day,dt.time(h,m),tzinfo=JST)
    matching=[]
    for table in soup.find_all("table"):
        thead=table.find("thead")
        if thead is None:
            continue
        headers=[compact(th.get_text()) for th in thead.find_all("th")]
        if all(k in headers for k in ("着順","馬番","馬名","タイム","単勝人気")):
            matching.append((table,headers))
    if len(matching)!=1:
        raise SettlementPending("JRA確定着順表未確認")
    table,headers=matching[0]
    rank_idx= headers.index("着順")
    horse_idx= headers.index("馬番")
    finish={}
    for tr in table.find_all("tr"):
        cells=tr.find_all("td",recursive=False)
        if not cells:
            continue
        if len(cells)!=len(headers):
            raise SettlementPending("JRA確定着順の列不一致")
        rank=compact(cells[rank_idx].get_text())
        if rank not in ("1","2","3"):
            continue
        num=compact(cells[horse_idx].get_text())
        if rank in finish or not re.fullmatch(r"(?:[1-9]|1[0-8])",num):
            raise SettlementPending("JRA最終競走の着順が特殊または不明")
        finish[rank]=int(num)
    if set(finish)!={"1","2","3"} or len(set(finish.values()))!=3:
        raise SettlementPending("JRA最終競走上位3頭未確認")
    # Whitespace separates the third horse number from the payment.
    # Check exact combo and amount; do not retain the wager data here.
    pattern=r"(?:3連複|三連複)\s*(\d{1,2})(?:\s*[-−–―]\s*|\s+)(\d{1,2})(?:\s*[-−–―]\s*|\s+)(\d{1,2})\s+([\d,]+)\s*円"
    payouts=re.findall(pattern,text)
    if len(payouts)!=1:
        raise SettlementPending("JRA最終競走3連複確定払戻未確認")
    a,b,c,amount=payouts[0]
    if (sorted(map(int,(a,b,c)))!=sorted(finish.values())
            or not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)",amount)
            or int(amount.replace(",",""))<=0):
        raise SettlementPending("JRA最終競走着順・払戻不一致")
    return post


def published_finals(day, posts):
    """Resolve published navigation tokens with the existing trusted JRA client."""
    from official_popularity import Official
    result={}
    with closing(Official()) as official:
        for rid,(venue,_) in sorted(posts.items()):
            try:
                token=official.resolve(rid,day)
                post=parse_official_final(official.page(token),day,venue,rid)
            except Exception as e:
                if access_limited(e):
                    raise
                raise SettlementPending(f"JRA最終競走確定結果未確認 {rid}: {type(e).__name__}: {str(e)[:160]}") from e
            result[rid]=(venue,post)
    if set(result)!=set(posts):
        raise SettlementPending("JRA最終競走全場確認未完了")
    return result


def verify_final(day, posts=None):
    day=dt.date.fromisoformat(str(day))
    if day!=now().date():
        raise ValueError("当日最終競走確認の開催日不一致")
    posts=final_posts(day) if posts is None else posts
    if not posts:
        raise SettlementPending("最終競走の予定未確認")
    scheduled=max(post for _,post in posts.values())
    ready=scheduled+POST_GRACE
    if now()<ready:
        raise SettlementPending(f"最終競走後の確認待ち {ready:%H:%M} JST",ready)
    actual=published_finals(day,posts)
    if set(actual)!=set(posts):
        raise SettlementPending("JRA最終競走全場確認未完了")
    latest=max(scheduled,max(post for _,post in actual.values()))
    ready=latest+POST_GRACE
    if now()<ready:
        raise SettlementPending(f"発走変更後の確認待ち {ready:%H:%M} JST",ready)
    print(f"DAY_FINAL_RESULTS_VERIFIED {day} venues={len(actual)} last={latest:%H:%M} source=JRA",flush=True)
    return actual


def wait_for_final(day):
    """Bounded retries, re-read the official schedule/results, stop on limits."""
    day=dt.date.fromisoformat(str(day))
    last_error=None
    for i in range(MAX_ROUNDS):
        try:
            return verify_final(day)
        except Exception as e:
            if access_limited(e):
                raise
            last_error=e
            if i+1==MAX_ROUNDS:
                break
            current=now()
            if current.date()!=day:
                break
            due=max(current+POLL_INTERVAL,getattr(e,"next_at",None) or current)
            if due.date()!=day:
                break
            print(f"最終競走確定待ち {day} {type(e).__name__} 次回={due:%H:%M} JST",flush=True)
            time.sleep(max(0,(due-now()).total_seconds()))
    raise SettlementPending(f"最終競走未確認・次回再試行 {day}") from last_error
