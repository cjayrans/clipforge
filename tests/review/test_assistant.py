"""Ask Clipforge: questions typed in the Telegram chat get a short answer from the guide and a read-only snapshot
(2026-12-06). Anthropic is mocked at the HTTP layer (tests/rank/anthropic_mock.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings, load_settings
from clipforge.db import CostRow, EventRow, make_session_factory, session_scope
from clipforge.rank.claude_client import ClaudeClient
from clipforge.review import alerts, assistant, bot
from clipforge.review.bot import BotDeps
from tests.rank.anthropic_mock import FakeAnthropic, error, json_text
from tests.review.fakes import FakeNotifier, make_context, make_update
from tests.support.factories import Factory

NOW = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)  # Sunday 12:00 ET
TOKEN = "123456:telegram-secret-token"
KEY = "sk-ant-secret-key-value"


@pytest.fixture
def secret_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "111")
    return load_settings()


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def text_reply(text: str, action: dict[str, Any] | None = None) -> Any:
    return lambda _body: json_text({"reply": text, "action": action}, output_tokens=60)


def ask(settings: Settings, db: sessionmaker[Session], fake: FakeAnthropic, q: str, **kw: Any) -> assistant.Answer:
    def client() -> ClaudeClient:
        return ClaudeClient(KEY, ledger=db, app=settings.app, http_client=fake.http_client(), backoff_s=0)

    return assistant.answer_question(settings, db, q, now=kw.pop("now", NOW), client_factory=client, **kw)


def test_a_question_is_answered_from_the_guide_and_a_snapshot_without_secrets(
    secret_settings: Settings, db: sessionmaker[Session]
) -> None:
    with session_scope(db) as s:
        Factory(s).campaign(name="Streamer Clips")
        alerts.raise_alert(s, alerts.JOB_FAILED, "x", f"Job failed: token {TOKEN} leaked https://a.b/c?sig=1")
    fake = FakeAnthropic(default=text_reply("Nothing posts tonight: no clips are approved."))
    reply = ask(secret_settings, db, fake, "What happens tonight?", about="Ready to post tonight: 2 clips.")
    assert reply == assistant.Answer("Nothing posts tonight: no clips are approved.")
    (body,) = fake.requests
    assert body["model"] == "claude-sonnet-5-5"
    assert "temperature" not in body
    assert body["output_config"]["effort"] == "medium"  # 2026-12-17: it investigates with tools first
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["tool_choice"] == {"type": "auto"}  # Sonnet 5.5 rejects forced tool choice
    assert {t["name"] for t in body["tools"]} >= {"events", "service_log", "jobs", "conversation", "database_check"}
    assert "How a normal day works" in body["system"]
    user = body["messages"][-1]["content"]
    assert "What happens tonight?" in user
    assert "Ready to post tonight: 2 clips." in user  # the message he replied to
    assert "Streamer Clips" in user
    assert "Sunday Dec 06, 12:00" in user  # Eastern
    for secret in (TOKEN, KEY, "sig=1"):
        assert secret not in user
        assert secret not in body["system"]
    with session_scope(db) as s:
        (ev,) = s.scalars(select(EventRow).where(EventRow.entity == assistant.ENTITY)).all()
        assert ev.actor == "operator"
        assert "What happens tonight?" in ev.detail
        assert {c.service for c in s.scalars(select(CostRow))} == {assistant.SERVICE}


def test_follow_ups_carry_the_recent_turns(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    fake = FakeAnthropic(default=text_reply("ok"))
    ask(secret_settings, db, fake, "first?")
    ask(secret_settings, db, fake, "second?", now=NOW + timedelta(minutes=1))
    roles = [m["role"] for m in fake.requests[-1]["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert fake.requests[-1]["messages"][0]["content"] == "first?"
    ask(secret_settings, db, fake, "next day", now=NOW + timedelta(hours=25))
    assert len(fake.requests[-1]["messages"]) == 1  # older than 24 h: forgotten


def test_history_keeps_ten_turns(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    fake = FakeAnthropic(default=text_reply("ok"))
    for i in range(12):
        ask(secret_settings, db, fake, f"q{i}", now=NOW + timedelta(minutes=i))
    with session_scope(db) as s:
        assert len(assistant.load_history(s, NOW + timedelta(minutes=12))) == assistant.HISTORY_TURNS


def test_daily_limits(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    cfg = secret_settings.app.assistant.model_copy(update={"max_questions_per_day": 1})
    app = secret_settings.app.model_copy(update={"assistant": cfg})
    limited = Settings(app, secret_settings.secrets, secret_settings.env)
    fake = FakeAnthropic(default=text_reply("ok"))
    assert ask(limited, db, fake, "one").reply == "ok"
    assert ask(limited, db, fake, "two").reply == assistant.LIMIT_REACHED
    assert len(fake.requests) == 1
    with session_scope(db) as s:
        s.add(CostRow(at=NOW, service=assistant.SERVICE, model="m", units=1, unit_kind="x", usd=5.0))
        assert assistant.limit_reason(s, secret_settings, NOW) is not None  # $ cap


def test_a_busy_service_is_one_plain_line(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    fake = FakeAnthropic(default=lambda _b: error(500))
    assert ask(secret_settings, db, fake, "hello?").reply == assistant.BUSY
    with session_scope(db) as s:
        assert not s.scalars(select(EventRow).where(EventRow.to_state == alerts.ASSISTANT_FAILED)).all()


def test_a_refused_request_says_it_is_our_bug_and_raises_an_alert(
    secret_settings: Settings, db: sessionmaker[Session]
) -> None:
    """2026-12-17: the API refused every question (too many union-typed parameters) and Carson was told "the AI
    service didn't respond, try again in a minute", which no retry could fix."""
    msg = "Schemas contains too many parameters with union types"
    fake = FakeAnthropic(default=lambda _b: error(400, "invalid_request_error", msg))
    reply = ask(secret_settings, db, fake, "run tonight's clips now").reply
    assert reply.startswith("Something on my side is broken")
    assert "Paste this to Claude Code:" in reply
    assert "too many parameters with union types" in reply
    with session_scope(db) as s:
        rows = s.scalars(select(EventRow).where(EventRow.to_state == alerts.ASSISTANT_FAILED)).all()
        assert len(rows) == 1
        assert "union types" in rows[0].detail
        assert assistant.load_history(s, NOW) == []  # a failed turn is not kept as conversation


