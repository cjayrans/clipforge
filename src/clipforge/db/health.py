"""Self-heal after a SQLite "disk I/O error" (2026-12-17).

That night the long-running worker was left with a broken WAL `-shm` mapping (the host had opened the live file; see
`session.refuse_host_live_db`). Every connection in that process failed, while a fresh process read the file fine, so
the 1 am run and the backup died and nothing recovered until a restart. Now a service that hits the error after it has
been up a while writes a marker file and exits; Docker (`restart: unless-stopped`) starts a fresh process, which
reports the restart as a `db_io_error` alert. A fresh process that still fails does not exit again (a restart would
not help; the error is logged and alerted the normal way).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

STARTED = time.monotonic()
MIN_UPTIME_S = 600.0
MARKER = "db_io_restart"


def is_db_io_error(exc: BaseException) -> bool:
    seen: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in seen and len(seen) < 10:
        seen.append(cur)
        if isinstance(cur, sqlite3.OperationalError) and "disk i/o error" in str(cur).lower():
            return True
        if "(sqlite3.OperationalError) disk I/O error" in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def marker_path(heartbeat_dir: Path, service: str) -> Path:
    return heartbeat_dir / f"{MARKER}.{service}"


def restart_on_db_io_error(
    exc: BaseException,
    *,
    service: str,
    heartbeat_dir: Path,
    uptime_s: float | None = None,
    exit_process: Callable[[int], object] = os._exit,
) -> bool:
    """Exit the process (Docker restarts it) when `exc` is a disk I/O error and the process has been up a while."""
    if not is_db_io_error(exc):
        return False
    up = time.monotonic() - STARTED if uptime_s is None else uptime_s
    if up < MIN_UPTIME_S:
        log.error("%s: database disk I/O error %.0f s after start; not restarting again", service, up)
        return False
    try:
        heartbeat_dir.mkdir(parents=True, exist_ok=True)
        marker_path(heartbeat_dir, service).write_text(datetime.now(UTC).isoformat())
    except OSError:
        log.exception("%s: could not write the restart marker", service)
    log.critical("%s: database disk I/O error; exiting so Docker starts a fresh process", service)
    exit_process(1)
    return True


def report_db_io_restart(session: Session, heartbeat_dir: Path, service: str) -> bool:
    """At start-up: if this service restarted itself after a disk I/O error, raise the alert and clear the marker."""
    from clipforge.review import alerts

    marker = marker_path(heartbeat_dir, service)
    if not marker.is_file():
        return False
    at = marker.read_text().strip()
    alerts.raise_alert(
        session, alerts.DB_IO_ERROR, service, f"The {service} could not read the database ({at}) and restarted itself."
    )
    marker.unlink(missing_ok=True)
    return True
