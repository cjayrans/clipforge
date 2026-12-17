"""2026-12-17: the live database is never opened from the macOS host (it broke the running worker's WAL `-shm`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from clipforge.db import session as db_session
from clipforge.db.session import ALLOW_HOST_DB, LIVE_DB, HostDatabaseRefused, make_engine, refuse_host_live_db


@pytest.fixture
def on_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_session, "in_container", lambda: False)
    monkeypatch.delenv(ALLOW_HOST_DB, raising=False)


def test_live_db_path_is_the_repo_data_file() -> None:
    assert LIVE_DB.parts[-2:] == ("data", "clipforge.db")
    assert (LIVE_DB.parent.parent / "pyproject.toml").is_file()


@pytest.mark.usefixtures("on_host")
def test_host_refuses_the_live_database() -> None:
    with pytest.raises(HostDatabaseRefused, match="docker compose exec -T worker cf"):
        refuse_host_live_db(LIVE_DB)
    with pytest.raises(HostDatabaseRefused):
        make_engine(f"sqlite:///{LIVE_DB}")


@pytest.mark.usefixtures("on_host")
def test_other_databases_and_the_override_are_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_host_live_db(tmp_path / "data" / "clipforge.db")  # a test database: fine
    make_engine(f"sqlite:///{tmp_path / 'x.db'}").dispose()
    monkeypatch.setenv(ALLOW_HOST_DB, "1")
    refuse_host_live_db(LIVE_DB)


def test_inside_docker_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_session, "in_container", lambda: True)
    refuse_host_live_db(LIVE_DB)
