"""Lazy-load a hash-pinned private release using the existing app identity."""
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import zipfile
from functools import lru_cache

import drive_db_store as store
from annual_policy import model_year, version_for, adapt_private171

DIGEST = "ac99fc3b01c58d0d757fc554bca8f35c5df5baa45fdfa2e92d418219e17271d8"


@lru_cache(maxsize=1)
def _load171():
    bucket = store.setting("ODDS_STAGING_BUCKET")
    if not bucket:
        raise RuntimeError("非公開モデル保管先未設定")
    with store._session() as session:
        response = session.get(store._bucket_object(bucket, f"private171/{DIGEST}.zip"),
                               params={"alt": "media"}, timeout=60)
        if response.status_code != 200 or hashlib.sha256(response.content).hexdigest() != DIGEST:
            raise RuntimeError("非公開モデルの検証に失敗")
    folder = Path(tempfile.mkdtemp(prefix="jra171-"))
    with zipfile.ZipFile(io.BytesIO(response.content)) as z:
        for name in ("live171.py", "engine171.py", "engine171_models.json", "update_aux171.py", "aux171.sqlite"):
            (folder / name).write_bytes(z.read(name))
    # Adapt only the year guard of the hash-verified private copy.
    if str(store.setting("JRA_2027_MODE") or "") == "frozen2026":
        live = folder / "live171.py"
        live.write_bytes(adapt_private171(live.read_bytes().decode("utf-8")).encode("utf-8"))
    os.environ["JRA_AUX171"] = str(folder / "aux171.sqlite")
    sys.path.insert(0, str(folder))
    from live171 import VERSION171, select_live
    return VERSION171, select_live


STAGE12_SHA = "2bb56670f45d2503b2db8ba334f8c93a5983cd00116a0c0c3a4bd53ea677f801"


@lru_cache(maxsize=1)
def _stage12_files():
    local = os.getenv("JRA_STAGE12_ZIP")
    if local:
        data = Path(local).read_bytes()
    else:
        bucket = store.setting("ODDS_STAGING_BUCKET")
        key = f"private171/{STAGE12_SHA}.zip"
        with store._session() as session:
            response = session.get(store._bucket_object(bucket, key), params={"alt":"media"}, timeout=60)
            response.raise_for_status()
            data = response.content
    if hashlib.sha256(data).hexdigest() != STAGE12_SHA:
        raise ValueError("第12段階のモデル検証失敗")
    folder = Path(tempfile.mkdtemp(prefix="jra12-"))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in ("models.json", "history.sqlite"):
            (folder / name).write_bytes(z.read(name))
    return folder


def load_selection(day=None):
    from functools import partial
    from stage12 import select_stage12
    if day is not None:
        model_year(day)
    version, select = _load171()
    if day is not None:
        version = version_for(day, version)
    seed = _stage12_files()
    if str(store.setting("JRA_AUTO_AUX") or "0") != "1":
        return f"{version}/split12-{STAGE12_SHA[:12]}", partial(select_stage12, select, seed)
    from aux_release import current_folder, require_fresh, LOCK
    folder = current_folder(DIGEST, STAGE12_SHA)
    # Models are immutable and hash-pinned; only the two history databases vary.
    with LOCK:
        models = folder / "models.json"
        if not models.exists():
            models.write_bytes((seed / "models.json").read_bytes())
    def selected(*args):
        model_year(args[0]["race_date"])
        require_fresh(folder, args[0]["race_date"], args[2])
        with LOCK:
            before = os.environ.get("JRA_AUX171")
            os.environ["JRA_AUX171"] = str(folder / "aux171.sqlite")
            try:
                return select_stage12(select, folder, *args)
            finally:
                if before is None:
                    os.environ.pop("JRA_AUX171", None)
                else:
                    os.environ["JRA_AUX171"] = before
    return f"{version}/split12-{STAGE12_SHA[:12]}", selected
