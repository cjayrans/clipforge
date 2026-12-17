"""Troubleshooting from Telegram (2026-12-17): the chat log, read-only tools, fix actions behind Confirm, and the
diagnosis Clipforge starts by itself when something fails. Anthropic is mocked at the HTTP layer."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings, load_settings
from clipforge.db import EventRow, make_session_factory, session_scope
from clipforge.rank.claude_client import ClaudeClient
from clipforge.review import actions, alerts, assistant, bot, chatlog, remote, tools
from clipforge.review.bot import BotDeps
from clipforge.review.deliver import deliver_pending_alerts
from clipforge.review.service import get_flag, set_flag
from clipforge.scheduler import worker
from tests.rank.anthropic_mock import FakeAnthropic, json_text, tool_use
from tests.review.fakes import FakeNotifier, make_context, make_update

NOW = datetime(2026, 12, 17, 6, 5, tzinfo=UTC)  # 01:05 Eastern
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


def _client(settings: Settings, db: sessionmaker[Session], fake: FakeAnthropic) -> Any:
    return lambda: ClaudeClient(KEY, ledger=db, app=settings.app, http_client=fake.http_client(), backoff_s=0)


# --- chat log ------------------------------------------------------------------------------------------------------


async def test_every_sent_message_and_question_lands_in_the_chat_log(secret_settings: Settings) -> None:
    inner = FakeNotifier()
    rec = chatlog.RecordingNotifier(inner, secret_settings)
    await rec.send_text(f"5 new clips below. token {TOKEN}")
    chatlog.note(secret_settings, "in", "why were there no clips?", now=datetime.now(UTC))
    rows = chatlog.recent(secret_settings, now=datetime.now(UTC))
    assert [r["dir"] for r in rows] == ["out", "in"]
    assert TOKEN not in json.dumps(rows)
    text = chatlog.render(rows, secret_settings)
    assert "Clipforge" in text
    assert "5 new clips below" in text
    assert "Carson" in text
    assert chatlog.recent(secret_settings, now=datetime.now(UTC) + timedelta(days=3)) == []


async def test_the_assistant_sees_what_it_said(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-17: Carson asked about "5 new clips below" and the bot didn't know it had said it."""
    chatlog.note(secret_settings, "out", "5 new clips below. Tap Approve on the ones you want posted tonight.", now=NOW)
    fake = FakeAnthropic(default=lambda _b: json_text({"reply": "ok", "action": None}))
    assistant.answer_question(secret_settings, db, "why no clips?", now=NOW + timedelta(minutes=5),
                              client_factory=_client(secret_settings, db, fake))  # fmt: skip
    user = fake.requests[0]["messages"][-1]["content"]
    assert "<conversation>" in user
    assert "5 new clips below" in user
    assert "Ask Claude Code at the laptop" not in fake.requests[0]["system"]


# --- tools ---------------------------------------------------------------------------------------------------------


