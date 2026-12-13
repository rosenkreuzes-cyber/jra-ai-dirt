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

DIGEST = "ac99fc3b01c58d0d757fc554bca8f35c5df5baa45fdfa2e92d418219e17271d8"


@lru_cache(maxsize=1)
def load_selection():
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
    os.environ["JRA_AUX171"] = str(folder / "aux171.sqlite")
    sys.path.insert(0, str(folder))
    from live171 import VERSION171, select_live
    return VERSION171, select_live
