"""D6: the job table, triggers, error isolation and every job running against a temp database."""

from __future__ import annotations

import sys
import types
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from clipforge import heartbeat, pipeline
from clipforge.config import Settings, load_settings
from clipforge.db import EventRow, PostRow, SubmissionRow, make_session_factory
from clipforge.db.migrate import upgrade
from clipforge.publish.dispatcher import skip_evening
from clipforge.scheduler import worker
from clipforge.scheduler.worker import (
    JobSpec,
    WorkerContext,
    build_jobs,
    guarded,
    make_scheduler,
    resolve_optional,
)
from clipforge.schemas import PostState
from tests.publish.test_dispatcher import approved_clip
from tests.review.fakes import FakeNotifier
from tests.support.factories import Factory
from tests.track.helpers import real_post, submission

NY = ZoneInfo("America/New_York")
ARM_AT = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)  # Mon 20:00 ET
FIRST_SLOT = datetime(2026, 11, 24, 1, 10, tzinfo=UTC)  # Mon 20:10 ET

EXPECTED_JOBS = {
    # finder-v3
    "campaign_discovery",
    "cr_submit",
    "cr_preflight",
    "cr_rejections",
    "chat_watch",
    "weekly_gaps",
    "vod_discovery",
    "nightly_pipeline",
    "purge_sources",
    "backup_db",
    "youtube_views",
    "arm_message",
    "slot_dispatcher",
    "url_poller",
    "submit_reminders",
    "weekly_report",
    "weekly_learning",
    "monthly_report",
    "heartbeat",
    "rerun_watch",
}


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


def make_ctx(settings: Settings, engine: Engine, notifier: FakeNotifier, now: datetime = FIRST_SLOT) -> WorkerContext:
    return WorkerContext(settings=settings, factory=make_session_factory(engine), notifier=notifier, clock=lambda: now)


def fire(settings: Settings, job_id: str, after: datetime) -> datetime:
    spec = next(s for s in build_jobs(settings) if s.id == job_id)
    nxt = spec.trigger.get_next_fire_time(None, after)
    assert nxt is not None
    return nxt.astimezone(NY)


# --- the table ----------------------------------------------------------


def test_every_architecture_job_exists_once(settings: Settings) -> None:
    ids = [s.id for s in build_jobs(settings)]
    assert len(ids) == len(set(ids))
    assert set(ids) == EXPECTED_JOBS


@pytest.mark.parametrize(
    ("job_id", "after", "expected"),
    [
        ("vod_discovery", datetime(2026, 11, 23, 12, 0, tzinfo=NY), datetime(2026, 11, 24, 0, 30, tzinfo=NY)),
        ("nightly_pipeline", datetime(2026, 11, 23, 12, 0, tzinfo=NY), datetime(2026, 11, 24, 1, 0, tzinfo=NY)),
        ("purge_sources", datetime(2026, 11, 23, 12, 0, tzinfo=NY), datetime(2026, 11, 24, 3, 30, tzinfo=NY)),
        ("backup_db", datetime(2026, 11, 23, 12, 0, tzinfo=NY), datetime(2026, 11, 24, 4, 0, tzinfo=NY)),
        ("youtube_views", datetime(2026, 11, 23, 12, 30, tzinfo=NY), datetime(2026, 11, 24, 12, 0, tzinfo=NY)),
        ("weekly_report", datetime(2026, 11, 25, 9, 0, tzinfo=NY), datetime(2026, 11, 28, 8, 0, tzinfo=NY)),
        ("weekly_learning", datetime(2026, 11, 25, 9, 0, tzinfo=NY), datetime(2026, 11, 28, 8, 15, tzinfo=NY)),
        ("weekly_learning", datetime(2026, 11, 28, 8, 1, tzinfo=NY), datetime(2026, 11, 28, 8, 15, tzinfo=NY)),
        ("weekly_report", datetime(2026, 11, 28, 8, 1, tzinfo=NY), datetime(2026, 12, 5, 8, 0, tzinfo=NY)),
        ("weekly_gaps", datetime(2026, 11, 28, 9, 0, tzinfo=NY), datetime(2026, 11, 29, 9, 0, tzinfo=NY)),
        ("cr_rejections", datetime(2026, 11, 25, 9, 0, tzinfo=NY), datetime(2026, 11, 28, 7, 30, tzinfo=NY)),
    ],
)
def test_cron_jobs_fire_when_the_architecture_says(
    settings: Settings, job_id: str, after: datetime, expected: datetime
) -> None:
    assert fire(settings, job_id, after) == expected


