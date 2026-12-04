"""Run Alembic migrations programmatically (no alembic.ini needed at runtime)."""

from __future__ import annotations

import fcntl
from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def alembic_config(database_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def _lock_path(database_url: str) -> Path | None:
    """A lock file next to a SQLite database file; None for in-memory or non-SQLite URLs."""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return None
    db = database_url[len(prefix) :]
    if not db or db == ":memory:":
        return None
    return Path(db).with_name(Path(db).name + ".migrate.lock")


def upgrade(database_url: str, revision: str = "head") -> None:
    """Upgrade under a file lock: the worker, bot and chat services start together and each migrates first; without
    the lock two of them ran the same migration at once (2026-12-01: "duplicate column name"). The second waits,
    then finds the database already at head."""
    lock = _lock_path(database_url)
    if lock is None:
        command.upgrade(alembic_config(database_url), revision)
        return
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            command.upgrade(alembic_config(database_url), revision)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
