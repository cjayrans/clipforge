"""Fixes Carson can start from Telegram (2026-12-17), each only after he taps Confirm on the assistant's proposal.

- Run tonight's clip-making again: sets a flag; the worker's `rerun_watch` job (every minute) runs the nightly
  pipeline in the worker process (the only process that runs it), then sends the usual morning summary.
- Restart a service (worker, bot or chat): sets a flag; that service checks it on its own heartbeat, exits, and
  Docker (`restart: unless-stopped`) starts a fresh process (what fixed the 2026-12-17 database error).

Neither approves, publishes, arms an evening or changes a setting. Flags live in `flags` so any process can set them.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from clipforge.db import FlagRow, session_scope
from clipforge.review.service import get_flag, set_flag

log = logging.getLogger(__name__)

RERUN_FLAG = "rerun_tonight_requested"
SERVICES = ("worker", "bot", "chat")


def restart_flag(service: str) -> str:
    return f"restart_requested:{service}"


def nightly_running(session: Session, now: datetime) -> bool:
    from clipforge.pipeline import _night_running

    return _night_running(session, now)


def request_rerun(session: Session, now: datetime) -> None:
    set_flag(session, RERUN_FLAG, now.isoformat())


def request_restart(session: Session, service: str, now: datetime) -> None:
    if service not in SERVICES:
        raise ValueError(f"unknown service {service!r}")
    set_flag(session, restart_flag(service), now.isoformat())


def _take(session: Session, key: str) -> bool:
    if get_flag(session, key) is None:
        return False
    row = session.get(FlagRow, key)
    if row is not None:
        session.delete(row)
    return True


def take_rerun(session: Session) -> bool:
    return _take(session, RERUN_FLAG)


def restart_if_requested(
    factory: sessionmaker[Session],
    service: str,
    *,
    before_exit: Callable[[], None] | None = None,
    exit_process: Callable[[int], object] = os._exit,
) -> bool:
    """Called on a service's heartbeat: exit (Docker restarts it) when Carson asked for it."""
    with session_scope(factory) as s:
        asked = _take(s, restart_flag(service))
    if not asked:
        return False
    log.warning("%s: restart requested from Telegram; exiting so Docker starts a fresh process", service)
    if before_exit is not None:
        try:
            before_exit()
        except Exception:  # noqa: BLE001
            log.exception("%s: cleanup before restart failed", service)
    exit_process(0)
    return True
