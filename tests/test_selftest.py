"""`cf selftest` (2026-12-17). These tests check its logic with mocks; the point of the command is that it runs the
real calls against the real services after every deploy (`make up`), which no mocked test can replace."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import selftest
from clipforge.config import Settings, load_settings
from clipforge.db import EventRow, make_session_factory, session_scope
from clipforge.review import alerts

NOW = datetime(2026, 12, 17, 22, 0, tzinfo=UTC)
KEY = "up-secret-key-123456"


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def up_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("UPLOAD_POST_API_KEY", KEY)
    return load_settings()


def _profile(accounts: dict[str, Any], **extra: Any) -> httpx.Response:
    profile = {"username": "u", "social_accounts": accounts, **extra}
    return httpx.Response(200, json={"success": True, "profile": profile})


def _user(settings: Settings) -> str:
    return next(iter(settings.app.account_sets.values())).upload_post_user


def _platforms(settings: Settings) -> list[str]:
    return [p.value for p in next(iter(settings.app.account_sets.values())).platforms]


def test_failures_are_reported_scrubbed_and_alerted_once(up_settings: Settings, db: sessionmaker[Session]) -> None:
    def ok(*_a: Any) -> str:
        return "fine"

    def bad(*_a: Any) -> str:
        raise RuntimeError(f"refused with key {KEY}")

    results = selftest.run_selftest(up_settings, db, now=NOW, checks=(("a", ok), ("b", bad)))
    assert [(r.name, r.ok) for r in results] == [("a", True), ("b", False)]
    assert KEY not in results[1].detail
    with session_scope(db) as s:
        rows = s.scalars(select(EventRow).where(EventRow.to_state == alerts.SELFTEST_FAILED)).all()
        assert len(rows) == 1
        assert rows[0].detail.startswith("Clipforge's self-check after the update found a problem:\n- b:")
        assert KEY not in rows[0].detail
    assert alerts.telegram_text(alerts.SELFTEST_FAILED, rows[0].detail) == rows[0].detail  # Carson gets it


def test_all_green_raises_no_alert(up_settings: Settings, db: sessionmaker[Session]) -> None:
    selftest.run_selftest(up_settings, db, now=NOW, checks=(("a", lambda *_a: "fine"),))
    with session_scope(db) as s:
        assert not s.scalars(select(EventRow).where(EventRow.to_state == alerts.SELFTEST_FAILED)).all()


def test_upload_post_connected_accounts(up_settings: Settings, db: sessionmaker[Session]) -> None:
    url = selftest.UPLOAD_POST_URL.format(user=_user(up_settings))
    connected = {p: {"username": "id", "handle": "@h"} for p in _platforms(up_settings)}
    with respx.mock() as router:
        route = router.get(url).mock(return_value=_profile(connected))
        assert "connected" in selftest.check_upload_post(up_settings, db, NOW)
    assert route.calls.last.request.headers["authorization"] == f"Apikey {KEY}"
    assert route.calls.last.request.method == "GET"  # read-only


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"tiktok": ""}, "tiktok not connected"),
        ({"instagram": None}, "instagram not connected"),
        ({"youtube": {"username": "c", "reauth_required": True}}, "youtube needs a re-login"),
    ],
)
def test_upload_post_problems_are_named(
    up_settings: Settings, db: sessionmaker[Session], change: dict[str, Any], expected: str
) -> None:
    accounts = {p: {"username": "id"} for p in _platforms(up_settings)} | change
    with respx.mock() as router:
        router.get(selftest.UPLOAD_POST_URL.format(user=_user(up_settings))).mock(return_value=_profile(accounts))
        with pytest.raises(RuntimeError, match=expected):
            selftest.check_upload_post(up_settings, db, NOW)


def test_upload_post_profile_level_relogin(up_settings: Settings, db: sessionmaker[Session]) -> None:
    accounts = {p: {"username": "id"} for p in _platforms(up_settings)}
    with respx.mock() as router:
        router.get(selftest.UPLOAD_POST_URL.format(user=_user(up_settings))).mock(
            return_value=_profile(accounts, reauth_required=True)
        )
        with pytest.raises(RuntimeError, match="the profile needs a re-login"):
            selftest.check_upload_post(up_settings, db, NOW)


def test_disk_check(settings: Settings, db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    class Usage:
        free = 10 * 10**9

    monkeypatch.setattr(selftest.shutil, "disk_usage", lambda _p: Usage())
    with pytest.raises(RuntimeError, match="only 10 GB free"):
        selftest.check_disk(settings, db, NOW)


def test_gemini_ping_goes_through_the_caps_and_records_cost(settings: Settings, db: sessionmaker[Session]) -> None:
    from clipforge.db import CostRow
    from clipforge.rank.crowd.gemini_client import GeminiClient

    class Usage:
        total_input_tokens, total_output_tokens, total_thought_tokens = 20, 5, 0

    class Interaction:
        status, output_text, usage = "completed", '{"ok": true}', Usage()

    sent: list[dict[str, Any]] = []

    class Interactions:
        def create(self, **body: Any) -> Interaction:
            sent.append(body)
            return Interaction()

    class Sdk:
        interactions = Interactions()

    client = GeminiClient("k", ledger=db, app=settings.app, sdk=Sdk())
    assert client.ping(settings.app.gemini.judge_model) == {"ok": True}
    assert sent[0]["store"] is False
    assert "temperature" not in sent[0]
    with session_scope(db) as s:
        assert s.scalars(select(CostRow)).all()  # the real call's usage is recorded


def test_every_running_service_must_run_this_build(settings: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-18: the worker ran older code than the bot for hours after a partial deploy."""
    from clipforge import heartbeat

    hb = settings.heartbeat_dir
    for name in ("worker", "bot"):
        heartbeat.beat(hb, name)  # also records this build for the service
    assert "worker, bot on this build" in selftest.check_same_code(settings, db, NOW)
    (hb / "bot.code").write_text("0123456789ab\n")
    with pytest.raises(RuntimeError, match="the bot runs different code than this build"):
        selftest.check_same_code(settings, db, NOW)
    (hb / "bot.code").unlink()
    with pytest.raises(RuntimeError, match="the bot started before this check existed"):
        selftest.check_same_code(settings, db, NOW)
    (hb / "bot").unlink()  # not running: not checked
    assert "worker on this build" in selftest.check_same_code(settings, db, NOW)


def test_the_code_fingerprint_is_stable() -> None:
    from clipforge import heartbeat

    assert heartbeat.code_fingerprint() == heartbeat.code_fingerprint()
    assert len(heartbeat.code_fingerprint()) == 12
