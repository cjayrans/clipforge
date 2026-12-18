"""Heartbeat files (PRD F14): each long-running process touches `data/heartbeat/<name>` every minute.

The Docker HEALTHCHECK and the bot's evening alert read the file's age.
"""

from __future__ import annotations

import functools
import hashlib
import time
from pathlib import Path

STALE_AFTER_S = 180.0
ALERT_AFTER_S = 600.0  # PRD F14: alert when the worker heartbeat is older than 10 min during 19:30-21:00


CODE_SUFFIX = ".code"
_CODE_NOTED: set[tuple[Path, str]] = set()


def beat(heartbeat_dir: Path, name: str) -> Path:
    heartbeat_dir.mkdir(parents=True, exist_ok=True)
    path = heartbeat_dir / name
    path.write_text(f"{time.time():.0f}\n", encoding="ascii")
    if (heartbeat_dir, name) not in _CODE_NOTED:  # once per process: which build this service runs
        (heartbeat_dir / f"{name}{CODE_SUFFIX}").write_text(f"{code_fingerprint()}\n", encoding="ascii")
        _CODE_NOTED.add((heartbeat_dir, name))
    return path


@functools.cache
def code_fingerprint() -> str:
    """The installed clipforge code (every .py file of the package, path and bytes), as 12 hex digits. Services
    started from the same build report the same value; `cf selftest` compares them (2026-12-18: the worker ran an older
    build than the bot for hours after a partial deploy, and could no longer read the shared config)."""
    import clipforge

    root = Path(clipforge.__file__).parent
    digest = hashlib.sha256()
    for f in sorted(root.rglob("*.py")):
        digest.update(f.relative_to(root).as_posix().encode())
        digest.update(f.read_bytes())
    return digest.hexdigest()[:12]


def code_of(heartbeat_dir: Path, name: str) -> str | None:
    """The code fingerprint a service wrote when it started, or None (not started since this check existed)."""
    try:
        return (heartbeat_dir / f"{name}{CODE_SUFFIX}").read_text(encoding="ascii").strip() or None
    except FileNotFoundError:
        return None


def age_s(heartbeat_dir: Path, name: str, *, now: float | None = None) -> float | None:
    """Seconds since the last beat, or None if there has never been one."""
    path = heartbeat_dir / name
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return None
    return max(0.0, (now if now is not None else time.time()) - mtime)


def is_healthy(heartbeat_dir: Path, name: str, *, max_age_s: float = STALE_AFTER_S) -> bool:
    age = age_s(heartbeat_dir, name)
    return age is not None and age <= max_age_s


def main(argv: list[str] | None = None) -> int:
    """`python -m clipforge.heartbeat <name>`: exit 0 if healthy (Docker HEALTHCHECK)."""
    import os
    import sys

    args = sys.argv[1:] if argv is None else argv
    name = args[0] if args else os.environ.get("CLIPFORGE_SERVICE", "worker")
    data_dir = Path(os.environ.get("CLIPFORGE_DATA_DIR", "data"))
    return 0 if is_healthy(data_dir / "heartbeat", name) else 1


if __name__ == "__main__":
    raise SystemExit(main())
