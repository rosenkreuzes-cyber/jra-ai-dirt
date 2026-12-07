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
from contextlib import closing
from threading import RLock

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


def _session():
    from google.oauth2 import service_account
    from google.auth.transport.requests import AuthorizedSession
    from streamlit.errors import StreamlitSecretNotFoundError

    try:
        raw = st.secrets.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    except (FileNotFoundError, StreamlitSecretNotFoundError):
        raw = None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON にサービスアカウントのJSON全体を設定してください") from None
    if not isinstance(raw, Mapping):
        raise RuntimeError("Streamlit Cloud Secrets に GOOGLE_SERVICE_ACCOUNT_JSON を設定してください")
    creds = service_account.Credentials.from_service_account_info(
        dict(raw), scopes=["https://www.googleapis.com/auth/drive"])
    return AuthorizedSession(creds)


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
def read_records(kind: str):
    if kind not in {"predictions", "results", "snapshots", "integrated_predictions", "integrated_results", "integrated_days"}:
        raise ValueError("unsupported record kind")
    session = _session()
    path, _ = _ensure_local(session)
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return {r[0]: json.loads(r[1]) for r in con.execute(
            "SELECT race_id,payload_json FROM app_records WHERE kind=?", (kind,))}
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
def write_records(kind: str, records: Iterable[dict], overwrite: bool = True):
    if kind not in {"predictions", "results", "snapshots", "integrated_predictions", "integrated_results", "integrated_days"}:
        raise ValueError("unsupported record kind")
    global _CACHED_META, _CACHED_PATH
    records = list(records)
    if not records:
        return 0
    session = _session()
    path, before = _ensure_local(session)
    free = shutil.disk_usage(path.parent).free
    if free < path.stat().st_size + 64 * 1024 * 1024:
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
            changed = 0
            for record in records:
                rid = str(record.get("race_id") or "")
                if not rid:
                    raise ValueError("race_id is required")
                exists = con.execute("SELECT 1 FROM app_records WHERE kind=? AND race_id=?", (kind, rid)).fetchone()
                if exists and not overwrite:
                    continue
                changed += 1
                con.execute("INSERT INTO app_records VALUES(?,?,?,?,?) ON CONFLICT(kind,race_id) DO UPDATE SET race_date=excluded.race_date,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                    (kind, rid, str(record.get("race_date") or ""), json.dumps(record, ensure_ascii=False, allow_nan=False), str(record.get("updated_at_utc") or "")))
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()
        if not changed:
            return 0
        updated = _upload(session, temp, before)
        temp.replace(path)
        _CACHED_META, _CACHED_PATH = updated, path
        return changed
    finally:
        temp.unlink(missing_ok=True)


@serialized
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