def test_every_tool_runs_read_only_on_an_empty_system(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    run = tools.make_runner(secret_settings, db, NOW)
    args = {"clip_detail": {"clip_id": 1}, "source_detail": {"source_id": 1}, "service_log": {"service": "worker"}}
    for t in tools.TOOLS:
        out = run(t.name, args.get(t.name, {}))
        assert isinstance(out, str)
        assert out
    with session_scope(db) as s:
        assert s.scalars(select(EventRow)).all() == []  # nothing written
    for d in tools.definitions():
        assert d["strict"] is True
        assert d["input_schema"]["additionalProperties"] is False
        assert not any(w in d["name"] for w in ("like", "follow", "comment", "dm"))  # COMPLIANCE #8


def _union_params(schema: object) -> int:
    """Parameters whose type is a union (anyOf or a type list), counted the way the API's 16-limit counts them."""
    if isinstance(schema, list):
        return sum(_union_params(x) for x in schema)
    if not isinstance(schema, dict):
        return 0
    n = sum(1 for p in schema.get("properties", {}).values() if "anyOf" in p or isinstance(p.get("type"), list))
    return n + sum(_union_params(v) for v in schema.values() if isinstance(v, (dict, list)))


def test_the_request_stays_under_the_api_union_parameter_limit() -> None:
    """2026-12-17: 19 nullable parameters across the tools and the answer schema made every question a 400
    ("too many parameters with union types ... limit: 16"); Carson saw "the AI service didn't respond"."""
    from clipforge.review.assistant import SCHEMA

    total = _union_params([d["input_schema"] for d in tools.definitions()]) + _union_params(SCHEMA)
    assert total <= 16
    assert _union_params([d["input_schema"] for d in tools.definitions()]) == 0


def test_zero_and_empty_tool_arguments_mean_the_defaults(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    run = tools.make_runner(secret_settings, db, NOW)
    for t in tools.TOOLS:
        props = t.definition()["input_schema"]["properties"]
        args = {k: (0 if v.get("type") == "integer" else "") for k, v in props.items() if "enum" not in v}
        if t.name in ("clip_detail", "source_detail"):
            continue
        if t.name == "service_log":
            args["service"] = "worker"
        assert run(t.name, args)


def test_the_log_tool_filters_by_time_and_text_and_hides_secrets(secret_settings: Settings) -> None:
    logs = secret_settings.data_dir / "logs"
    logs.mkdir(parents=True)
    (logs / "worker.log").write_text(
        "2026-12-17 03:00:00,000 INFO x: old line\n"
        "2026-12-17 06:00:00,545 ERROR clipforge.scheduler.worker: job nightly_pipeline failed\n"
        "Traceback (most recent call last):\n"
        f"sqlite3.OperationalError: disk I/O error {KEY}\n"
        "2026-12-17 06:01:00,000 INFO y: fine\n"
    )
    run = tools.make_runner(secret_settings, make_session_factory_for(secret_settings), NOW)
    out = run("service_log", {"service": "worker", "minutes": 30, "contains": "error", "max_lines": None})
    assert "nightly_pipeline failed" in out
    assert "disk I/O error" in out  # the traceback follows its line
    assert "old line" not in out
    assert "fine" not in out
    assert KEY not in out
    assert "unknown service" in run("service_log", {"service": "nope"})


def test_jobs_tool_shows_the_last_outcome(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    worker.note_job(secret_settings, "nightly_pipeline", NOW, error="OperationalError: disk I/O error")
    out = tools.make_runner(secret_settings, db, NOW)("jobs", {})
    assert "nightly_pipeline: last ran Thu Dec 17 01:05: FAILED: OperationalError: disk I/O error" in out
    worker.note_job(secret_settings, "nightly_pipeline", NOW + timedelta(hours=1))
    out = tools.make_runner(secret_settings, db, NOW)("jobs", {})
    assert "OK (last failure Thu Dec 17 01:05" in out


def test_database_check_tool(secret_settings: Settings, db: sessionmaker[Session], engine: Engine) -> None:
    out = tools.make_runner(secret_settings, db, NOW)("database_check", {})
    assert out.startswith("database check")


def make_session_factory_for(settings: Settings) -> sessionmaker[Session]:
    from clipforge.db import make_engine

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return make_session_factory(make_engine(f"sqlite:///{settings.data_dir / 'x.db'}"))


def test_a_question_can_look_things_up_before_answering(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        alerts.raise_alert(s, alerts.JOB_FAILED, "nightly_pipeline", "Job nightly_pipeline failed: disk I/O error")
    fake = FakeAnthropic(
        tool_use(
            "events",
            {"entity": "alert", "kind": None, "entity_id": None, "hours": 24, "limit": None},
            model="claude-sonnet-5-5",
        ),  # fmt: skip
        lambda body: json_text({"reply": "The 1 am run couldn't read the database.", "action": None}),
    )
    ans = assistant.answer_question(secret_settings, db, "why no clips?", now=NOW,
                                    client_factory=_client(secret_settings, db, fake))  # fmt: skip
    assert ans.reply == "The 1 am run couldn't read the database."
    fed = fake.requests[1]["messages"][-1]["content"][0]
    assert fed["type"] == "tool_result"
    assert "nightly_pipeline failed: disk I/O error" in fed["content"]
    with session_scope(db) as s:
        ev = s.scalars(select(EventRow).where(EventRow.entity == assistant.ENTITY)).one()
        assert "Looked at: events" in (ev.detail or "")


# --- fix actions ---------------------------------------------------------------------------------------------------


def test_rerun_and_restart_are_proposed_then_run_only_on_confirm(
    secret_settings: Settings, db: sessionmaker[Session]
) -> None:
    with session_scope(db) as s:
        rerun = actions.describe(s, secret_settings, actions.Action("rerun_tonight", {}, "x"))
        restart = actions.describe(s, secret_settings, actions.Action("restart_service", {"service": "worker"}, "x"))
        bad = actions.describe(s, secret_settings, actions.Action("restart_service", {"service": "docker"}, "x"))
    assert rerun is not None
    assert restart is not None
    assert restart.summary.startswith("Restart the clip-making")
    assert bad is None
    with session_scope(db) as s:
        assert get_flag(s, remote.RERUN_FLAG) is None  # describing changes nothing
    rt = actions.Runtime(settings=secret_settings, factory=db, clock=lambda: NOW)
    actions._sync(rt, rerun)
    actions._sync(rt, restart)
    with session_scope(db) as s:
        assert get_flag(s, remote.RERUN_FLAG) is not None
        assert get_flag(s, remote.restart_flag("worker")) is not None


def test_no_rerun_or_worker_restart_while_clips_are_being_made(
    secret_settings: Settings, db: sessionmaker[Session]
) -> None:
    from clipforge.pipeline import NIGHT_RUNNING_FLAG

    with session_scope(db) as s:
        set_flag(s, NIGHT_RUNNING_FLAG, (NOW - timedelta(minutes=10)).isoformat())
    rt = actions.Runtime(settings=secret_settings, factory=db, clock=lambda: NOW)
    with pytest.raises(actions.StaleAction, match="already running"):
        actions._sync(rt, actions.Action("rerun_tonight", {}, "x"))
    with pytest.raises(actions.StaleAction, match="won't restart"):
        actions._sync(rt, actions.Action("restart_service", {"service": "worker"}, "x"))
    actions._sync(rt, actions.Action("restart_service", {"service": "bot"}, "x"))  # the bot is fine to restart


def test_a_requested_restart_exits_once(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    exits: list[int] = []
    cleaned: list[bool] = []
    with session_scope(db) as s:
        remote.request_restart(s, "chat", NOW)
    assert remote.restart_if_requested(db, "chat", before_exit=lambda: cleaned.append(True), exit_process=exits.append)
    assert exits == [0]
    assert cleaned == [True]
    assert not remote.restart_if_requested(db, "chat", exit_process=exits.append)  # the flag is gone
    assert not remote.restart_if_requested(db, "worker", exit_process=exits.append)


def test_the_worker_runs_a_requested_rerun(
    secret_settings: Settings, db: sessionmaker[Session], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(worker, "job_nightly_pipeline", lambda ctx, rerun=False: ran.append(f"night rerun={rerun}"))
    notifier = FakeNotifier()
    ctx = worker.WorkerContext(settings=secret_settings, factory=db, notifier=notifier, clock=lambda: NOW)
    worker.job_rerun_watch(ctx)
    assert ran == []
    with session_scope(db) as s:
        remote.request_rerun(s, NOW)
    worker.job_rerun_watch(ctx)
    worker.job_rerun_watch(ctx)
    assert ran == ["night rerun=True"]
    # asked again while a run is going: told so, not silently dropped
    with session_scope(db) as s:
        remote.request_rerun(s, NOW)
    assert worker._NIGHT_LOCK.acquire(blocking=False)
    try:
        worker.job_rerun_watch(ctx)
    finally:
        worker._NIGHT_LOCK.release()
    assert ran == ["night rerun=True"]
    assert notifier.texts[-1].startswith("A clip-making run is already going")


# --- Clipforge starts the diagnosis itself -------------------------------------------------------------------------


def test_diagnosis_runs_once_per_problem_per_day(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        assert assistant.should_diagnose(s, secret_settings, alerts.JOB_FAILED, "nightly_pipeline", NOW)
        assert not assistant.should_diagnose(s, secret_settings, alerts.JOB_FAILED, "nightly_pipeline", NOW)
        assert assistant.should_diagnose(s, secret_settings, alerts.JOB_FAILED, "url_poller", NOW)  # its own budget
        assert not assistant.should_diagnose(s, secret_settings, alerts.VOD_QUEUED, "x", NOW)  # routine
        assert assistant.should_diagnose(
            s, secret_settings, alerts.JOB_FAILED, "nightly_pipeline", NOW + timedelta(days=1)
        )


async def test_a_failed_night_is_looked_into_and_a_fix_offered(
    secret_settings: Settings, db: sessionmaker[Session]
) -> None:
    with session_scope(db) as s:
        alerts.raise_alert(s, alerts.JOB_FAILED, "nightly_pipeline", "Job nightly_pipeline failed: disk I/O error")
    seen: list[tuple[str, str]] = []

    def fake_diagnose(kind: str, text: str, now: datetime) -> assistant.Answer:
        seen.append((kind, text))
        return assistant.Answer(
            "Tonight's run couldn't read the database. A restart fixes it; then run tonight again.",
            actions.Action("restart_service", {"service": "worker"}, "restart"),
        )

    notifier = FakeNotifier()
    deps = BotDeps(settings=secret_settings, factory=db, notifier=notifier, clock=lambda: NOW, diagnose=fake_diagnose)
    await deliver_pending_alerts(db, notifier, on_problem=bot._problem_hook(deps))
    import asyncio

    await asyncio.gather(*list(bot._BACKGROUND))
    assert seen == [("job_failed", "Job nightly_pipeline failed: disk I/O error")]
    assert notifier.texts[-1].startswith("Tonight's run couldn't read the database.")
    assert "Confirm: Restart the clip-making" in notifier.texts[-1]
    await deliver_pending_alerts(db, notifier, on_problem=bot._problem_hook(deps))  # nothing new: no second one
    assert len(seen) == 1


def test_a_diagnosis_question_says_it_was_not_carson(secret_settings: Settings, db: sessionmaker[Session]) -> None:
    fake = FakeAnthropic(default=lambda _b: json_text({"reply": "Harmless: Telegram timed out once.", "action": None}))
    ans = assistant.diagnose(secret_settings, db, alerts.JOB_FAILED, "Job url_poller failed: TimedOut", now=NOW,
                             client_factory=_client(secret_settings, db, fake))  # fmt: skip
    assert ans.reply.startswith("Harmless")
    assert "[Not from Carson" in fake.requests[0]["messages"][-1]["content"]
    with session_scope(db) as s:
        ev = s.scalars(select(EventRow).where(EventRow.entity == assistant.ENTITY)).one()
        assert ev.actor == "system"


async def test_owner_messages_are_logged_for_the_assistant(
    secret_settings: Settings, db: sessionmaker[Session]
) -> None:
    deps = BotDeps(settings=secret_settings, factory=db, notifier=FakeNotifier(), clock=lambda: NOW,
                   ask=lambda q, a, n: assistant.Answer("Looked: the run failed."))  # fmt: skip
    update = make_update(111)
    update.effective_message.text = "why no clips?"
    update.effective_message.reply_to_message = None
    await bot.on_text(update, make_context(deps))
    rows = chatlog.recent(secret_settings, now=NOW)
    assert [(r["dir"], r["text"]) for r in rows] == [("in", "why no clips?"), ("out", "Looked: the run failed.")]