def test_monthly_report_fires_on_the_first_sunday_only(settings: Settings) -> None:
    at = datetime(2026, 11, 9, 0, 0, tzinfo=NY)
    seen: list[date] = []
    for _ in range(8):
        at = fire(settings, "monthly_report", at + timedelta(minutes=1))
        seen.append(at.date())
        assert (at.hour, at.minute) == (8, 0)
        assert at.weekday() == 6
        assert at.day <= 7
    assert seen[:3] == [date(2026, 12, 6), date(2027, 1, 3), date(2027, 2, 7)]
    assert len({(d.year, d.month) for d in seen}) == 8  # exactly once per month


def test_daily_jobs_are_dst_safe(settings: Settings) -> None:
    # US spring-forward: Sunday 2026-03-08. 04:00 that morning is EDT (UTC-4) = 08:00 UTC; the day before it is EST.
    after_dst = fire(settings, "backup_db", datetime(2026, 3, 8, 0, 0, tzinfo=NY))
    assert after_dst.utcoffset() == timedelta(hours=-4)
    assert after_dst.astimezone(UTC) == datetime(2026, 3, 8, 8, 0, tzinfo=UTC)
    before_dst = fire(settings, "backup_db", datetime(2026, 3, 7, 0, 0, tzinfo=NY))
    assert before_dst.astimezone(UTC) == datetime(2026, 3, 7, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("job_id", "seconds"),
    [("slot_dispatcher", 30), ("url_poller", 30), ("arm_message", 60), ("submit_reminders", 60), ("heartbeat", 60)],
)
def test_interval_jobs(settings: Settings, job_id: str, seconds: int) -> None:
    spec = next(s for s in build_jobs(settings) if s.id == job_id)
    t0 = datetime(2026, 11, 24, 1, 0, 0, tzinfo=UTC)
    first = spec.trigger.get_next_fire_time(None, t0)
    assert first is not None
    second = spec.trigger.get_next_fire_time(first, first)
    assert second is not None
    assert (second - first).total_seconds() == seconds


def test_make_scheduler_registers_all_jobs_with_safe_defaults(settings: Settings, engine: Engine) -> None:
    scheduler = make_scheduler(make_ctx(settings, engine, FakeNotifier()))
    jobs = {j.id: j for j in scheduler.get_jobs()}  # a stopped scheduler reports its pending jobs
    assert set(jobs) == EXPECTED_JOBS
    assert scheduler.timezone == settings.app.tz
    # No job may overlap itself or pile up missed runs (applied as scheduler defaults when it starts).
    defaults = scheduler._job_defaults
    assert defaults["coalesce"] is True
    assert defaults["max_instances"] == 1


# --- error isolation ----------------------------------------------------------


def boom(_ctx: WorkerContext) -> None:
    raise RuntimeError("kaboom")


def alerts_for(session: Session, job_id: str) -> list[EventRow]:
    return list(session.scalars(select(EventRow).where(EventRow.entity == "alert", EventRow.entity_id == job_id)))


def test_a_failing_job_never_raises_and_alerts_once_per_30_minutes(
    settings: Settings, engine: Engine, notifier: FakeNotifier, session: Session
) -> None:
    clock = {"now": FIRST_SLOT}
    ctx = WorkerContext(
        settings=settings, factory=make_session_factory(engine), notifier=notifier, clock=lambda: clock["now"]
    )
    run = guarded(ctx, JobSpec("slot_dispatcher", None, boom))  # type: ignore[arg-type]
    run()
    run()
    session.expire_all()
    (alert,) = alerts_for(session, "slot_dispatcher")
    assert "RuntimeError: kaboom" in alert.detail
    clock["now"] = FIRST_SLOT + timedelta(minutes=29)
    run()
    session.expire_all()
    assert len(alerts_for(session, "slot_dispatcher")) == 1
    clock["now"] = FIRST_SLOT + timedelta(minutes=31)
    run()
    session.expire_all()
    assert len(alerts_for(session, "slot_dispatcher")) == 2


