import streamlit as st


import pandas as pd


import numpy as np


import itertools


import urllib.request


import io


import re


import csv


import html


import unicodedata


import zipfile


import json


import drive_db_store


import base64


import io


import zipfile


import datetime


import calendar


import urllib.parse


import time


from urllib.error import HTTPError, URLError


COURSES = ("札幌", "函館", "福島", "新潟", "東京", "中山", "中京", "京都", "阪神", "小倉")


def clean_text(value):
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    value = html.unescape(str(value))
    value = re.sub(r"(?i)<br\s*/?>", "\n", value)
    value = re.sub(r"<[^>]+>", " ", value)
    return unicodedata.normalize("NFKC", value).replace("\u3000", " ").strip()


import functools


import zlib


def going_normalize(value):
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    value = {"稍":"稍重", "不":"不良"}.get(value, value)
    return value if value in {"良","稍重","重","不良"} else None


def _jm_name(value):
    """空欄や欠損を名前として扱わず、表記の空白だけ正規化。"""
    if value is None:return ""
    v=unicodedata.normalize("NFKC",str(value)).strip()
    if v.lower() in ("none","nan","null","-","—"):return ""
    # 出走表では減量記号や「乗替」の装飾がつく場合があるため、名前からのみ除去する。
    v = re.sub(r"^(?:騎手[:：]|乗替[:：]|乗り替わり[:：])", "", v)
    v = re.sub(r"^[☆▲△◇★◎○]+", "", v)
    v = re.sub(r"[（(](?:替|乗替|減量)[）)]$", "", v)
    v = re.sub(r"\s+", "", v)
    v = v.replace("·", ".").replace("・", ".")
    # netkeiba等では外国人騎手のイニシャルの句点が省かれることがある。
    # MデムーロとCデムーロを「デムーロ」にまとめず、必ず区別して保存する。
    v = re.sub(r"^([A-Za-z]{1,3})(?=[一-龯々ぁ-ゖァ-ヺー])", r"\1.", v)
    verified_short = {"M.デム": "M.デムーロ", "C.デム": "C.デムーロ"}
    v = verified_short.get(v, v)
    # 略称とフル表記の同一性が確認できた騎手だけ対応づける。
    if v.casefold() in {"c.ルメール", "cルメール", "ルメール"}:
        return "ルメール"
    # イニシャルの大文字・小文字を揃えるが、別の騎手のイニシャルは落とさない。
    return re.sub(r"^[a-z](?=\.)", lambda m: m.group().upper(), v)


def _jm_rider_name(value):
    name = _jm_name(value)
    if name in {"未定", "騎手未定", "騎手なし", "取消", "除外", "未取得", "データ不足"}:
        return ""
    return name if re.fullmatch(r"(?:[A-Za-z]{1,3}\.){0,2}[一-龯々ぁ-ゖァ-ヺー]{2,18}", name) else ""


def _jm_rider_from_jockey_cell(value):
    """騎手専用セル内の氏名を抽出。斤量や乗替表記を名前に混ぜない。

    姓のみの「デムーロ」はM/Cの別を確定できないため採用しない。
    行全体や馬名欄は解析対象にせず、騎手欄・騎手リンクに限定する。
    """
    direct = _jm_rider_name(value)
    if direct and direct not in {"デムーロ", "デム"}:
        return direct
    raw = unicodedata.normalize("NFKC", html.unescape(str(value or "")))
    raw = re.sub(r"[\u200b\u200e\u200f]", "", raw)
    raw = re.sub(r"^(?:騎手|騎手名|乗替|乗り替わり)\s*[:：]?\s*", "", raw)
    raw = re.sub(r"(?<=[一-龯々])\s+(?=[一-龯々])", "", raw)
    # 斤量・騎乗変更などを含むテーブルセルから、名前だけを取り出す。
    # Unicode日本語と英字イニシャルの組み合わせのみ受理する。
    pattern = r"(?<![A-Za-z一-龯々ぁ-ゖァ-ヺー])(?:[A-Za-z]{1,3}\.?)?[一-龯々ぁ-ゖァ-ヺー]{2,18}(?![A-Za-z一-龯々ぁ-ゖァ-ヺー])"
    forbidden = {"騎手", "騎手名", "斤量", "乗替", "乗り替わり", "替", "未定", "取消", "除外",
                 "未取得", "調教師", "デムーロ", "デム", "騎乗", "負担重量"}
    candidates = []
    for match in re.finditer(pattern, raw):
        name = _jm_rider_name(match.group(0))
        if name and name not in forbidden and name not in candidates:
            candidates.append(name)
    return candidates[0] if len(candidates)==1 else ""


_JM_CONFIRMED_JOCKEY_IDS = {
    "01184": "原優介",  # netkeiba騎手プロフィールで確認済み
    "00732": "幸英明",  # netkeiba騎手プロフィールで確認済み
}


_JM_JOCKEY_ID_NAME_CACHE = {}


def _jm_jockey_profile_name(jockey_id, displayed=""):
    """明示的な騎手IDに対応するプロフィール氏名を取得し、表示名と突合する。"""
    jockey_id = str(jockey_id or "")
    if not re.fullmatch(r"\d{5,6}", jockey_id):
        return ""
    name = _JM_CONFIRMED_JOCKEY_IDS.get(jockey_id, "")
    if not name:
        if jockey_id in _JM_JOCKEY_ID_NAME_CACHE:
            name = _JM_JOCKEY_ID_NAME_CACHE[jockey_id]
        else:
            # 過去の全馬は再取得せず、今回氏名が欠損した騎手だけ公式プロフィールを参照。
            # ページ取得に失敗した場合には推測せず未取得のままとする。
            name = ""
            try:
                soup = mobile_get_soup(f"https://db.netkeiba.com/jockey/{jockey_id}/", tries=1)
                for node in soup.select(".db_head_name h1, .db_head_name h2, h1"):
                    raw = unicodedata.normalize("NFKC",node.get_text(" ",strip=True))
                    raw = re.split(r"[（(]",raw, maxsplit=1)[0].strip()
                    raw = re.sub(r"\s+", "", raw)
                    candidate = _jm_rider_name(raw)
                    if candidate:
                        name = candidate
                        break
            except Exception:
                pass
            if name:
                _JM_JOCKEY_ID_NAME_CACHE[jockey_id] = name
    if not name:
        return ""
    # 出走表の短縮名を確認。無関係なプロフィールIDを組み合わせない。
    disp = unicodedata.normalize("NFKC",str(displayed or "")).strip()
    disp = re.sub(r"^[☆▲△◇★◎○]+", "", disp)
    disp = re.sub(r"\s*\(?\d{2}\.\d\)?\s*$", "", disp).strip()
    disp = re.sub(r"\s+", "", disp)
    if disp and not (name == disp or (len(disp) == 1 and name.startswith(disp))):
        return ""
    return name


def _jm_jockey_id_from_href(href):
    """出走表の騎手プロフィールへのURLから騎手IDだけ抽出する。"""
    href = html.unescape(str(href or ""))
    match = re.search(r"/jockey/(?:result/recent/)?(\d{5,6})(?:/|[?#]|$)", href)
    if not match:
        match = re.search(r"(?:[?&]|^)jockey_id=(\d{5,6})(?:[&#]|$)", href)
    return match.group(1) if match else ""


def mobile_jockey_from_shutuba_row(tr, jockey_column_index=None, header_column_count=None):
    """出馬表1行の明示された騎手列・リンクだけを使用する。馬番や馬名からは推測しない。"""
    # 最も強い根拠は騎手プロフィールへのリンク。名前と斤量の混在にも対応。
    links = tr.select('a[href*="/jockey/"], a[href*="jockey_id="]')
    # 複数の異なる騎手IDを含む行では、セルの文字を連結して誤認しない。
    ids_in_row={jid for a in links if (jid := _jm_jockey_id_from_href(a.get("href", "")))}
    if len(ids_in_row)>1:
        return "", "騎手リンクID複数・要確認"
    candidates = []
    for a in links:
        for val in (a.get_text(" ", strip=True), a.get('title'), a.get('aria-label')):
            name = _jm_rider_from_jockey_cell(val)
            if name and name not in candidates:
                candidates.append(name)
    if len(candidates)==1:
        return candidates[0], "騎手リンク"
    if len(candidates)>1:
        return "", "騎手リンクの名前が複数・要確認"

    # サイト更新で騎手リンクが外れても専用セルを解析する。
    nodes = tr.select('td.Jockey, td[class*="Jockey"], td[class*="jockey"], td[class*="Kishu"], td[class*="kishu"]')
    if jockey_column_index is not None and header_column_count is not None:
        cells = tr.find_all('td', recursive=False)
        # 列数が違う行は別構造なのでヘッダー位置を当てはめない。
        if len(cells)==header_column_count and cells[jockey_column_index] not in nodes:
            nodes.append(cells[jockey_column_index])
    for node in nodes:
        for val in (node.get_text(" ",strip=True),node.get('title'),node.get('aria-label'),node.get('data-jockey')):
            name=_jm_rider_from_jockey_cell(val)
            if name and name not in candidates:
                candidates.append(name)
    if len(candidates)==1:
        return candidates[0], "騎手専用セル"
    if len(candidates)>1:
        return "", "騎手専用セルの名前が複数・要確認"

    # 出走表では漢字1文字姓が「原」「幸」に省略されることがある。
    # 氏名の長さ制限を緩めず、同行の騎手URLのIDから本人を確認する。
    jockey_links = []
    for anchor in links:
        jid = _jm_jockey_id_from_href(anchor.get("href", ""))
        if jid:
            jockey_links.append((jid,anchor.get_text(" ",strip=True)))
    unique_ids = {jid for jid,_ in jockey_links}
    if len(unique_ids)==1:
        jid = next(iter(unique_ids))
        visible = next((t for i,t in jockey_links if i==jid and t.strip()), "")
        verified = _jm_jockey_profile_name(jid,visible)
        if verified:
            return verified, f"騎手ID照合({jid})"
        return "", f"騎手ID{jid}の氏名検証不可"
    if len(unique_ids)>1:
        return "", "騎手リンクID複数・要確認"
    return "", "騎手欄から氏名を識別できません（騎手IDなし）"


