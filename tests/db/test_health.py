"""2026-12-17: a service whose database connections hit "disk I/O error" restarts itself (Docker brings it back)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from clipforge.db import EventRow
from clipforge.db.health import is_db_io_error, marker_path, report_db_io_restart, restart_on_db_io_error
from clipforge.review import alerts


def _wrapped() -> Exception:
    try:
        try:
            raise sqlite3.OperationalError("disk I/O error")
        except sqlite3.OperationalError as inner:
            raise OperationalError("PRAGMA foreign_key_check", {}, inner) from inner
    except OperationalError as exc:
        return exc


def test_disk_io_error_is_recognised_through_the_chain() -> None:
    assert is_db_io_error(_wrapped())
    assert not is_db_io_error(sqlite3.OperationalError("database is locked"))
    assert not is_db_io_error(ValueError("disk"))


def test_long_running_service_exits_and_reports_after_restart(tmp_path: Path, session: Session) -> None:
    exits: list[int] = []
    assert restart_on_db_io_error(_wrapped(), service="worker", heartbeat_dir=tmp_path, uptime_s=3600,
                                  exit_process=exits.append)  # fmt: skip
    assert exits == [1]
    assert marker_path(tmp_path, "worker").is_file()
    assert report_db_io_restart(session, tmp_path, "worker")
    alert = session.query(EventRow).filter_by(entity=alerts.ALERT_ENTITY, to_state=alerts.DB_IO_ERROR).one()
    assert "restarted itself" in (alert.detail or "")
    assert not marker_path(tmp_path, "worker").exists()
    assert not report_db_io_restart(session, tmp_path, "worker")
    assert alerts.telegram_text(alerts.DB_IO_ERROR, alert.detail or "")


def test_fresh_process_or_other_errors_never_exit(tmp_path: Path) -> None:
    exits: list[int] = []
    assert not restart_on_db_io_error(_wrapped(), service="bot", heartbeat_dir=tmp_path, uptime_s=30,
                                      exit_process=exits.append)  # fmt: skip
    assert not restart_on_db_io_error(ValueError("x"), service="bot", heartbeat_dir=tmp_path, uptime_s=3600,
                                      exit_process=exits.append)  # fmt: skip
    assert exits == []