def test_failure_alerts_never_contain_secrets(
    engine: Engine, notifier: FakeNotifier, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UPLOAD_POST_API_KEY", "super-secret-upload-key")
    settings = load_settings()

    def leaky(_ctx: WorkerContext) -> None:
        raise RuntimeError("401 for key super-secret-upload-key")

    guarded(make_ctx(settings, engine, notifier), JobSpec("url_poller", None, leaky))()  # type: ignore[arg-type]
    session.expire_all()
    (alert,) = alerts_for(session, "url_poller")
    assert "super-secret-upload-key" not in alert.detail
    assert "***" in alert.detail


def test_one_failing_job_does_not_stop_the_others(settings: Settings, engine: Engine, notifier: FakeNotifier) -> None:
    ctx = make_ctx(settings, engine, notifier)
    ran: list[str] = []
    runs = [
        guarded(ctx, JobSpec("a", None, boom)),  # type: ignore[arg-type]
        guarded(ctx, JobSpec("b", None, lambda _c: ran.append("b"))),  # type: ignore[arg-type]
    ]
    for r in runs:
        r()
    assert ran == ["b"]


# --- lazy targets ----------------------------------------------------------


def test_resolve_optional() -> None:
    assert resolve_optional("clipforge.does_not_exist_zzz", "f") is None
    assert resolve_optional("clipforge.pipeline", "does_not_exist") is None
    assert resolve_optional("clipforge.heartbeat", "beat") is heartbeat.beat


def test_missing_pipeline_and_purge_are_skipped_quietly(
    settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(pipeline, "run_once", raising=False)
    monkeypatch.delitem(sys.modules, "clipforge.ingest.purge", raising=False)
    monkeypatch.setattr(worker, "resolve_optional", lambda module, attr: None)
    ctx = make_ctx(settings, engine, notifier)
    worker.job_nightly_pipeline(ctx)  # no exception
    worker.job_purge_sources(ctx)


def test_pipeline_and_purge_are_called_when_they_exist(
    settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(pipeline, "run_once", lambda s: calls.append(("run_once", (s,))), raising=False)
    fake = types.ModuleType("clipforge.ingest.purge")
    fake.purge_sources = lambda session, s: calls.append(("purge", (type(session).__name__, s)))  # type: ignore[attr-defined]
    fake.purge_clip_files = lambda session, s, now: calls.append(("clips", (type(session).__name__, s)))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "clipforge.ingest.purge", fake)
    ctx = make_ctx(settings, engine, notifier)
    worker.job_nightly_pipeline(ctx)
    worker.job_purge_sources(ctx)
    assert calls == [("run_once", (settings,)), ("purge", ("Session", settings)), ("clips", ("Session", settings))]


def test_a_crashed_nightly_run_says_so_in_the_morning_summary(
    settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-17: the 1 am run died on a database error, yet the summary said "5 new clips below"."""
    import sqlite3

    def boom(_s: Settings) -> None:
        try:
            raise sqlite3.OperationalError("disk I/O error")
        except sqlite3.OperationalError as exc:
            raise RuntimeError("wrapped") from exc

    monkeypatch.setattr(pipeline, "run_once", boom, raising=False)
    ctx = make_ctx(settings, engine, notifier)
    with pytest.raises(RuntimeError):
        worker.job_nightly_pipeline(ctx)
    text = notifier.texts[-1]
    assert text.startswith("Tonight's run failed, so no new clips: the database could not be read.")
    assert "below" not in text


def test_two_clip_making_runs_never_overlap(
    settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-17: a rerun Carson starts in the afternoon may still be going when the 1 am job fires."""
    import threading

    started, release, runs = threading.Event(), threading.Event(), []

    def slow(_s: Settings) -> None:
        runs.append(1)
        started.set()
        release.wait(5)

    monkeypatch.setattr(pipeline, "run_once", slow, raising=False)
    ctx = make_ctx(settings, engine, notifier)
    first = threading.Thread(target=worker.job_nightly_pipeline, args=(ctx,), kwargs={"rerun": True})
    first.start()
    assert started.wait(5)
    worker.job_nightly_pipeline(ctx)  # the scheduled run while the rerun is going
    release.set()
    first.join(5)
    assert runs == [1]
    assert any(t.startswith("Skipped this clip-making run") for t in notifier.texts)
    assert notifier.texts[-1].startswith("No clips today")  # the rerun's own summary still arrives


def test_a_failed_rerun_is_called_this_run(
    settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_s: Settings) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(pipeline, "run_once", boom, raising=False)
    with pytest.raises(RuntimeError):
        worker.job_nightly_pipeline(make_ctx(settings, engine, notifier), rerun=True)
    assert notifier.texts[-1].startswith("This run failed, so no new clips")


def test_the_jobs_record_survives_jobs_finishing_together(settings: Settings) -> None:
    """2026-12-17: two jobs finishing at once shared one temp file, corrupted jobs.json, and every later note was
    silently dropped, so the assistant said no job had run."""
    import json
    import threading

    at = datetime(2026, 12, 17, 21, 0, tzinfo=UTC)
    threads = [threading.Thread(target=worker.note_job, args=(settings, f"job{i}", at)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = json.loads(worker.jobs_path(settings).read_text())
    assert {f"job{i}" for i in range(20)} <= set(data)
    assert not list(worker.jobs_path(settings).parent.glob("*.tmp"))


def test_a_damaged_jobs_record_is_started_again(settings: Settings) -> None:
    import json

    path = worker.jobs_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"a": 1}\n}{"broken"')
    worker.note_job(settings, "heartbeat", datetime(2026, 12, 17, 21, 0, tzinfo=UTC), error="boom")
    data = json.loads(path.read_text())
    assert data["heartbeat"]["ok"] is False
    assert data["heartbeat"]["last_error"] == "boom"


def test_worker_start_clears_a_night_flag_left_by_a_killed_run(settings: Settings, engine: Engine) -> None:
    from clipforge.db import FlagRow, session_scope
    from clipforge.review.service import set_flag

    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        set_flag(s, pipeline.NIGHT_RUNNING_FLAG, "2026-12-17T21:34:00+00:00")
    with session_scope(factory) as s:
        worker.clear_stale_night_flag(s)
    with session_scope(factory) as s:
        assert s.get(FlagRow, pipeline.NIGHT_RUNNING_FLAG) is None


# --- jobs, end to end ----------------------------------------------------------


def test_heartbeat_job(settings: Settings, engine: Engine, notifier: FakeNotifier) -> None:
    assert heartbeat.age_s(settings.heartbeat_dir, "worker") is None
    worker.job_heartbeat(make_ctx(settings, engine, notifier))
    assert heartbeat.is_healthy(settings.heartbeat_dir, "worker")


def test_evening_jobs_end_to_end(
    factory: Factory, session: Session, settings: Settings, engine: Engine, notifier: FakeNotifier
) -> None:
    approved_clip(factory, session)
    session.commit()

    worker.job_arm_message(make_ctx(settings, engine, notifier, ARM_AT))
    worker.job_arm_message(make_ctx(settings, engine, notifier, ARM_AT + timedelta(minutes=1)))
    assert len(notifier.sent) == 1  # one Arm message per evening
    assert notifier.texts[0].startswith("Ready to post tonight")

    from clipforge.review.evening import arm_evening

    arm_evening(session, settings, ARM_AT + timedelta(minutes=2))
    session.commit()

    worker.job_slot_dispatcher(make_ctx(settings, engine, notifier, FIRST_SLOT))
    session.expire_all()
    posts = session.scalars(select(PostRow)).all()
    assert len(posts) == 2
    assert {p.state for p in posts} == {PostState.LIVE}

    worker.job_url_poller(make_ctx(settings, engine, notifier, FIRST_SLOT))
    worker.job_url_poller(make_ctx(settings, engine, notifier, FIRST_SLOT + timedelta(seconds=30)))
    worker.job_submit_reminders(make_ctx(settings, engine, notifier, FIRST_SLOT + timedelta(minutes=21)))
    assert len(notifier.sent) == 1  # dry run: only the Arm message, no submit messages for fake posts
    session.expire_all()
    assert all(s.notice_sent_at is not None for s in session.scalars(select(SubmissionRow)))
    worker.job_submit_reminders(make_ctx(settings, engine, notifier, FIRST_SLOT + timedelta(minutes=65)))
    assert notifier.texts[-1].startswith("Tonight: 1 clip posted")  # one result message after the last slot


def test_unarmed_evening_is_skipped_by_the_dispatcher_job(
    factory: Factory, session: Session, settings: Settings, engine: Engine, notifier: FakeNotifier
) -> None:
    approved_clip(factory, session)
    session.commit()
    worker.job_slot_dispatcher(make_ctx(settings, engine, notifier, FIRST_SLOT))
    session.expire_all()
    assert session.scalars(select(PostRow)).all() == []
    assert any(e.to_state == "evening_skipped" for e in session.scalars(select(EventRow)))
    _ = skip_evening


def test_report_jobs_write_files_and_send_the_text(
    factory: Factory, session: Session, settings: Settings, engine: Engine, notifier: FakeNotifier
) -> None:
    submission(factory, session, real_post(factory, session))
    session.commit()
    saturday = datetime(2026, 11, 28, 13, 0, tzinfo=UTC)
    worker.job_weekly_report(make_ctx(settings, engine, notifier, saturday))
    assert (settings.reports_dir / "weekly-2026-W48.md").exists()
    assert notifier.texts[-1].startswith("Last 7 days:")  # plain lines; the full digest is the file
    sent = len(notifier.texts)
    worker.job_monthly_report(make_ctx(settings, engine, notifier, datetime(2026, 12, 6, 13, 0, tzinfo=UTC)))
    assert (settings.reports_dir / "monthly-2026-11.md").exists()
    assert len(notifier.texts) == sent  # the monthly report is a file only
    worker.job_weekly_learning(make_ctx(settings, engine, notifier, saturday))
    worker.job_youtube_views(make_ctx(settings, engine, notifier, saturday))  # no key: does nothing


def test_backup_job(settings: Settings, engine: Engine, notifier: FakeNotifier) -> None:
    upgrade(settings.database_url)
    worker.job_backup_db(make_ctx(settings, engine, notifier))
    assert len(list(settings.backups_dir.glob("clipforge-*.db"))) == 1


def test_backup_failure_is_isolated_and_alerted(
    settings: Settings, engine: Engine, notifier: FakeNotifier, session: Session
) -> None:
    # no database file at settings.db_path -> FileNotFoundError inside the job
    guarded(make_ctx(settings, engine, notifier), JobSpec("backup_db", None, worker.job_backup_db))()  # type: ignore[arg-type]
    session.expire_all()
    assert len(alerts_for(session, "backup_db")) == 1


def test_worker_never_runs_live_in_tests(settings: Settings) -> None:
    assert settings.publish_mode.value != "live"
    assert date(2026, 11, 24)  # keep the date import honest for readers of the fixtures above


def test_discovery_runs_every_two_hours_inside_its_jitter_window(settings: Settings) -> None:
    d = settings.app.discovery
    assert d.every_minutes == 120  # Carson 2026-12-06: every 2 hours
    spec = next(s for s in build_jobs(settings) if s.id == "campaign_discovery")
    assert spec.trigger.interval == timedelta(minutes=120)
    assert spec.trigger.jitter == d.jitter_minutes * 60


def test_chat_watch_alerts_once_an_hour_when_the_recorder_is_silent(
    settings: Settings, engine: Engine, notifier: FakeNotifier, session: Session
) -> None:
    from clipforge.scheduler.worker import job_chat_watch

    ctx = make_ctx(settings, engine, notifier)
    job_chat_watch(ctx)
    job_chat_watch(ctx)
    found = list(
        session.scalars(select(EventRow).where(EventRow.entity == "alert", EventRow.to_state == "chat_stopped"))
    )
    assert len(found) == 1
    assert "never run" in found[0].detail


def test_chat_watch_does_not_alert_on_the_first_run_after_the_mac_slept(
    settings: Settings, engine: Engine, notifier: FakeNotifier, session: Session
) -> None:
    """2026-12-14: the Mac slept 12 hours (lid shut on battery); on wake the chat heartbeat was hours old only
    because the chat service had been paused too. The first run after a gap gives it time to beat again."""
    from clipforge.scheduler.worker import job_chat_watch

    def chat_alerts() -> int:
        stmt = select(EventRow).where(EventRow.entity == "alert", EventRow.to_state == "chat_stopped")
        return len(list(session.scalars(stmt)))

    job_chat_watch(make_ctx(settings, engine, notifier, FIRST_SLOT))
    job_chat_watch(make_ctx(settings, engine, notifier, FIRST_SLOT + timedelta(hours=12)))  # woke after 12 h
    assert chat_alerts() == 0
    job_chat_watch(make_ctx(settings, engine, notifier, FIRST_SLOT + timedelta(hours=12, minutes=5)))
    assert chat_alerts() == 1  # still silent 5 minutes after waking: a real stop


def test_a_running_clip_run_is_visible_to_the_assistant(
    settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-17: the assistant took the busy rerun job ("maximum number of running instances") for a stuck one."""
    from clipforge.review.assistant import _run_now

    seen: list[str] = []
    when = datetime(2026, 12, 17, 21, 34, tzinfo=UTC)

    def run(_s: Settings) -> None:
        seen.append(_run_now(settings, when + timedelta(minutes=30)))

    monkeypatch.setattr(pipeline, "run_once", run, raising=False)
    worker.job_nightly_pipeline(make_ctx(settings, engine, notifier, now=when), rerun=True)
    assert seen[0].startswith("IN PROGRESS since Thu Dec 17 16:34 (30 min so far), started from Telegram (rerun)")
    assert "busy, not stuck" in seen[0]
    assert _run_now(settings, when) == "none"  # removed when the run ends
    assert not worker.run_marker_path(settings).exists()