def heading_date(raw):
    # Some exported JRA headings lose the leading "2" in "2026年".
    # Only repair the exact three-digit year 026, never arbitrary years.
    normalized = clean_text(raw)
    normalized = re.sub(r"(?<!\d)026年(?=\s*\d{1,2}月)", "2026年", normalized)
    m = re.search(r"(20\d{2})年\s*(\d{1,2})月\s*(\d{1,2})日", normalized)
    if not m:
        m = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", normalized)
    if not m:
        return None
    try:
        return datetime.date(*map(int, m.groups()))
    except ValueError:
        return None


def parse_prior_history_date(value):
    """成績文字列から実開催日を取得。不明な履歴は予想に使わない。"""
    value = clean_text(value)
    m = re.search(r"(20\d{2})\s*(?:年|[-/])\s*(\d{1,2})\s*(?:月|[-/])\s*(\d{1,2})\s*日?", value)
    if not m:
        return None
    try:
        return datetime.date(*(int(x) for x in m.groups()))
    except ValueError:
        return None


def mobile_browser_session():
    import requests
    session = requests.Session()
    session.headers.update({
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.6",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    })
    return session


def mobile_get_soup(url, session=None, tries=3):
    import requests
    from bs4 import BeautifulSoup
    session = session or mobile_browser_session()
    failures = []
    for attempt in range(1, tries + 1):
        try:
            response = session.get(url, timeout=(8, 23), allow_redirects=True)
            response.raise_for_status()
            if len(response.content) < 250:
                raise RuntimeError("HTML本文が短すぎます")
            soup = BeautifulSoup(response.content, "html.parser")
            body_text = soup.get_text(" ", strip=True)[:500].lower()
            if any(t in body_text for t in ("access denied", "captcha", "アクセスが集中")):
                raise RuntimeError("提供元がアクセスを制限しています")
            return soup
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            failures.append(f"{attempt}回目 HTTP {status}")
            if status in (403, 404):
                break
        except Exception as exc:
            failures.append(f"{attempt}回目 {type(exc).__name__}: {str(exc)[:120]}")
        if attempt < tries:
            time.sleep(min(attempt * 1.0, 2.5))
    raise RuntimeError(" / ".join(failures))


def jm_public_get_soup(url):
    """外部補助サイト用の短時間アクセス。403/429は回避せずエラーとして記録。"""
    from bs4 import BeautifulSoup
    import requests
    session=mobile_browser_session()
    response=session.get(url,timeout=(4,9),allow_redirects=True)
    response.raise_for_status()
    if len(response.content)<200:
        raise RuntimeError('公開ページ本文が短すぎます')
    soup=BeautifulSoup(response.content,'html.parser')
    summary=soup.get_text(' ',strip=True)[:500].lower()
    if any(w in summary for w in ('captcha','access denied','アクセスが集中')):
        raise RuntimeError('公開サイト側のアクセス制限')
    return soup


def mobile_race_list(soup, target_date, min_race=6, max_race=12):
    """リンクだけでなく、ページ内JSON・埋込データのレースIDも検索。"""
    source = str(soup)
    ids = re.findall(r"(?:race_id(?:=|[\\\"': ]+)|[\\\"'])(20\d{10})(?:[\\\"'&]|$)", source)
    ids += re.findall(r"race_id(?:=|%3[Dd])(20\d{10})", source)
    valid = []
    for rid in dict.fromkeys(ids):
        if (rid.startswith(str(target_date.year))
                and rid[4:6] in TRIO_VENUE_CODES.values()
                and min_race <= int(rid[-2:]) <= max_race):
            valid.append(rid)
    return sorted(valid)


def mobile_schedule_venues(target_date, session):
    """JRA公式の開催日別番組表から (競馬場, 開催回, 開催日) を取得する。

    予定番組表は変更され得るため、得られたIDは後段で出走表と照合する。
    """
    url = (f"https://jra.jp/keiba/calendar{target_date.year}/"
           f"{target_date.year}/{target_date:%m}/{target_date:%m%d}.html")
    soup = mobile_get_soup(url, session=session, tries=2)
    # タグ間の空白・全角表記差を許容する。
    text = unicodedata.normalize("NFKC", soup.get_text(" ", strip=True))
    compact = re.sub(r"\s+", "", text)
    date_token = f"{target_date.year}年{target_date.month}月{target_date.day}日"
    if date_token not in compact:
        raise RuntimeError("JRA番組表の開催日を確認できません")
    venues_pattern = "|".join(COURSES)
    result = []
    for kai_s, venue, day_s in re.findall(
        rf"(?<!\d)(\d{{1,2}})回({venues_pattern})(\d{{1,2}})日", compact
    ):
        kai, day = int(kai_s), int(day_s)
        if venue in TRIO_VENUE_CODES and 1 <= kai <= 9 and 1 <= day <= 12:
            item = (venue, kai, day)
            if item not in result:
                result.append(item)
    if not result:
        raise RuntimeError("JRA番組表から開催場・回次・日次を認識できません")
    # 通常の中央競馬開催は最大3場。想定外の場合は自動生成しない。
    if len(result) > 3:
        raise RuntimeError(f"開催情報が多すぎます（{len(result)}場）")
    return result, url


MOBILE_FETCH_BUILD = "2026-11-08-verified-id-v3"


MOBILE_CONFIRMED_SESSIONS = {
    datetime.date(2026, 11, 7): (("東京", 5, 1), ("京都", 5, 1), ("福島", 3, 1)),
    datetime.date(2026, 11, 8): (("東京", 5, 2), ("京都", 5, 2), ("福島", 3, 2)),
}


def mobile_discover_race_ids(target_date, session, min_race=6, max_race=12):
    """取得一覧が空でも、確認済み開催日のID探索を妨げない。

    重要: 2026/11/08の確定開催IDはnetkeiba一覧ページより先に生成する。
    旧版は一覧が空で候補0件のまま停止したため、通信結果への依存をなくす。
    未確認日には公式番組表から開催場/回次/日次を取得し、個別ページで再検証。
    """
    log = [f"取得エンジン={MOBILE_FETCH_BUILD}"]
    sessions = MOBILE_CONFIRMED_SESSIONS.get(target_date)

    # この分岐はネットワーク通信が失敗しても必ず候補21件（3場 x 7R）を返す。
    if sessions:
        result = []
        for venue, kai, day in sessions:
            for n in range(min_race, max_race + 1):
                result.append(f"{target_date.year:04d}{TRIO_VENUE_CODES[venue]}{kai:02d}{day:02d}{n:02d}")
        log.append(f"公式開催日程確認済み：{target_date:%Y-%m-%d}、{len(sessions)}場、候補{len(result)}件")
        log.append("候補IDは出走表ページの開催日・レースID照合後に採用")
        return sorted(result), log

    from annual_policy import race_count
    # その他の日もできる限り公式の当日番組表からIDを生成する。
    # スケジュールページが利用できない場合にのみnetkeiba一覧へフォールバックする。
    try:
        sessions, schedule_url = mobile_schedule_venues(target_date, session)
        result = [
            f"{target_date.year:04d}{TRIO_VENUE_CODES[venue]}{kai:02d}{day:02d}{n:02d}"
            for venue, kai, day in sessions
            for n in range(min_race, min(max_race, race_count(target_date, venue)) + 1)
        ]
        log.append(f"JRA公式開催日程: {schedule_url}、{len(sessions)}場、候補{len(result)}件")
        return sorted(set(result)), log
    except Exception as exc:
        log.append(f"JRA公式日程から取得できず: {type(exc).__name__}: {str(exc)[:160]}")

    urls = [
        f"https://race.netkeiba.com/top/race_list.html?kaisai_date={target_date:%Y%m%d}",
        f"https://race.netkeiba.com/top/race_list.html?date={target_date:%Y%m%d}",
        f"https://race.netkeiba.com/top/race_list.html?kaisai_date={target_date:%Y%m%d}&kaisai_id=",
    ]
    found_ids = set()
    for url in urls:
        try:
            soup = mobile_get_soup(url, session=session, tries=2)
            found = mobile_race_list(soup, target_date, min_race, max_race)
            found_ids.update(found)
            log.append(f"{url} 候補{len(found)}件")
        except Exception as exc:
            log.append(f"{url} {type(exc).__name__}: {str(exc)[:120]}")
        if found_ids:
            break
    return sorted(found_ids), log


def mobile_validate_race_page(soup, rid, target_date):
    """別日への転送や無関係なレースを除外。日付の検証ができない場合は採用しない。"""
    metadata = " ".join(x.get_text(" ", strip=True) for x in soup.select(
        ".RaceData01, .RaceData02, .RaceData03, .RaceList_DateList, .RaceName, .RaceData"))
    raw = str(soup)
    expected = target_date.strftime("%Y%m%d")
    date_tokens = [expected, target_date.strftime("%Y/%m/%d"), target_date.strftime("%Y-%m-%d"),
                   f"{target_date.year}年{target_date.month}月{target_date.day}日"]
    if not any(token in raw or token in metadata for token in date_tokens):
        raise RuntimeError("ページ内で対象開催日を検証できません（別日・HTML変更の可能性）")
    # ページに別レースIDが明記されている場合は誤取得を防ぐ。
    canonical = soup.select_one('link[rel="canonical"]')
    if canonical:
        match = re.search(r"race_id=(20\d{10})", canonical.get("href", ""))
        if match and match.group(1) != rid:
            raise RuntimeError(f"別レースへの転送: {match.group(1)}")
    return True


def mobile_race_surface(soup):
    # 出走表のレース条件欄だけを使う。ページ全文の芝・ダート混在は使わない。
    selectors = (".RaceData01", ".RaceData02", ".RaceData03", ".RaceData", ".race_data")
    metadata = " ".join(
        el.get_text(" ", strip=True)
        for sel in selectors for el in soup.select(sel)
    )
    normalized = unicodedata.normalize("NFKC", metadata)
    patterns = [
        (r"(?:ダート|ダ)\s*([0-9]{3,4})\s*m?", "ダート"),
        (r"(?:芝)\s*([0-9]{3,4})\s*m?", "芝"),
        (r"(?:障害|障)\s*([0-9]{3,4})\s*m?", "障害"),
        (r"([0-9]{3,4})\s*(?:m|メートル)\s*[（(]\s*(ダート|芝|障害)", "逆順"),
    ]
    found = []
    for pattern, label in patterns:
        for m in re.finditer(pattern, normalized):
            surface = m.group(2) if label == "逆順" else label
            found.append((surface, int(m.group(1))))
    if not found:
        return "不明", None, metadata
    surfaces = {a for a, _ in found}
    if len(surfaces) != 1:
        return "不明", None, metadata
    surface = found[0][0]
    distances = {distance for s, distance in found if s == surface}
    if len(distances) != 1:
        return "不明", None, metadata
    return surface, distances.pop(), metadata


def mobile_visible_text(node):
    return node.get_text(" ", strip=True) if node else ""


def mobile_number(value, lo=1, hi=18):
    text = unicodedata.normalize("NFKC", str(value)).strip()
    m = re.fullmatch(r"\d{1,3}", text)
    if m:
        n = int(text)
        return n if lo <= n <= hi else None
    return None


GOING_JRA_ORIGIN = "https://www.jra.go.jp"


GOING_TOKEN = r"(稍重|不良|良|重|稍|不)(?![一-龯ぁ-んァ-ン])"


def going_netkeiba_card(soup):
    surface, _, _ = mobile_race_surface(soup)
    if surface != "ダート":
        return None
    text = " / ".join(unicodedata.normalize("NFKC", x.get_text(" ",strip=True))
                      for x in soup.select(".RaceData01"))
    if not text or re.search(r"予報|予想|見込み",text):
        return None
    found={going_normalize(v) for v in re.findall(
        r"(?:ダート(?:馬場(?:状態)?)?|馬場(?:状態)?)[ \t:：]*"+GOING_TOKEN,text)}
    for field in text.split("/"):
        # 新しい表示では、ダート馬場が項目名なしの「/ 稍 /」で掲載される。
        label = going_normalize(field)
        if label:
            found.add(label)
    return found.pop() if len(found)==1 else None


def recover_past_going(race, day, checked, session):
    """既存の出馬表の欠損馬場を、発走後の同一レースの出馬表で補う。"""
    dated_race = dict(race, race_date=day)
    rid = trio_race_id(dated_race)
    if (not rid or race.get("target_going") or not race.get("is_dirt_race")
            or trio_snapshot_kind(dated_race, checked) != "発走時刻以降・事後参考"):
        return False
    url = f"https://race.netkeiba.com/race/shutuba.html?race_id={rid}"
    soup = mobile_get_soup(url, session=session, tries=1)
    mobile_validate_race_page(soup, rid, day)
    surface, distance, _ = mobile_race_surface(soup)
    label = going_netkeiba_card(soup)
    if surface != "ダート" or distance != race.get("target_distance") or not label:
        return False
    race.update(target_going=label, going_source="netkeiba 出馬表（事後確認）",
                going_source_url=url, going_checked_at=checked.isoformat(timespec="seconds"))
    return True


def going_netkeiba_track(soup, day, checked):
    """開催日と競馬場コードを持つ天候サマリリンクを各パネルの識別にだけ使う。
    取得する値は「馬場」の明示値。風雨は読まない。芝・ダート両パネルが特定できる時のみ採用。
    """
    by_course={}
    status_rx=re.compile(r"馬場\s*[:：]\s*"+GOING_TOKEN+
                         r"\s*(?:([A-E])\s*コース\s*)?(\d{1,2})\s*:\s*(\d{2})\s*現在")
    for link in soup.select('a[href*="weather_summary.html"]'):
        q=urllib.parse.parse_qs(urllib.parse.urlsplit(link.get("href","")).query)
        code=(q.get("jyo_cd") or [""])[0]
        if q.get("kaisai_date")!=[day.strftime("%Y%m%d")] or code not in TRIO_VENUE_CODES.values():
            continue
        for parent in list(link.parents)[:8]:
            txt=unicodedata.normalize("NFKC",parent.get_text(" ",strip=True))
            if len(txt)>3300:
                break
            matches=list(status_rx.finditer(txt))
            if not matches:
                continue
            if len(matches)!=1:
                break
            m=matches[0]
            hh,mm=int(m.group(3)),int(m.group(4))
            prefix=txt[max(0,m.start()-38):m.start()]
            if hh>23 or mm>59 or re.search(r"予報|予想|見込み",prefix):
                break
            at=datetime.datetime.combine(day,datetime.time(hh,mm),tzinfo=TRIO_JST)
            if at>checked:
                break
            by_course.setdefault(code,set()).add((m.group(2) or "",going_normalize(m.group(1)),at))
            break
    result={}
    for code,values in by_course.items():
        # 同じ場の芝（コース記号あり）とダート（なし）を別々に確認した場合だけ。
        if not any(track for track,_,_ in values):
            continue
        dirt=[(label,at) for track,label,at in values if not track and label]
        if dirt:
            latest=max(at for _,at in dirt)
            labels={label for label,at in dirt if at==latest}
            if len(labels)==1:
                result[code]=(labels.pop(),latest.isoformat())
    return result


def going_jra_links(soup, endpoint):
    """サイトが掲載するCNAMEだけを使う。チェックサムの推測はしない。"""
    path="/JRADB/"+endpoint+".html"
    out={}
    for a in soup.select("a[href], a[onclick]"):
        href=a.get("href","")
        parsed=urllib.parse.urlsplit(urllib.parse.urljoin(GOING_JRA_ORIGIN,href))
        value=None
        if parsed.hostname in ("www.jra.go.jp","jra.go.jp") and parsed.path==path:
            value=(urllib.parse.parse_qs(parsed.query).get("CNAME") or [None])[0]
        if not value:
            m=re.search(re.escape(path)+r"""['"]\s*,\s*['"]([a-zA-Z0-9]+/[0-9a-fA-F]{2})['"]""",
                        " ".join((href,a.get("onclick",""))))
            value=m.group(1) if m else None
        if value and re.fullmatch(r"[a-zA-Z0-9]+/[0-9a-fA-F]{2}",value):
            out[value]=a.get_text(" ",strip=True)
    return out


def going_jra_url(endpoint, cname):
    return GOING_JRA_ORIGIN+"/JRADB/"+endpoint+".html?"+urllib.parse.urlencode({"CNAME":cname},safe="/")


def going_jra_card(soup, race, rid):
    day=race["race_date"]
    meeting=rf"(?:第)?0?{int(rid[6:8])}回\s*{re.escape(race['course'])}\s*(?:第)?0?{int(rid[8:10])}日"
    expected_no=int(rid[-2:])
    headers=[unicodedata.normalize("NFKC",n.get_text(" ",strip=True)) for n in soup.select("h1")]
    if not any(parse_prior_history_date(line)==day and re.search(meeting,line)
               and re.search(rf"(?<!\d){expected_no}\s*レース",line) for line in headers):
        return None
    # 馬柱中の過去走馬場を読まない。レースの見出しから現在のコース情報までに限定。
    text=unicodedata.normalize("NFKC",soup.get_text(" ",strip=True))
    context=re.search(day.strftime("%Y年")+rf"0?{day.month}月0?{day.day}日[^0-9]{{0,16}}"+meeting+
                      r"\s*発走時刻.{0,460}?コース\s*[:：][^。]{0,45}?(?:ダート|芝)",text)
    if not context or not re.search(r"コース\s*[:：][^。]{0,42}?ダート",context.group()):
        return None
    info=context.group().split("コース",1)[0]
    found={going_normalize(v) for v in re.findall(r"ダート(?:馬場(?:状態)?)?\s*[:：]?\s*"+GOING_TOKEN,info)}
    return found.pop() if len(found)==1 else None


def going_jra_notice(soup, venue, day, checked):
    # 指定日と場名を結び付けられる行/見出しだけ。時刻付きなら受信時刻より未来は不採用。
    venue_rx=r"(?<![一-龯])"+re.escape(venue)+r"(?:競馬場|競馬|(?=\s|$)|\d{1,2}日)"
    records=[]
    for table in soup.select("table"):
        context=[]
        for node in table.find_all_previous(["h1","h2","h3","h4"],limit=6):
            txt=unicodedata.normalize("NFKC",node.get_text(" ",strip=True))
            context.append(txt)
            if parse_prior_history_date(txt):
                break
        col=None
        for tr in table.find_all("tr"):
            cells=[unicodedata.normalize("NFKC",a.get_text(" ",strip=True))
                   for a in tr.find_all(["th","td"],recursive=False)]
            if not cells:
                continue
            if any(x in {"ダート","ダート馬場"} for x in cells):
                col=next(i for i,x in enumerate(cells) if x in {"ダート","ダート馬場"})
                continue
            line=" ".join(cells)
            places={v for v in COURSES if re.search(r"(?<![一-龯])"+re.escape(v)+r"(?:競馬(?:場)?|\s|$|(?:第)?\d{1,2}日)",line)}
            if (places and places!={venue}) or (not places and not any(re.search(venue_rx,x) for x in context[:2])):
                continue
            explicit_day=parse_prior_history_date(line)
            nearby_day=next((parse_prior_history_date(x) for x in context if parse_prior_history_date(x)),None)
            if (explicit_day or nearby_day)!=day or re.search(r"予報|予想|見込み",line):
                continue
            if col is not None and col<len(cells):
                field=cells[col]
                match=re.match(GOING_TOKEN,field)
            else:
                match=re.search(r"ダート(?:馬場)?[ :：]*"+GOING_TOKEN,line)
            if not match:
                continue
            label=going_normalize(match.group(1))
            tm=re.search(r"(?<!\d)(\d{1,2})(?:時|:)(\d{2})(?:分)?\s*(?:現在|発表|更新)",line)
            stamp=None
            if tm:
                hh,mm=map(int,tm.groups())
                if hh>23 or mm>59:
                    continue
                stamp=datetime.datetime.combine(day,datetime.time(hh,mm),tzinfo=TRIO_JST)
                if stamp>checked:
                    continue
            records.append((label,stamp))
    timed=[(v,t) for v,t in records if t]
    if timed:
        latest=max(t for _,t in timed)
        labels={v for v,t in timed if t==latest}
        return (labels.pop(),latest.isoformat()) if len(labels)==1 else (None,None)
    labels={v for v,_ in records}
    return (labels.pop(),None) if len(labels)==1 else (None,None)


def going_jra_site(venue_races, checked):
    """開催お知らせの当日値、次に公式出馬表。全件失敗しても取得本体は続ける。"""
    from concurrent.futures import ThreadPoolExecutor
    day=checked.date()
    out={}
    jobs=[]
    menu=jm_public_get_soup(GOING_JRA_ORIGIN+"/keiba/")
    try:
        notice_key=next((key for key,name in going_jra_links(menu,"accessI").items() if "開催お知らせ" in name),None)
        if notice_key:
            url=going_jra_url("accessI",notice_key)
            note=jm_public_get_soup(url)
            for v,races in venue_races.items():
                label, stamp=going_jra_notice(note,v,day,datetime.datetime.now(TRIO_JST))
                if label:
                    for rid,race in races:
                        out[rid]=(label,"JRA 開催お知らせ",stamp,url,datetime.datetime.now(TRIO_JST))
    except Exception:
        pass
    pending={venue:[(rid,r) for rid,r in rs if rid not in out] for venue,rs in venue_races.items()}
    if not any(pending.values()):
        return out
    try:
        card_links=going_jra_links(menu,"accessD")
        entry=next((key for key,name in card_links.items() if name.strip()=="出馬表"),None)
        if not entry:
            return out
        listing=jm_public_get_soup(going_jra_url("accessD",entry))
        card_links.update(going_jra_links(listing,"accessD"))
    except Exception:
        return out
    for venue, races in pending.items():
        if not races:
            continue
        rid0=races[0][0]
        race_key=re.compile(r"^pw\d{2}dde\d{2}"+rid0[4:6]+rid0[:4]+rid0[6:10]+
                            r"(\d{2})"+day.strftime("%Y%m%d")+r"/",re.I)
        meeting_key=re.compile(r"^pw\d{2}drl\d{2}"+rid0[4:6]+rid0[:4]+rid0[6:10]+
                               day.strftime("%Y%m%d")+r"/",re.I)
        if not any(race_key.match(k) for k in card_links):
            matching=[k for k,t in card_links.items() if meeting_key.match(k)]
            # 回次・日次の表記だけで日付不明のリンクを選ばない。
            if matching:
                try:
                    meet=jm_public_get_soup(going_jra_url("accessD",matching[0]))
                    card_links.update(going_jra_links(meet,"accessD"))
                except Exception:
                    pass
        keys={int(m.group(1)):k for k in card_links if (m:=race_key.match(k))}
        # 公式出馬表はそのレースにだけ適用。別Rの馬場を無条件で流用しない。
        for rid,race in races:
            key=keys.get(int(rid[-2:]))
            if not key:
                continue
            jobs.append((rid,race,going_jra_url("accessD",key)))
    def fetch(job):
        rid,race,url=job
        try:
            card=jm_public_get_soup(url)
            label=going_jra_card(card,race,rid)
            return rid,(label,"JRA 出馬表",None,url,datetime.datetime.now(TRIO_JST)) if label else None
        except Exception:
            return rid,None
    with ThreadPoolExecutor(max_workers=3) as pool:
        for rid,reading in pool.map(fetch,jobs):
            if reading:
                out[rid]=reading
    return out


def _going_observed_datetime(value):
    """Parse JRA/netkeiba/persisted timestamps to aware JST datetime, never by string order."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=TRIO_JST)
    return stamp.astimezone(TRIO_JST)


def _going_not_older(new_value, existing_value):
    """Preserve a trusted existing observation if either timestamp is invalid."""
    if not existing_value:
        return _going_observed_datetime(new_value) is not None
    new_stamp = _going_observed_datetime(new_value)
    old_stamp = _going_observed_datetime(existing_value)
    return new_stamp is not None and old_stamp is not None and new_stamp >= old_stamp


def going_apply(race, reading):
    if not reading:
        return False
    label, source, observed, url, checked=reading
    previous = race.get("going_observed_at")
    if previous and (not observed or not _going_not_older(observed, previous)):
        return False
    if observed and _going_observed_datetime(observed) is None:
        return False
    if (not going_normalize(label) or not race.get("is_dirt_race") or
            race.get("race_date")!=checked.date() or trio_snapshot_kind(race,checked)!="発走前取得"):
        return False
    race.update(target_going=going_normalize(label),going_source=source,
                going_observed_at=_going_observed_datetime(observed).isoformat() if observed else None,
                going_checked_at=checked.isoformat(timespec="seconds"),going_source_url=url)
    return True


def going_update_races(races, refetch_netkeiba=False):
    from concurrent.futures import ThreadPoolExecutor
    checked=datetime.datetime.now(TRIO_JST)
    by_venue={}
    for race in races:
        if (race.get("is_dirt_race") and race.get("race_date")==checked.date() and
                trio_snapshot_kind(race,checked)=="発走前取得" and (rid:=trio_race_id(race))):
            by_venue.setdefault(race.get("course"),[]).append((rid,race))
    candidates=[(rid,r) for rs in by_venue.values() for rid,r in rs]
    if not candidates:
        return {"eligible":0,"confirmed":0,"refreshed":0,"detail":"当日・発走前で時刻を確認できる対象レースなし"}
    try:
        jra=going_jra_site(by_venue,checked)
    except Exception:
        jra={}
    updated=0
    track={}
    # netkeibaの当日馬場欄は公式値がない場合、または時刻付き公表値が更新されたかの照合に使用。
    if any(rid not in jra or jra[rid][2] for rid,r in candidates):
        track_url=f"https://race.netkeiba.com/race/track.html?kaisai_date={checked:%Y%m%d}"
        try:
            track_soup=jm_public_get_soup(track_url)
            track=going_netkeiba_track(track_soup,checked.date(),datetime.datetime.now(TRIO_JST))
        except Exception:
            pass
    applied=set()
    for rid,r in candidates:
        reading=jra.get(rid)
        backup=track.get(rid[4:6])
        if backup and (not reading or (reading[2] and
                    _going_observed_datetime(backup[1]) is not None and
                    _going_observed_datetime(reading[2]) is not None and
                    _going_observed_datetime(backup[1]) > _going_observed_datetime(reading[2]))):
            # JRAとnetkeibaの公表時刻は同じ日時型で比較。古い値を上書きしない。
            race_observed = r.get("going_observed_at")
            if _going_not_older(backup[1], race_observed):
                reading=(backup[0],"netkeiba 当日ダート馬場",backup[1],track_url,datetime.datetime.now(TRIO_JST))
        if going_apply(r,reading):
            updated+=1
            applied.add(rid)
    if refetch_netkeiba:
        def fetch(item):
            rid,race=item
            if rid in applied or trio_snapshot_kind(race,datetime.datetime.now(TRIO_JST))!="発走前取得":
                return None
            url=f"https://race.netkeiba.com/race/shutuba.html?race_id={rid}"
            try:
                s=jm_public_get_soup(url)
                mobile_validate_race_page(s,rid,checked.date())
                label=going_netkeiba_card(s)
                return (label,"netkeiba 出馬表",None,url,datetime.datetime.now(TRIO_JST)) if label else None
            except Exception:
                return None
        missing=[(rid,r) for rid,r in candidates if rid not in applied]
        with ThreadPoolExecutor(max_workers=3) as pool:
            for (_,r),reading in zip(missing,pool.map(fetch,missing)):
                if not reading:
                    continue
                # 過去に確認した公式値を、時刻不明の別サイトの異なる値では上書きしない。
                if (str(r.get("going_source","")).startswith("JRA") or r.get("going_observed_at")) and r.get("target_going")!=reading[0]:
                    continue
                updated+=int(going_apply(r,reading))
    confirmed=sum(bool(r.get("target_going") and r.get("going_source")) for _,r in candidates)
    return {"eligible":len(candidates),"confirmed":confirmed,"refreshed":updated}


def mobile_parse_shutuba(soup, rid, target_date):
    venue = next((name for name, code in TRIO_VENUE_CODES.items() if code == rid[4:6]), None)
    if not venue:
        raise ValueError("競馬場コードが不明")
    surface, distance, race_metadata = mobile_race_surface(soup)
    course_title_node = soup.select_one(".RaceName")
    race_title = mobile_visible_text(course_title_node).strip() or f"{int(rid[-2:])}R"
    race_num = int(rid[-2:])
    text = unicodedata.normalize("NFKC", " ".join(
        mobile_visible_text(soup.select_one(sel))
        for sel in (".RaceData01", ".RaceData02", ".RaceData03")
    ))
    start_m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})\s*発走", text)
    if not start_m:
        start_m = re.search(r"発走\s*(\d{1,2}):(\d{2})", text)
    start_text = (f"発走時刻：{int(start_m.group(1))}時{int(start_m.group(2))}分" if start_m else "発走時刻不明")
    heading = (f"{target_date.year}年{target_date.month}月{target_date.day}日 "
               f"第{int(rid[6:8])}回{venue}第{int(rid[8:10])}日 {start_text} "
               f"{race_num}R {surface}{distance if distance else ''}m")
    race = {
        "course": venue, "race_no": race_num, "race_title": race_title,
        "race_name": f"{venue} {race_num}R {race_title}",
        "race_date": target_date, "heading_raw": heading,
        "race_info": [race_metadata], "sheet_name": "スマホ直接取得(netkeiba)",
        "identified": True, "netkeiba_race_id": rid, "horses": [],
        "is_dirt_race": surface == "ダート", "surface_conflict": surface == "不明",
        "surface_diagnostic": race_metadata[:240], "target_distance": distance,
        "target_going": None,
        "horse_numbers_unverified": False,
        "除外した当日以降の履歴": 0, "除外した日付不明履歴": 0,
    }
    if surface == "ダート":
        race["target_going"] = going_netkeiba_card(soup)
        race["going_source"] = "netkeiba 出馬表"
    if surface != "ダート":
        return race, [], "芝・障害のため対象外" if surface != "不明" else "コース条件不明"
    table = soup.select_one("table.ShutubaTable, table.RaceTable01")
    if table is None:
        raise RuntimeError("出走表テーブルが取得できません（アクセス制限・HTML変更の可能性）")
    entrants = []
    problems = []
    rows = table.select("tbody tr") or table.select("tr")
    # 見出しに騎手欄がある場合、classのないセルも列番号で照合する。
    weight_col_index=None
    jockey_col_index=None
    jockey_header_cell_count=None
    for head in table.select('thead tr'):
        cols=head.find_all(['td','th'],recursive=False)
        header_names=[re.sub(r"\s+","",x.get_text(" ",strip=True)) for x in cols]
        if "斤量" in header_names:
            weight_col_index=header_names.index("斤量")
        indices=[i for i,nm in enumerate(header_names) if nm in ('騎手','騎手名','騎手(斤量)','騎手（斤量）')]
        if len(indices)==1 and len(cols)>=8:
            jockey_col_index=indices[0]
            jockey_header_cell_count=len(cols)
            break
    for tr in rows:
        horse_link = tr.select_one('a[href*="/horse/"]')
        if horse_link is None:
            continue
        href = horse_link.get("href", "")
        hm = re.search(r"/horse/(\d{8,12})", href)
        if not hm:
            problems.append("馬IDなし")
            continue
        horse_id = hm.group(1)
        name = mobile_visible_text(horse_link)
        node = tr.select_one("td.Umaban, td[class*='Umaban']")
        horse_number = mobile_number(mobile_visible_text(node)) if node else None
        if horse_number is None:
            # 馬番を行番号から推定しない。
            problems.append(f"馬番未確定:{name}")
            continue
        odds = None
        for selector in ("td.Odds", "td[class*='Odds']", "td.Popular", "td[class*='Popular']"):
            cell = tr.select_one(selector)
            if cell:
                m = re.search(r"(?<!\d)(\d+\.\d+)(?!\d)", mobile_visible_text(cell))
                if m:
                    odds = float(m.group(1))
                    break
        popularity = None
        for selector in ("td.Ninki", "td[class*='Ninki']", "td.Rank", "[class*='NinkiRank']"):
            cell = tr.select_one(selector)
            if cell:
                m = re.search(r"(?:^|\s)(\d{1,2})(?:番人気)?(?:\s|$)", mobile_visible_text(cell))
                if m:
                    popularity = mobile_number(m.group(1))
                    break
        jockey_now, jockey_source = mobile_jockey_from_shutuba_row(tr,jockey_col_index,jockey_header_cell_count)
        if not jockey_now:
            problems.append(f"騎手名未取得:{horse_number}番 {name}（{jockey_source}）")
        active = not bool(re.search(r"取消|除外", tr.get_text(" ", strip=True)))
        sex_age = re.search(r"([牡牝セ騸])\s*(\d+)", mobile_visible_text(tr.select_one("td.Barei,td.HorseInfo span.Barei")))
        if not sex_age:
            sex_age = re.search(r"(?:^|\s)([牡牝セ騸])\s*(\d+)(?:\s|$)", tr.get_text(" ", strip=True))
        cells = tr.find_all("td",recursive=False)
        weight_cell = cells[weight_col_index] if weight_col_index is not None and len(cells)==jockey_header_cell_count else tr.select_one("td.JockeyWeight,td.Kinryo,td.Txt_C.Barei + td")
        weight_match = re.fullmatch(r"[▲△☆★◇]?\s*(\d{2}(?:\.\d+)?)", unicodedata.normalize("NFKC",mobile_visible_text(weight_cell)))
        rider_ids = {_jm_jockey_id_from_href(a['href']) for a in tr.select('a[href*="/jockey/"],a[href*="jockey_id="]')} - {None,""}
        entrants.append({
            "active":active, "age":int(sex_age[2]) if sex_age else None, "sex":sex_age[1] if sex_age else None,
            "weight":float(weight_match[1]) if weight_match and 40<=float(weight_match[1])<=70 else None,
            "jockey_id":next(iter(rider_ids)) if len(rider_ids)==1 else None,
            "レースID":rid, "開催日":target_date.isoformat(), "馬番":horse_number,
            "馬名":name, "馬ID":horse_id, "オッズ":odds, "人気":popularity,
            "騎手":jockey_now, "騎手取得元":jockey_source,
        })
    if not entrants:
        raise RuntimeError("出走表から有効な馬番・馬名・馬IDを取得できません")
    nums = [row["馬番"] for row in entrants]
    if len(nums) != len(set(nums)):
        problems.append("馬番重複")
    official_match = re.search(r"(\d{1,2})\s*頭", unicodedata.normalize("NFKC", race_metadata))
    if official_match and len(entrants) != int(official_match.group(1)):
        problems.append(f"頭数不一致:{len(entrants)}/{official_match.group(1)}")
    race["jockey_missing_horses"] = [r["馬名"] for r in entrants if not r.get("騎手")]
    if any(x.startswith(("馬IDなし", "馬番未確定", "馬番重複", "頭数不一致")) for x in problems):
        race["horse_numbers_unverified"] = True
    return race, entrants, "; ".join(problems)


def race_key(date, race):
    return f"{date.isoformat()}_{race['course']}_{int(race['race_no']):02d}R"


TRIO_VENUE_CODES = {
    "札幌":"01", "函館":"02", "福島":"03", "新潟":"04", "東京":"05",
    "中山":"06", "中京":"07", "京都":"08", "阪神":"09", "小倉":"10"
}


TRIO_JST = datetime.timezone(datetime.timedelta(hours=9))


def trio_race_id(race):
    """JRA開催見出しの回次・日次・開催場から12桁netkeiba IDを作る。推測補完しない。"""
    date = race.get("race_date")
    if not isinstance(date, datetime.date):
        return None
    official_id = race.get("netkeiba_race_id")
    if official_id is not None:
        rid = str(official_id)
        venue = str(race.get("course", ""))
        if (re.fullmatch(r"20\d{10}", rid) and rid[:4] == str(date.year)
                and TRIO_VENUE_CODES.get(venue) == rid[4:6]
                and int(rid[-2:]) == int(race.get("race_no", 0))):
            return rid
        return None
    heading = unicodedata.normalize("NFKC", str(race.get("heading_raw", "")))
    heading = re.sub(r"\s+", "", heading)
    venue = str(race.get("course") or "")
    number = race.get("race_no")
    if venue not in TRIO_VENUE_CODES or not number:
        return None
    m = re.search(r"(?:第)?(\d{1,2})回" + re.escape(venue) + r"(?:第)?(\d{1,2})日", heading)
    if not m:
        return None
    kai, day = map(int, m.groups())
    if not (1 <= kai <= 9 and 1 <= day <= 12 and 1 <= int(number) <= 12):
        return None
    heading_day = heading_date(heading)
    if heading_day is not None and heading_day != date:
        return None
    return f"{date.year:04d}{TRIO_VENUE_CODES[venue]}{kai:02d}{day:02d}{int(number):02d}"


def trio_combo_key(raw):
    """3連複の組合せキーを (馬番, 馬番, 馬番) に正規化する。"""
    s = unicodedata.normalize("NFKC", str(raw)).strip()
    if re.fullmatch(r"\d{6}", s):
        vals = [int(s[i:i+2]) for i in (0, 2, 4)]
    elif re.fullmatch(r"[1-9]{3}", s):
        vals = [int(v) for v in s]
    else:
        parts = re.split(r"[-_/：:,\s]+", s)
        if len(parts) != 3 or not all(re.fullmatch(r"\d{1,2}", p) for p in parts):
            return None
        vals = [int(p) for p in parts]
    if len(set(vals)) != 3 or any(not (1 <= n <= 18) for n in vals):
        return None
    return tuple(sorted(vals))


def trio_parse_payload(payload):
    """公式人気として返された整数のみを格納する。人気が無い時はNone。"""
    if not isinstance(payload, dict):
        raise ValueError("オッズの返答がJSONオブジェクトではありません")
    if str(payload.get("status", "")).lower() in ("ng", "error", "fail"):
        raise ValueError("オッズ提供元が取得失敗を返しました")
    block = payload.get("data")
    if not isinstance(block, dict):
        raise ValueError("オッズデータ領域がありません")
    groups = block.get("odds")
    group = groups.get("7", groups.get(7)) if isinstance(groups, dict) else None
    if not isinstance(group, dict) or not group:
        raise ValueError("3連複のオッズがありません（未発売または取得制限）")
    data = {}
    for key, item in group.items():
        combo = trio_combo_key(key)
        if combo is None or not isinstance(item, (list, tuple)) or not item:
            continue
        try:
            odds = float(str(item[0]).replace(",", ""))
            if not (0 < odds < 1000000) or not np.isfinite(odds):
                continue
        except (ValueError, TypeError):
            continue
        popularity = None
        if len(item) >= 3 and re.fullmatch(r"\d{1,4}", str(item[2]).strip()):
            n = int(str(item[2]).strip())
            if 1 <= n <= 816:  # 最大18頭の3連複全通り
                popularity = n
        data[combo] = {"odds": odds, "popularity": popularity}
    if not data:
        raise ValueError("3連複の組合せ・オッズ形式が読み取れません")
    return data, block.get("official_datetime", "")


def _fetch_odds_payload(rid, bet_type):
    if not re.fullmatch(r"20\d{10}", str(rid)):
        raise ValueError("レースID形式が不正です")
    params = urllib.parse.urlencode({
        "pid":"api_get_jra_odds", "race_id":rid, "type":bet_type, "action":"init",
        "sort":"odds", "compress":"0", "output":"json"
    })
    url = "https://race.netkeiba.com/api/api_get_jra_odds.html?" + params
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Accept":"application/json, text/javascript, */*",
        "Referer": f"https://race.netkeiba.com/odds/index.html?race_id={rid}&type=b{bet_type}",
    })
    with urllib.request.urlopen(req, timeout=12) as response:
        raw = response.read(3 * 1024 * 1024)
        if len(raw) >= 3 * 1024 * 1024:
            raise ValueError("オッズAPIの応答が大きすぎます")
    content = raw.decode("utf-8-sig", errors="replace").strip()
    if not content.startswith("{"):
        jm = re.fullmatch(r"[a-zA-Z_$][\w$]*\((.*)\)\s*;?", content, re.S)
        if jm:
            content = jm.group(1)
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        raise ValueError("JSONではない応答です。アクセス制限や仕様変更の可能性があります")
    return payload


def trio_fetch_race(rid):
    return trio_parse_payload(_fetch_odds_payload(rid, "7"))


def win_fetch_race(rid):
    payload = _fetch_odds_payload(rid, "1")
    if not isinstance(payload, dict) or str(payload.get("status", "")).lower() in ("ng", "error", "fail"):
        raise ValueError("単勝オッズの取得に失敗しました")
    block = payload.get("data")
    groups = block.get("odds") if isinstance(block, dict) else None
    group = groups.get("1") if isinstance(groups, dict) else None
    result = {}
    for raw_number, item in (group.items() if isinstance(group, dict) else ()):
        number = mobile_number(raw_number)
        if number is None or not isinstance(item, (list, tuple)) or not item:
            continue
        try:
            odds = float(item[0])
        except (ValueError, TypeError):
            continue
        if 0 < odds <= 100000:
            popularity = mobile_number(item[2]) if len(item) > 2 else None
            result[number] = {"odds": odds, "popularity": popularity}
    if not result:
        raise ValueError("有効な単勝オッズがありません（発売前・提供停止の可能性）")
    return result, block.get("official_datetime", "")


def race_post_time(race):
    m = re.search(r"発走時刻\s*[:：]\s*(\d{1,2})時\s*(\d{1,2})分", str(race.get("heading_raw", "")))
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return datetime.time(hour, minute)


def trio_snapshot_kind(race, fetched_at):
    """発走前取得かどうか。不明・発走後は事前データとして利用しない。"""
    d = race.get("race_date")
    if not isinstance(d, datetime.date):
        return "開催日不明・検証対象外"
    post_time = race_post_time(race)
    if post_time is None:
        return "発走時刻不明・参考"
    start = datetime.datetime.combine(d, post_time, tzinfo=TRIO_JST)
    return "発走前取得" if fetched_at < start else "発走時刻以降・事後参考"


def result_prediction_target(key, prediction):
    """保存された予想の開催日・場・Rを厳密に照合する。"""
    date_text = prediction.get("race_date")
    venue = prediction.get("course")
    if not isinstance(date_text, str) or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", date_text):
        raise ValueError("保存予想の開催日を確認できません。")
    day = datetime.date.fromisoformat(date_text)
    race_no = int(prediction.get("race_no") or 0)
    if venue not in TRIO_VENUE_CODES or not 1 <= race_no <= 12 or key != race_key(day, prediction):
        raise ValueError("保存予想の競馬場・レース番号を確認できません。")
    return day, venue, race_no


def result_provider_id(key, prediction, races):
    day, venue, race_no = result_prediction_target(key, prediction)
    prefix = f"{day.year:04d}{TRIO_VENUE_CODES[venue]}"
    rid = prediction.get("netkeiba_race_id")
    if rid:
        rid = str(rid)
        if not re.fullmatch(r"20\d{10}", rid) or not rid.startswith(prefix) or int(rid[-2:]) != race_no:
            raise ValueError("保存予想とレースIDが一致しません。")
        return rid
    loaded = {rid for race in races
              if (race.get("race_date"), race.get("course"), race.get("race_no")) == (day, venue, race_no)
              and race.get("is_dirt_race") and not race.get("surface_conflict")
              and (rid := trio_race_id(race))}
    if len(loaded) == 1:
        return loaded.pop()
    # 古い確定予想はID未保存の場合がある。JRA日程の同日・同場からのみIDを解決する。
    sessions = MOBILE_CONFIRMED_SESSIONS.get(day)
    if not sessions:
        sessions, _ = mobile_schedule_venues(day, mobile_browser_session())
    meetings = {(kai, session) for place, kai, session in sessions if place == venue}
    if len(meetings) != 1:
        raise ValueError("JRA開催日程と一致する開催を１件に特定できません。")
    kai, session = meetings.pop()
    return f"{prefix}{kai:02d}{session:02d}{race_no:02d}"


def result_select_check(soup, rid, day, venue, race_no, *, require_dirt=True):
    tokens = (day.strftime("%Y%m%d"), f"{day.year}年{day.month}月{day.day}日",
              day.strftime("%Y年%m月%d日"), day.isoformat(), day.strftime("%Y/%m/%d"))
    title = soup.select_one("title")
    title_text = clean_text(title.get_text(" ", strip=True)) if title else ""
    social = soup.select_one('meta[property="og:title"]')
    titles = (title_text, clean_text(social.get("content", "")) if social else "")
    if not any(any(t in text for t in tokens) and
               re.search(re.escape(venue)+rf"\s*0?{race_no}\s*R(?!\d)", text, re.I) for text in titles):
        raise ValueError("結果ページの開催日・競馬場・レース番号が保存予想と一致しません。")
    for selector, attr in (('link[rel="canonical"]','href'), ('meta[property="og:url"]','content')):
        item = soup.select_one(selector)
        if item:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(item.get(attr, "")).query)
            if q.get("race_id") and q["race_id"] != [rid]:
                raise ValueError("結果ページが別のレースに切り替わりました。")
    surface, _, _ = mobile_race_surface(soup)
    if require_dirt and surface != "ダート":
        raise ValueError("結果ページでダートレースと確認できません。")
    if not require_dirt and surface not in ("ダート", "芝", "障害"):
        raise ValueError("最終競走結果のコース区分未確認")


def result_parse_public(soup, *, allow_refund_rows=False):
    """速報ではなく、確定結果表と３連複払戻の一致を検証して返す。"""
    table = soup.select_one("table#All_Result_Table")
    if not table:
        raise ValueError("確定着順がまだ掲載されていません。時間を置いて再取得してください。")
    for key in (".Result_Info", ".Result_Notice", ".RaceResult_Info", ".RaceResult_Notice"):
        if any(re.search(r"未確定|審議中|想定払戻|確定前", clean_text(n.get_text(" ",strip=True)))
               for n in soup.select(key)):
            raise ValueError("結果はまだ確定していません。時間を置いて再取得してください。")
    columns = None
    finish = {}
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th","td"],recursive=False)
        if not cells:
            continue
        names = [re.sub(r"\s+","",clean_text(c.get_text(" ",strip=True))) for c in cells]
        if "着順" in names and "馬番" in names:
            columns = (names.index("着順"),names.index("馬番"))
            continue
        if columns is None or len(cells) <= max(columns):
            continue
        rank, number = (names[i] for i in columns)
        m = re.fullmatch(r"([123])(?:着)?(?:\(?同着\)?)?",rank)
        if not m:
            continue
        rank = int(m.group(1))
        if rank in finish or "同着" in names[columns[0]]:
            raise ValueError("上位に同着があり、通常の結果欄には自動入力できません。")
        if not re.fullmatch(r"(?:[1-9]|1[0-8])",number):
            raise ValueError("確定着順の馬番を確認できません。")
        finish[rank] = int(number)
    if set(finish)!={1,2,3} or len(set(finish.values()))!=3:
        raise ValueError("１〜３着の確定馬番を確認できません。時間を置いて再取得してください。")
    top3 = [finish[i] for i in (1,2,3)]
    payouts = []
    payout_tables = soup.select('table.Payback_Table, table.Result_Payback, table[summary="払い戻し"], table[summary="払戻金"]')
    if not payout_tables:
        # DOMクラスが変わっても、確定結果ページにある「３連複」行の完全一致だけを探す。
        payout_tables = soup.find_all("table")
    for table in payout_tables:
        for tr in table.find_all("tr"):
            if tr.find_parent("table") is not table:
                continue
            cells = tr.find_all(["td","th"],recursive=False)
            if not cells:
                continue
            label = re.sub(r"\s+","",clean_text(cells[0].get_text(" ",strip=True)))
            if label in {"返還","返還馬番"}:
                if allow_refund_rows:
                    # Only for proving the final race has settled, not for
                    # recording any wager or runner history.
                    continue
                raise ValueError("返還を含む特殊結果のため、自動入力していません。")
            if label in {"3連複","三連複"}:
                payouts.append(cells)
    if not payouts:
        raise ValueError("３連複の確定払戻が未掲載です。時間を置いて再取得してください。")
    if len(payouts) != 1 or len(payouts[0]) < 3:
        raise ValueError("３連複の払戻が複数あるため、通常の結果欄には自動入力できません。")
    numbers = clean_text(payouts[0][1].get_text(" ",strip=True))
    amt = clean_text(payouts[0][2].get_text(" ",strip=True))
    if "返還" in amt or "特払" in amt:
        raise ValueError("返還・特払いのため、通常の結果欄には自動入力できません。")
    if not re.fullmatch(r"\d{1,2}(?:[\s\-−–―]+\d{1,2}){2}", numbers):
        raise ValueError("３連複の確定組合せを１組に特定できません。")
    if sorted(int(n) for n in re.findall(r"\d+",numbers)) != sorted(top3):
        raise ValueError("確定着順と３連複の払戻馬番が一致しないため、入力しませんでした。")
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)\s*円",amt):
        raise ValueError("３連複の確定払戻金額を１件に特定できません。")
    value = int(re.sub(r"[^0-9]","",amt))
    if not 0 < value <= 100_000_000:
        raise ValueError("３連複払戻金額の範囲が不正です。")
    return top3,value


def _validated_result_page(key, prediction, races, *, require_dirt=True):
    from bs4 import BeautifulSoup
    day, venue, race_no = result_prediction_target(key, prediction)
    if not result_can_fetch(key, prediction, races):
        raise ValueError("発走前のため、結果はまだ取得できません。")
    rid = result_provider_id(key, prediction, races)
    url = f"https://race.netkeiba.com/race/result.html?race_id={rid}"
    with mobile_browser_session() as session:
        response = session.get(url, timeout=(4, 10), allow_redirects=True)
        response.raise_for_status()
        resolved = urllib.parse.urlsplit(response.url)
        if (resolved.scheme != "https" or resolved.hostname != "race.netkeiba.com"
                or resolved.path != "/race/result.html"
                or urllib.parse.parse_qs(resolved.query).get("race_id") != [rid]):
            raise ValueError("目的の確定結果ページを開けませんでした。")
        soup = BeautifulSoup(response.content, "html.parser")
    result_select_check(soup, rid, day, venue, race_no, require_dirt=require_dirt)
    return soup, rid, day, venue, url


def result_parse_runner_details(soup, card, top3):
    """Validate *all* starters against the pre-race card. Reject partial pages.

    The returned rows are separate from the settled-bet summary. A malformed
    runner table must not affect the already confirmed bet or payout record.
    """
    from research.time_index.rebuild_speed_index import compact, time_seconds
    table = soup.select_one("table#All_Result_Table")
    if table is None or card.get("horse_numbers_unverified"):
        raise ValueError("全馬結果表または出走馬IDが未確認")
    expected = {int(e["馬番"]): e for e in card.get("entries", [])}
    if len(expected) < 4 or len(expected) != len(card.get("entries", [])):
        raise ValueError("出走表の馬番照合が不十分")
    columns = None
    runners = []
    required = {"着順", "馬番", "馬名", "斤量", "タイム", "騎手"}
    header_map = {"着順": ("着順",), "馬番": ("馬番",), "馬名": ("馬名",),
                  "斤量": ("斤量",), "タイム": ("タイム",), "騎手": ("騎手",)}
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        names = [compact(cell.get_text(" ", strip=True)) for cell in cells]
        if "着順" in names and "馬番" in names:
            columns = {key: next((i for i, name in enumerate(names) if name in aliases), None)
                       for key, aliases in header_map.items()}
            if any(columns[key] is None for key in required):
                raise ValueError("全馬結果の必須列が不足")
            continue
        if columns is None or len(cells) <= max(columns.values()):
            continue
        number_raw = names[columns["馬番"]]
        if not re.fullmatch(r"(?:[1-9]|1[0-8])", number_raw):
            continue
        number = int(number_raw)
        entry = expected.get(number)
        if entry is None or any(r["horse_no"] == number for r in runners):
            raise ValueError("出走表にない馬番・重複した馬番を検出")
        name_links = cells[columns["馬名"]].select('a[href*="/horse/"]')
        actual_name = compact(name_links[0].get_text(" ", strip=True)) if len(name_links) == 1 else names[columns["馬名"]]
        if compact(entry["馬名"]) != actual_name:
            raise ValueError(f"馬番{number}の馬名が出走表と不一致")
        horse_links = {re.search(r"/horse/(\d{10})(?:/|[?#]|$)", a.get("href", "")).group(1)
                       for a in cells[columns["馬名"]].select("a[href*='/horse/']")
                       if re.search(r"/horse/(\d{10})(?:/|[?#]|$)", a.get("href", ""))}
        hid = str(entry.get("馬ID") or "")
        if not re.fullmatch(r"\d{10}", hid) or (horse_links and horse_links != {hid}):
            raise ValueError(f"馬番{number}の馬IDを検証できません")
        raw_finish = names[columns["着順"]]
        rank_match = re.fullmatch(r"(\d{1,2})(?:着)?", raw_finish)
        if rank_match:
            finish = int(rank_match.group(1))
            started = True
        elif raw_finish in {"取", "取消", "除", "除外"}:
            finish, started = None, False
        elif raw_finish in {"中", "中止", "競走中止"}:
            finish, started = None, True
        else:
            raise ValueError(f"馬番{number}の着順・状態が未確認:{raw_finish}")
        raw_seconds = names[columns["タイム"]]
        seconds = time_seconds(raw_seconds) if started and finish is not None else None
        if finish is not None and (seconds is None or not 45 <= seconds <= 300):
            raise ValueError(f"馬番{number}の走破時計を確認できません")
        raw_weight = names[columns["斤量"]]
        weight_match = re.fullmatch(r"[▲△☆★◇]?(\d{2}(?:\.\d)?)", raw_weight)
        weight = float(weight_match.group(1)) if weight_match else None
        if started and (weight is None or not 40 <= weight <= 70):
            raise ValueError(f"馬番{number}の実斤量を確認できません")
        rider_cell = cells[columns["騎手"]]
        rider_names = _jm_name(rider_cell.get_text(" ", strip=True))
        rider_ids = {_jm_jockey_id_from_href(a.get("href"))
                     for a in rider_cell.select('a[href*="/jockey/"],a[href*="jockey_id="]')}
        rider_ids.discard("")
        if len(rider_ids) > 1:
            raise ValueError(f"馬番{number}の騎手IDが複数")
        jockey_id = next(iter(rider_ids)) if rider_ids else None
        if not jockey_id and _jm_name(entry.get("騎手")) == rider_names:
            jockey_id = entry.get("jockey_id")
        runners.append(dict(horse_no=number, horse_id=hid, horse_name=entry["馬名"],
                            finish=finish, started=started, seconds=seconds,
                            weight=weight, jockey_id=jockey_id, jockey_name=rider_names))
    if not columns or not runners:
        raise ValueError("全出走馬の確定結果が未取得")
    got = {r["horse_no"] for r in runners}
    active = {no for no, e in expected.items() if e.get("active")}
    if not active <= got or len(got) != len(runners):
        raise ValueError("出走馬の一部が結果表に見つかりません")
    ranked = {r["finish"]: r["horse_no"] for r in runners if r["finish"] in {1, 2, 3}}
    if ranked != dict(enumerate(top3, 1)) or len([r for r in runners if r["finish"] == 1]) != 1:
        raise ValueError("全馬結果と確定3着以内の照合が不一致")
    return runners


def result_parse_stage12_details(soup, card, top3):
    """Strict final-result enrichment; never use the pre-race odds table."""
    from research.time_index.rebuild_speed_index import compact
    runners = result_parse_runner_details(soup, card, top3)
    table = soup.select_one("table#All_Result_Table")
    aliases = {"no": ("馬番",), "pop": ("人気", "単勝人気"),
               "odds": ("単勝オッズ", "単勝"), "kick": ("後3F", "上がり3F", "上り3F"),
               "passing": ("コーナー通過順", "通過順", "通過順位")}
    columns = None
    extra = {}
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        names = [compact(c.get_text(" ", strip=True)) for c in cells]
        if "着順" in names and "馬番" in names:
            columns = {k: next((i for i, name in enumerate(names) if name in v), None)
                       for k, v in aliases.items()}
            if any(i is None for i in columns.values()):
                raise ValueError("第12段階の確定成績列不足")
            continue
        if not columns or len(names) <= max(columns.values()):
            continue
        no = names[columns["no"]]
        if not re.fullmatch(r"[1-9]|1[0-8]", no):
            continue
        no = int(no)
        if no in extra:
            raise ValueError("第12段階馬番重複")
        extra[no] = {k: names[i] for k, i in columns.items() if k != "no"}
    if set(extra) != {r["horse_no"] for r in runners}:
        raise ValueError("第12段階全馬結果不足")
    for r in runners:
        if not r["started"]:
            continue
        e = extra[r["horse_no"]]
        if not re.fullmatch(r"[1-9]|1[0-8]", e["pop"]) or not re.fullmatch(r"\d+(?:\.\d+)?", e["odds"]):
            raise ValueError("確定単勝人気・オッズ不足")
        passing = e["passing"]
        if passing and not re.fullmatch(r"\d{1,2}(?:-\d{1,2}){1,3}", passing):
            if passing not in {"-", "--", "—"}:
                raise ValueError("個別通過順位の書式不明")
            passing = ""
        kick = e["kick"]
        if kick in {"", "-", "--", "—"}:
            kick = None
        elif re.fullmatch(r"\d{2}\.\d", kick):
            kick = float(kick)
        else:
            raise ValueError("個別上がり3Fの書式不明")
        if r["finish"] is not None and (kick is None or not passing):
            raise ValueError("完走馬の個別成績不足")
        r.update(final_popularity=int(e["pop"]), final_odds=float(e["odds"]),
                 last3f=kick, passing=passing or None)
    return runners


def result_get_stage12(key, card, races):
    soup, rid, day, venue, url = _validated_result_page(key, card, races)
    top3, payout = result_parse_public(soup)
    surface, distance, _ = mobile_race_surface(soup)
    going = going_netkeiba_card(soup)
    if surface != "ダート" or distance != card["target_distance"] or not going:
        raise ValueError("第12段階の確定条件不一致")
    return dict(race_id=rid, race_date=day.isoformat(), venue=venue, distance=distance,
                going=going, top3=top3, trio_payout_100yen=payout,
                runners=result_parse_stage12_details(soup, card, top3),
                source="netkeiba 確定個別成績", source_url=url,
                fetched_at_utc=datetime.datetime.now(datetime.timezone.utc).isoformat())


def result_get_final_confirmation(day, venue, rid, post):
    """Read-only completion evidence for a venue's last race of any surface.
    The normal payout validation is deliberately retained, including rejection
    of an unsettled, cancelled or ambiguous result. A separate scratch-refund
    row may be ignored only as evidence of a normal settled trio. No turf history
    is written and existing dirt-only result readers are not relaxed.
    """
    if post.date() != day or post.utcoffset() != datetime.timedelta(hours=9):
        raise ValueError("最終競走の開催日・時刻不一致")
    card = dict(race_date=day.isoformat(), course=venue, race_no=int(rid[-2:]),
                netkeiba_race_id=rid, heading_raw=f"発走時刻：{post.hour}時{post.minute}分")
    race = dict(card, race_date=day)
    soup, *_ = _validated_result_page(race_key(day, race), card, [race], require_dirt=False)
    result_parse_public(soup, allow_refund_rows=True)
    return True


def result_get_public_with_runners(key, prediction, races):
    """Fetch one validated page; preserve the settled-bet result if details fail."""
    soup, rid, day, venue, url = _validated_result_page(key, prediction, races)
    top3, payout = result_parse_public(soup)
    summary = {"top3": top3, "trio_payout_100yen": payout, "source": "netkeiba 結果・払戻",
               "source_url": url,
               "fetched_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    try:
        runners = result_parse_runner_details(soup, prediction, top3)
        result_surface, result_distance, _ = mobile_race_surface(soup)
        distance = int(prediction["target_distance"])
        # Use the *actual published result going*, never the morning card's
        # possibly outdated going. A missing result track state is not inferred.
        going = going_netkeiba_card(soup)
        if (venue != prediction.get("course") or result_surface != "ダート"
                or result_distance != distance or not (800 <= distance <= 3600) or not going):
            raise ValueError("確定結果の距離・馬場状態を確認できません")
        detailed = {"race_id": rid, "race_date": day.isoformat(), "venue": venue,
                    "distance": distance, "going": going, "runners": runners,
                    "source": "netkeiba 確定全馬結果", "source_url": url,
                    "fetched_at_utc": summary["fetched_at_utc"]}
        return summary, detailed, None
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        return summary, None, str(exc)


def result_get_public(key, prediction, races):
    soup, rid, day, venue, url = _validated_result_page(key, prediction, races)
    top3, payout = result_parse_public(soup)
    return {"top3": top3, "trio_payout_100yen": payout, "source": "netkeiba 結果・払戻",
            "source_url": url,
            "fetched_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat()}

def result_can_fetch(key, prediction, races, now=None):
    now = now or datetime.datetime.now(TRIO_JST)
    try:
        day, venue, race_no = result_prediction_target(key,prediction)
    except (ValueError, TypeError, KeyError):
        return False
    if day != now.date():
        return day < now.date()
    for race in races:
        if (race.get("race_date"),race.get("course"),race.get("race_no")) == (day,venue,race_no):
            if trio_snapshot_kind(race,now) == "発走前取得":
                return False
    # 当日の旧履歴で時刻不明でも、確定着順と払戻が揃うまで結果は入力しない。
    return True


