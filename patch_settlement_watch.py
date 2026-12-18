"""Patch the already validated watcher in its immutable production image.
Keep the nightly audit deadline (21:45 JST), remove the obsolete 18:20 alarm.
The collector/retry job, not the clock, authorizes result settlement.
"""
import ast
from pathlib import Path


def patch(source):
    source = source.replace("\r\n", "\n")
    ast.parse(source)
    old = "   if m>=1100 and not x.get('succeededCount'):flag('終了未確認')"
    new = "   if m>=1305 and not x.get('succeededCount'):flag('終了未確認')"
    if source.count(old) != 1:
        raise ValueError("watch settlement deadline anchor mismatch")
    result = source.replace(old, new)
    compile(result, "watch171.py", "exec")
    return result


if __name__ == "__main__":
    p = Path("/app/watch171.py")
    p.write_text(patch(p.read_text(encoding="utf-8")), encoding="utf-8")
    print("WATCH_SETTLEMENT_PATCH_OK", flush=True)