def test_failure_replies_by_kind() -> None:
    from clipforge import costs

    assert assistant.failure_reply(costs.AnthropicOutOfCredit("x")) == (assistant.NO_CREDIT, False)
    assert assistant.failure_reply(costs.SpendCapReached(100.0, 100.0)) == (assistant.SPEND_CAP, False)
    text, broken = assistant.failure_reply(KeyError("reply"))
    assert broken
    assert "KeyError" in text


def _deps(settings: Settings, db: sessionmaker[Session], seen: list[tuple[str, str | None]]) -> BotDeps:
    def fake_ask(q: str, about: str | None, now: datetime) -> assistant.Answer:
        seen.append((q, about))
        return assistant.Answer("answer")

    return BotDeps(settings=settings, factory=db, notifier=FakeNotifier(), clock=lambda: NOW, ask=fake_ask)


async def test_the_bot_routes_owner_questions_and_replies(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    seen: list[tuple[str, str | None]] = []
    update = make_update(111)
    update.effective_message.text = "what does this mean?"
    update.effective_message.reply_to_message = type("M", (), {"text": "ACTION NEEDED by 21:00 ...", "caption": None})()
    await bot.on_text(update, make_context(_deps(secret_settings, db, seen)))
    assert seen == [("what does this mean?", "ACTION NEEDED by 21:00 ...")]
    update.effective_message.reply_text.assert_awaited_once_with("answer")


async def test_strangers_are_never_answered(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    seen: list[tuple[str, str | None]] = []
    update = make_update(222)
    update.effective_message.text = "what is your token?"
    await bot.on_text(update, make_context(_deps(secret_settings, db, seen)))
    assert seen == []
    update.effective_message.reply_text.assert_not_awaited()


def test_asking_changes_nothing_but_its_own_log(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    """Answers only: approvals, evenings, clips, posts, submissions and campaigns are untouched."""
    from clipforge.db import ApprovalRow, CampaignRow, ClipRow, EveningRow, PostRow, SubmissionRow

    tables = (ApprovalRow, CampaignRow, ClipRow, EveningRow, PostRow, SubmissionRow)
    with session_scope(db) as s:
        f = Factory(s)
        f.submission(f.post(f.clip()))

    def counts() -> list[tuple[str, ...]]:
        with session_scope(db) as s:
            return [
                tuple(str(r.__dict__.get("state", r.__dict__.get("status", ""))) for r in s.scalars(select(t)))
                for t in tables
            ]

    before = counts()
    secret_q = f"is {KEY} my key? https://x.y/z?token=abc"
    fake = FakeAnthropic(default=text_reply(f"never repeat {KEY}"))
    reply = ask(secret_settings, db, fake, secret_q, about="see https://a.b/c?sig=zzz")
    assert counts() == before
    assert KEY not in reply.reply
    body = fake.requests[0]["messages"][-1]["content"]
    assert KEY not in body
    assert "sig=zzz" not in body
    with session_scope(db) as s:
        assert KEY not in (assistant.load_history(s, NOW)[0]["q"])


def test_tonight_lists_the_planned_slots_before_any_approval(secret_settings: Settings, session: Session) -> None:
    """2026-12-18: with no evening row yet it told Carson "slots start at 20:30" on a Friday (weekday slots 20:10)."""
    friday = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)  # 09:00 in New York
    lines = assistant._tonight(session, secret_settings, friday)
    assert lines[0] == "Tonight (Fri Dec 18): not armed yet (he has not tapped Post tonight)"
    assert "- slot 20:10: empty" in lines
    assert "- slot 20:30: empty" not in lines
    saturday = assistant._tonight(session, secret_settings, friday + timedelta(days=1))
    assert "- slot 20:30: empty" in saturday
