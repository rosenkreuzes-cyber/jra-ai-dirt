"""Drive-backed SQLite storage for Streamlit Cloud.

SQLite is edited on a temporary local copy. Drive stores the database as one
binary file, so each committed batch replaces that same file ID atomically.
"""
from __future__ import annotations

import hashlib
import json
import datetime
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Iterable
from collections.abc import Mapping
from functools import wraps
from contextlib import closing, contextmanager
from threading import RLock
from urllib.parse import quote

_LOCK = RLock()

def serialized(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        with _LOCK:
            return func(*args, **kwargs)
    return wrapped

import streamlit as st

RACE_DB_FILE_ID = "1H26DVFMCeGTjErCorsavvlTf-fZJ28BF"
API = "https://www.googleapis.com/drive/v3/files/"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files/"
CHUNK = 8 * 1024 * 1024
_CACHED_META = None
_CACHED_PATH = None
RECORD_KINDS = {"predictions", "results", "snapshots", "integrated_predictions",
                "integrated_results", "integrated_days", "integrated_t10_odds",
                "integrated_runner_results", "integrated_stage12_results"}


def setting(name):
    if name in os.environ:
        return os.environ[name]
    from streamlit.errors import StreamlitSecretNotFoundError
    try:
        return st.secrets.get(name)
    except (FileNotFoundError, StreamlitSecretNotFoundError):
        return None


def _session():
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    raw = setting("GOOGLE_SERVICE_ACCOUNT_JSON")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON にサービスアカウントのJSON全体を設定してください") from None
    if not isinstance(raw, Mapping):
        raise RuntimeError("Streamlit Cloud Secrets に GOOGLE_SERVICE_ACCOUNT_JSON を設定してください")
    scopes = ["https://www.googleapis.com/auth/drive"]
    if setting("ODDS_STAGING_BUCKET"):
        scopes.append("https://www.googleapis.com/auth/devstorage.read_write")
    creds = service_account.Credentials.from_service_account_info(dict(raw), scopes=scopes)
    return AuthorizedSession(creds)


def _bucket_object(bucket, name):
    return f"https://storage.googleapis.com/storage/v1/b/{quote(bucket, safe='')}/o/{quote(name, safe='')}"


def _bucket_put(session, bucket, name, payload, **params):
    response = session.post(f"https://storage.googleapis.com/upload/storage/v1/b/{quote(bucket, safe='')}/o",
                            params=dict(uploadType="media", name=name, **params), json=payload, timeout=45)
    return response


@contextmanager
def bucket_lock(session, bucket, name):
    import time
    for attempt in range(30):
        response = _bucket_put(session, bucket, name, {"created": datetime.datetime.now(datetime.timezone.utc).isoformat()},
                               ifGenerationMatch=0)
        if response.status_code != 412:
            response.raise_for_status()
            break
        time.sleep(2)
    else:
        raise RuntimeError("共有DBまたは収集処理が使用中です。時間をおいて再実行してください")
    generation = response.json()["generation"]
    try:
        yield
    finally:
        release = session.delete(_bucket_object(bucket, name), params={"ifGenerationMatch": generation}, timeout=30)
        release.raise_for_status()


def load_t10_stage(session, bucket, race_date):
    response = session.get(_bucket_object(bucket, f"t10/{race_date}.json"), params={"alt": "media"}, timeout=30)
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return response.json()


def save_t10_stage(session, bucket, race_date, records):
    _bucket_put(session, bucket, f"t10/{race_date}.json", records).raise_for_status()


def shared_drive_writer(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        bucket = setting("ODDS_STAGING_BUCKET")
        if not bucket:
            return func(*args, **kwargs)
        with _session() as session, bucket_lock(session, bucket, "locks/jra-race-db"):
            return func(*args, **kwargs)
    return wrapped


def _raise_for_drive_error(response):
    """Keep Google's structured permission/API error visible in app diagnostics."""
    if response.status_code < 400:
        return
    try:
        body = response.json()
    except Exception:
        body = {}
    error = body.get("error", {}) if isinstance(body, dict) else {}
    details = []
    if isinstance(error, dict):
        if error.get("status"):
            details.append(str(error["status"]))
        for item in error.get("errors", []) or []:
            if isinstance(item, dict):
                reason = item.get("reason")
                message = item.get("message")
                if reason:
                    details.append(str(reason))
                if message:
                    details.append(str(message))
        for item in error.get("details", []) or []:
            if isinstance(item, dict) and item.get("reason"):
                details.append(str(item["reason"]))
        if error.get("message"):
            details.append(str(error["message"]))
    detail = " / ".join(dict.fromkeys(details)) or str(response.reason or "詳細なし")
    raise RuntimeError(f"Google Drive API HTTP {response.status_code}: {detail}")


def _metadata(session, file_id=RACE_DB_FILE_ID):
    r = session.get(API + file_id,
                    params={"fields": "id,name,size,md5Checksum,version"}, timeout=60)
    _raise_for_drive_error(r)
    return r.json()


def _download(session, path: Path, file_id=RACE_DB_FILE_ID):
    before = _metadata(session, file_id)
    r = session.get(API + file_id, params={"alt": "media"}, stream=True, timeout=(30, 180))
    _raise_for_drive_error(r)
    md5 = hashlib.md5()
    with path.open("wb") as f:
        for chunk in r.iter_content(CHUNK):
            if chunk:
                f.write(chunk)
                md5.update(chunk)
    if md5.hexdigest() != before.get("md5Checksum"):
        raise RuntimeError("Drive DBのダウンロード照合に失敗しました")
    return before


def atomic_download(session, path, file_id):
    fd, name = tempfile.mkstemp(dir=path.parent)
    os.close(fd)
    temp = Path(name)
    try:
        meta = _download(session, temp, file_id)
        temp.replace(path)
        return meta
    finally:
        temp.unlink(missing_ok=True)


@serialized
def jockey_registry():
    file_id = "15Ej_oVtCCcFBDhqNyCMH03fXEv1IEJGp"
    session = _session()
    meta = _metadata(session, file_id)
    path = _path().with_name("jockey-" + str(int(meta["version"])) + ".db")
    if not path.exists():
        fetched = atomic_download(session, path, file_id)
        if fetched["version"] != meta["version"]:
            path.unlink()
            raise RuntimeError("騎手DBの更新中です。再読込してください")
        for old in path.parent.glob("jockey-*.db"):
            if old != path:
                old.unlink(missing_ok=True)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        return dict(db.execute("SELECT jockey_id,name FROM jockey_master"))


def _ensure_local(session):
    global _CACHED_META, _CACHED_PATH
    meta = _metadata(session)
    path = _path()
    if (_CACHED_META and _CACHED_PATH == path and path.exists()
            and meta.get("version") == _CACHED_META.get("version")
            and meta.get("md5Checksum") == _CACHED_META.get("md5Checksum")):
        return path, meta
    needed = int(meta.get("size") or 0) * 2 + 64 * 1024 * 1024
    if shutil.disk_usage(path.parent).free < needed:
        raise RuntimeError("Drive DBの取得・安全な更新に必要なCloud一時ディスク容量がありません")
    before = atomic_download(session, path, RACE_DB_FILE_ID)
    _CACHED_META, _CACHED_PATH = before, path
    return path, before


def _upload(session, path: Path, before):
    latest = _metadata(session)
    if latest.get("version") != before.get("version") or latest.get("md5Checksum") != before.get("md5Checksum"):
        raise RuntimeError("Drive DBが別処理で更新されたため、上書きを中止しました。再読込してください")
    size = path.stat().st_size
    init = session.patch(UPLOAD + RACE_DB_FILE_ID,
        params={"uploadType": "resumable", "fields": "id,name,size,md5Checksum,version"},
        headers={"X-Upload-Content-Type": "application/vnd.sqlite3",
                 "X-Upload-Content-Length": str(size)}, json={}, timeout=60)
    _raise_for_drive_error(init)
    url = init.headers.get("Location")
    if not url:
        raise RuntimeError("Driveの再開可能アップロードURLを取得できません")
    with path.open("rb") as f:
        start = 0
        while start < size:
            data = f.read(CHUNK)
            end = start + len(data) - 1
            r = session.put(url, data=data, headers={
                "Content-Length": str(len(data)),
                "Content-Range": f"bytes {start}-{end}/{size}"}, timeout=(30, 240), allow_redirects=False)
            if r.status_code in (200, 201):
                result = r.json()
                break
            if r.status_code != 308:
                _raise_for_drive_error(r)
                raise RuntimeError(f"Drive upload returned HTTP {r.status_code}")
            acknowledged = r.headers.get("Range", "")
            if acknowledged != f"bytes=0-{end}":
                raise RuntimeError("Driveの受信済み範囲が一致しません。再保存してください")
            start = end + 1
        else:
            raise RuntimeError("Drive upload ended without a completion response")
    if result.get("md5Checksum") != _file_md5(path):
        raise RuntimeError("Drive DBのアップロード照合に失敗しました")
    return result


def _file_md5(path):
    digest = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _path():
    base = Path(tempfile.gettempdir()) / "jra_dirt_ai"
    base.mkdir(parents=True, exist_ok=True)
    return base / "JRA_dirt_drive.db"


@serialized
def read_records(kind: str, race_date=None):
    if kind not in RECORD_KINDS:
        raise ValueError("unsupported record kind")
    session = _session()
    path, _ = _ensure_local(session)
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        sql = "SELECT race_id,payload_json FROM app_records WHERE kind=?"
        args = (kind,)
        if race_date is not None:
            sql += " AND race_date=?"
            args += (str(race_date),)
        return {r[0]: json.loads(r[1]) for r in con.execute(sql, args)}
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return {}
        raise
    finally:
        con.close()


@serialized
def read_horse_histories(horse_ids: Iterable[str], target_date):
    """Read already-collected horse histories from the unified Drive SQLite DB.

    Only pre-race dated rows are returned. Missing IDs remain absent so callers
    can fetch those horses from the live source without replacing good data.
    """
    ids = sorted({str(value) for value in horse_ids if str(value).isdigit()})
    if not ids:
        return {}
    cutoff = str(target_date)[:10]
    session = _session()
    path, _ = _ensure_local(session)
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    result = {}
    try:
        for start in range(0, len(ids), 800):
            batch = ids[start:start + 800]
            placeholders = ",".join("?" for _ in batch)
            rows = con.execute(
                f"SELECT horse_id,payload_json FROM jra_seed_v3_horses WHERE horse_id IN ({placeholders})",
                batch,
            )
            for horse_id, raw in rows:
                payload = json.loads(raw or "{}")
                history = payload.get("履歴")
                if not isinstance(history, list):
                    continue
                clean = []
                for row in history:
                    if not isinstance(row, dict):
                        continue
                    value = str(row.get("日付ISO") or row.get("日付") or "")[:10].replace("/", "-")
                    try:
                        parsed = datetime.date.fromisoformat(value)
                    except ValueError:
                        continue
                    if parsed.isoformat() >= cutoff:
                        continue
                    normalized = dict(row)
                    normalized["日付"] = parsed.isoformat()
                    normalized["馬ID"] = str(horse_id)
                    clean.append(normalized)
                clean.sort(key=lambda row: row["日付"], reverse=True)
                if clean:
                    result[str(horse_id)] = clean
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
    finally:
        con.close()
    return result


@serialized
@shared_drive_writer
def write_record_batches(batches):
    """Commit several app_record kinds using ONE Drive version-checked upload.

    batches: [(kind, records, overwrite), ...]. Every batch is insert-only by
    default when used by the automatic collector. Any error rolls back the
    complete local copy without uploading a partial transaction.
    """
    global _CACHED_META, _CACHED_PATH
    normalized = []
    counts = {}
    for kind, records, overwrite in batches:
        if kind not in RECORD_KINDS or kind in counts:
            raise ValueError("unsupported or duplicated record kind")
        rows = list(records)
        counts[kind] = 0
        if rows:
            normalized.append((kind, rows, bool(overwrite)))
    if not normalized:
        return counts
    session = _session()
    path, before = _ensure_local(session)
    if shutil.disk_usage(path.parent).free < path.stat().st_size + 64 * 1024 * 1024:
        raise RuntimeError("Drive DB更新用の一時ディスク容量が不足しています")
    fd, temp_name = tempfile.mkstemp(prefix="db-update-", suffix=".db", dir=path.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        shutil.copyfile(path, temp)
        con = sqlite3.connect(temp, timeout=60)
        try:
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS app_records(kind TEXT NOT NULL,race_id TEXT NOT NULL,race_date TEXT,payload_json TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(kind,race_id))")
            for kind, records, overwrite in normalized:
                for record in records:
                    rid = str(record.get("race_id") or "")
                    if not rid:
                        raise ValueError("race_id is required")
                    exists = con.execute("SELECT 1 FROM app_records WHERE kind=? AND race_id=?", (kind, rid)).fetchone()
                    if exists and not overwrite:
                        continue
                    counts[kind] += 1
                    con.execute("INSERT INTO app_records VALUES(?,?,?,?,?) ON CONFLICT(kind,race_id) "
                        "DO UPDATE SET race_date=excluded.race_date,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                        (kind, rid, str(record.get("race_date") or ""),
                         json.dumps(record, ensure_ascii=False, allow_nan=False),
                         str(record.get("updated_at_utc") or record.get("fetched_at_utc") or "")))
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        if not any(counts.values()):
            return counts
        updated = _upload(session, temp, before)
        temp.replace(path)
        _CACHED_META, _CACHED_PATH = updated, path
        return counts
    finally:
        temp.unlink(missing_ok=True)


def write_records(kind: str, records: Iterable[dict], overwrite: bool = True):
    if kind not in RECORD_KINDS:
        raise ValueError("unsupported record kind")
    return write_record_batches([(kind, records, overwrite)])[kind]


@serialized
@shared_drive_writer
def write_snapshots(races):
    session = _session()
    path, before = _ensure_local(session)
    fd, temp_name = tempfile.mkstemp(prefix="db-snapshot-", suffix=".db", dir=path.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        shutil.copyfile(path, temp)
        con = sqlite3.connect(temp, timeout=60)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS app_race_snapshots(race_id TEXT PRIMARY KEY,race_date TEXT,payload_json TEXT NOT NULL,updated_at TEXT NOT NULL)")
            con.executemany("INSERT INTO app_race_snapshots VALUES(?,?,?,datetime('now')) ON CONFLICT(race_id) DO UPDATE SET payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                [(str(r["netkeiba_race_id"]), str(r.get("race_date") or ""), json.dumps(r,ensure_ascii=False,default=str,allow_nan=False)) for r in races if r.get("netkeiba_race_id")])
            con.commit()
        finally: con.close()
        _upload(session,temp,before); shutil.move(str(temp),str(path))
    finally: temp.unlink(missing_ok=True)


@serialized
def read_index_updates(after_date, target_date):
    """Read full validated results and historic winner times from *Drive* DB.

    No locally regenerated model is used as a source of truth. The model's old
    immutable history is the baseline; rows dated after that baseline come
    from the version-checked Drive SQLite copy. Never return target-day rows.
    """
    start = datetime.date.fromisoformat(str(target_date)[:10]) - datetime.timedelta(days=1826)
    end = str(target_date)[:10]
    session = _session()
    path, _meta = _ensure_local(session)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        race_rows = db.execute(
            "SELECT payload_json FROM app_records WHERE kind='integrated_runner_results' "
            "AND race_date>? AND race_date<? ORDER BY race_date,race_id",
            (str(after_date)[:10], end)).fetchall()
        cards_by_day = db.execute(
            "SELECT race_date,payload_json FROM app_records WHERE kind='integrated_days' "
            "AND race_date>? AND race_date<?",
            (str(after_date)[:10], end)).fetchall()
        detailed_ids = {str(json.loads(payload).get("race_id")) for (payload,) in race_rows}
        missing = {}
        for day, raw in cards_by_day:
            for card in json.loads(raw).get("cards", []):
                rid = str(card.get("netkeiba_race_id") or "")
                if card.get("is_dirt_race") and rid and rid not in detailed_ids:
                    missing.setdefault(day, []).append(rid)
        if missing:
            details = " / ".join(f"{day}:{len(ids)}レース" for day, ids in sorted(missing.items()))
            raise RuntimeError("Driveに確定結果はありますが全馬履歴が未反映です。"
                               f"予想への古い履歴の混入を避けて採点を保留します: {details}")
        winner_rows = db.execute(
            'SELECT date,競馬場,距離m,馬場,win_seconds FROM "統合ダート履歴" '
            'WHERE date>=? AND date<? AND CAST(finish AS REAL)=1',
            (start.isoformat(), end)).fetchall()
    return winner_rows, [json.loads(payload) for (payload,) in race_rows]


@serialized
def pending_history_cards(after_date, before_date):
    """Get only confirmed-older race cards missing verified runner histories.

    Keys are real dates; values are stored cards keyed by provider race ID. No
    fabricated races, no future race, and no change to the Drive master.
    """
    start = str(after_date)[:10]
    end = str(before_date)[:10]
    session = _session()
    path, _ = _ensure_local(session)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT race_date,payload_json FROM app_records WHERE kind='integrated_days' "
            "AND race_date>? AND race_date<? ORDER BY race_date", (start, end)).fetchall()
        existing = {rid for (rid,) in db.execute(
            "SELECT race_id FROM app_records WHERE kind='integrated_runner_results' "
            "AND race_date>? AND race_date<?", (start, end))}
    missing = {}
    for day, raw in rows:
        race_date = datetime.date.fromisoformat(day)
        for card in json.loads(raw).get("cards", []):
            rid = str(card.get("netkeiba_race_id") or "")
            if rid and rid not in existing and card.get("is_dirt_race"):
                if card.get("race_date") and str(card["race_date"])[:10] != day:
                    raise RuntimeError("Drive出走表の開催日が保存日と一致しません")
                if len(rid) != 12 or not rid.isdigit():
                    raise RuntimeError("Drive出走表のレースIDに不正値")
                if rid in missing.get(race_date, {}):
                    raise RuntimeError("Drive出走表のレースID重複")
                missing.setdefault(race_date, {})[rid] = card
    return missing


@serialized
def drive_write_preflight():
    """Check Google permissions and temp capacity; no Drive bytes are replaced.

    Cloud Run must supply service-account credentials and the GCS lock bucket.
    This is not a substitute for a successful production upload/readback.
    """
    bucket = setting("ODDS_STAGING_BUCKET")
    if not bucket:
        raise RuntimeError("ODDS_STAGING_BUCKET 未設定。共有ロック無しで本番DBを更新できません")
    session = _session()
    params = {"fields": "id,name,size,md5Checksum,version,capabilities(canEdit,canModifyContent)"}
    response = session.get(API + RACE_DB_FILE_ID, params=params, timeout=60)
    _raise_for_drive_error(response)
    meta = response.json()
    caps = meta.get("capabilities") or {}
    if not caps.get("canEdit") or not caps.get("canModifyContent"):
        raise RuntimeError("Drive競走DBのサービスアカウントに内容更新権限がありません")
    size = int(meta.get("size") or 0)
    if not size or not meta.get("md5Checksum") or not meta.get("version"):
        raise RuntimeError("DriveのDBサイズ・MD5・版番号を検証できません")
    local_free = shutil.disk_usage(_path().parent).free
    # Full download + transactional copy; one additional jockey DB may coexist.
    needed = size * 3 + 900 * 1024 * 1024
    if local_free < needed:
        raise RuntimeError(f"Cloudの一時領域が不足: 必要={needed}, 空き={local_free}")
    # This actually streams and verifies the complete DB through the production
    # service account; a metadata-only permission check is not sufficient.
    path, downloaded = _ensure_local(session)
    if (str(downloaded.get("version")) != str(meta["version"]) or
            downloaded.get("md5Checksum") != meta["md5Checksum"]):
        raise RuntimeError("DB取得中にDriveの版が変わりました。上書きしません")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        required = {"app_records", "統合ダート履歴"}
        actual = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required <= actual:
            raise RuntimeError("Drive競走DBの必須テーブルが不足")
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise RuntimeError("Drive競走DBのSQLite整合性検査に失敗")
    # Jockey DB remains read-only in this feature; confirm it is available.
    jockey_meta = _metadata(session, "15Ej_oVtCCcFBDhqNyCMH03fXEv1IEJGp")
    if not int(jockey_meta.get("size") or 0) or not jockey_meta.get("md5Checksum"):
        raise RuntimeError("騎手DBの参照が確認できません")
    return {"file_id": meta["id"], "version": meta["version"],
            "size": size, "free_tmp_bytes": local_free,
            "can_edit": True, "lock_bucket_configured": True,
            "streamed_sqlite_integrity": True, "jockey_drive_metadata": True}
