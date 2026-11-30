"""Small best-effort JSON disk cache (``<project>/.cache``, or MUSICSTATS_CACHE_DIR).

Lets repeat searches, and searches after a server restart, skip slow or rate-limited API calls.
Delete the folder to force fresh data.
"""

import hashlib
import json
import os
import time
from pathlib import Path

HOUR = 3600
DAY = 24 * HOUR


def root() -> Path:
    return Path(os.environ.get("MUSICSTATS_CACHE_DIR") or Path(__file__).resolve().parents[1] / ".cache")


def _path(kind: str, name: str) -> Path:
    return root() / kind / (hashlib.sha256(f"{kind}:{name}".encode()).hexdigest()[:32] + ".json")


def get(kind: str, name: str, ttl: float):
    """The cached value, or None if missing/expired. A cached None comes back as None too."""
    p = _path(kind, name)
    try:
        if time.time() - p.stat().st_mtime > ttl:
            return None
        data = json.loads(p.read_text())
        return data["value"] if data.get("name") == name else None
    except (OSError, ValueError, KeyError):
        return None


def has(kind: str, name: str, ttl: float) -> bool:
    p = _path(kind, name)
    try:
        return time.time() - p.stat().st_mtime <= ttl and json.loads(p.read_text()).get("name") == name
    except (OSError, ValueError):
        return False


def put(kind: str, name: str, value) -> None:
    p = _path(kind, name)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"name": name, "value": value}))
        tmp.replace(p)
    except OSError:
        pass  # caching is best-effort
