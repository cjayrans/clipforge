"""APScheduler worker: every job in docs/ARCHITECTURE.md §4.9 (`cf worker`).

Jobs (America/New_York):

- nightly_pipeline: 01:00 daily, `clipforge.pipeline.run_once(settings)` (Phase 2)
- purge_sources: 03:30 daily, `clipforge.ingest.purge.purge_sources` (branch A)
- backup_db: 04:00 daily, SQLite online backup, keep N
- youtube_views: 12:00 daily, view snapshots (needs YOUTUBE_API_KEY)
- arm_message: every 60 s, acts once per evening: Arm / Skip message between its send time and the first slot
- slot_dispatcher: every 30 s, publish due slots on an armed evening
- url_poller: every 30 s, poll Upload-Post, then send Submit-now messages
- submit_reminders: every 60 s, Submit-now safety net and the +20 min reminders
- weekly_report: Sat 08:00, digest to data/reports/ and Telegram
- weekly_learning: Sat 08:15, few-shots for the ranking prompt
- monthly_report: first Sunday 08:00, monthly report with the kill/scale status
- heartbeat: every 60 s, `data/heartbeat/worker`

`arm_message` runs every minute instead of once at 20:00 so a failed send is retried until the first slot; the function
itself sends at most one message per evening (review.evening.send_arm_message). Jobs the Phase 2 / branch A code does
not provide yet (`pipeline.run_once`, `ingest.purge.purge_sources`) are resolved lazily and skipped with a log line.

Every job runs in its own session with error isolation: an exception is logged, becomes an operator alert (at most one
per job per 30 minutes) and never stops the scheduler.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import signal
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.orm import Session, sessionmaker

from clipforge import heartbeat
from clipforge.config import Settings
from clipforge.db import make_engine, make_session_factory, session_scope
from clipforge.db.backup import backup_db
from clipforge.db.health import report_db_io_restart, restart_on_db_io_error
from clipforge.db.migrate import upgrade
from clipforge.publish.dispatcher import dispatch_due_slots, poll_pending_posts
from clipforge.publish.upload_post import UploadPostClient
from clipforge.review import alerts
from clipforge.review.evening import send_arm_message, send_evening_result, send_reminders, send_submission_notices
from clipforge.review.notify import Notifier, clip_text, notifier_from_settings, run_sync
from clipforge.review.service import get_flag, set_flag
from clipforge.track.learning import run_weekly_learning
from clipforge.track.reports import monthly_report, weekly_report
from clipforge.track.youtube_views import YouTubeClient, snapshot_youtube_views

log = logging.getLogger(__name__)

ALERT_THROTTLE = timedelta(minutes=30)
DAILY_MISFIRE_S = 3600  # a daily job still runs if the machine woke up within an hour of its time
TICK_MISFIRE_S = 60


@dataclass
class WorkerContext:
    settings: Settings
    factory: sessionmaker[Session]
    notifier: Notifier
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    upload_client: UploadPostClient | None = None
    youtube_client: YouTubeClient | None = None


@dataclass(frozen=True)
class JobSpec:
    id: str
    trigger: BaseTrigger
    func: Callable[[WorkerContext], None]
    misfire_grace_s: int = TICK_MISFIRE_S


def resolve_optional(module: str, attr: str) -> Callable[..., Any] | None:
    """A function another phase provides, or None while it does not exist yet."""
    try:
        fn = getattr(importlib.import_module(module), attr, None)
    except ModuleNotFoundError as exc:
        if exc.name is not None and module.startswith(exc.name):
            return None
        raise
    return fn if callable(fn) else None


# --------------------------------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------------------------------


def job_heartbeat(ctx: WorkerContext) -> None:
    heartbeat.beat(ctx.settings.heartbeat_dir, "worker")
    from clipforge.review.remote import restart_if_requested

    restart_if_requested(ctx.factory, "worker")  # Carson confirmed a restart in Telegram (2026-12-17)


def job_rerun_watch(ctx: WorkerContext) -> None:
    """Carson confirmed "run tonight's clip-making again" in Telegram: run the nightly job here, in the worker."""
    from clipforge.review.remote import nightly_running, take_rerun

    with session_scope(ctx.factory) as session:
        if not take_rerun(session):
            return
        busy = _NIGHT_LOCK.locked() or nightly_running(session, ctx.clock())
    if busy:
        log.info("rerun_watch: a clip-making run is already going; request dropped")
        run_sync(ctx.notifier.send_text("A clip-making run is already going, so I didn't start another one."))
        return
    log.info("rerun_watch: running the nightly pipeline now (asked from Telegram)")
    job_nightly_pipeline(ctx, rerun=True)


def job_slot_dispatcher(ctx: WorkerContext) -> None:
    with session_scope(ctx.factory) as session:
        dispatch_due_slots(session, ctx.settings, ctx.clock(), client=ctx.upload_client)


def _send_notices(ctx: WorkerContext) -> None:
    with session_scope(ctx.factory) as session:
        run_sync(send_submission_notices(session, ctx.settings, ctx.notifier, ctx.clock()))


def job_url_poller(ctx: WorkerContext) -> None:
    with session_scope(ctx.factory) as session:
        poll_pending_posts(session, ctx.settings, ctx.clock(), client=ctx.upload_client)
    _send_notices(ctx)  # Submit-by-hand goes out only when auto-submit could not do it


def job_submit_reminders(ctx: WorkerContext) -> None:
    _send_notices(ctx)  # safety net if the poller's send failed
    with session_scope(ctx.factory) as session:
        run_sync(send_reminders(session, ctx.settings, ctx.notifier, ctx.clock()))
    with session_scope(ctx.factory) as session:
        run_sync(send_evening_result(session, ctx.settings, ctx.notifier, ctx.clock()))


def job_arm_message(ctx: WorkerContext) -> None:
    with session_scope(ctx.factory) as session:
        run_sync(send_arm_message(session, ctx.settings, ctx.notifier, ctx.clock()))


def job_youtube_views(ctx: WorkerContext) -> None:
    with session_scope(ctx.factory) as session:
        written = snapshot_youtube_views(session, ctx.settings, ctx.clock(), client=ctx.youtube_client)
    log.info("youtube view snapshots written: %d", written)


def job_backup_db(ctx: WorkerContext) -> None:
    path = backup_db(ctx.settings.db_path, ctx.settings.backups_dir, ctx.settings.app.retention.backups_keep)
    log.info("database backup written: %s", path.name)


def job_purge_sources(ctx: WorkerContext) -> None:
    purge = resolve_optional("clipforge.ingest.purge", "purge_sources")
    if purge is None:
        log.info("purge_sources: clipforge.ingest.purge is not available yet; skipping")
        return
    with session_scope(ctx.factory) as session:
        purge(session, ctx.settings)
    purge_clips = resolve_optional("clipforge.ingest.purge", "purge_clip_files")
    if purge_clips is not None:  # rendered clips past retention.clip_days (2026-12-14)
        with session_scope(ctx.factory) as session:
            purge_clips(session, ctx.settings, now=ctx.clock())
    from clipforge.chat.link import purge_old_chat

    purge_old_chat(ctx.factory, ctx.settings, now=ctx.clock())


def job_vod_discovery(ctx: WorkerContext) -> None:
    """moments-v2: propose recent VODs of campaigns' stream channels (the bot sends them with an Add button)."""
    from clipforge.ingest.twitch_helix import HelixClient, discover_vods

    client = HelixClient.from_settings(ctx.settings)
    if client is None:
        log.info("vod_discovery: TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET not set; skipping")
        return
    with session_scope(ctx.factory) as session:
        made = discover_vods(session, ctx.settings, client=client, now=ctx.clock())
    log.info("vod_discovery: %d new proposal(s)", made)


_NIGHT_LOCK = threading.Lock()  # one clip-making run at a time in the worker (scheduled 1 am run or a Telegram rerun)


def job_nightly_pipeline(ctx: WorkerContext, *, rerun: bool = False) -> None:
    run_once = resolve_optional("clipforge.pipeline", "run_once")
    if run_once is None:
        log.info("nightly_pipeline: clipforge.pipeline.run_once is not available yet (Phase 2); skipping")
        return
    if not _NIGHT_LOCK.acquire(blocking=False):
        # 2026-12-17: a rerun Carson started in the afternoon may still be going at 1 am; never run two at once.
        log.warning("nightly_pipeline: another clip-making run is still going; this one is skipped")
        run_sync(ctx.notifier.send_text(
            "Skipped this clip-making run: the one started earlier is still going. Its clips come when it finishes."
        ))  # fmt: skip
        return
    path = run_marker_path(ctx.settings)
    try:
        _write_marker(path, {"started": ctx.clock().astimezone(UTC).isoformat(timespec="seconds"), "rerun": rerun})
        _nightly(ctx, run_once, rerun=rerun)
    finally:
        with contextlib.suppress(OSError):
            path.unlink()
        _NIGHT_LOCK.release()


RUN_MARKER = "clip_run.json"


def run_marker_path(settings: Settings) -> Path:
    """Present while a clip-making run is going (the Telegram assistant's status reads it, 2026-12-17: without it the
    assistant took the busy rerun job for a stuck one). Removed when the run ends and at worker start."""
    return settings.heartbeat_dir / RUN_MARKER


def _write_marker(path: Path, data: dict[str, Any]) -> None:
    import json

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
    except OSError:
        log.warning("could not write the clip-making run marker", exc_info=True)


def clear_stale_night_flag(session: Session) -> None:
    """At worker start no clip-making run can be going in this process: a `nightly_running` flag left by a run the
    restart killed would otherwise block Better moment for up to 6 hours."""
    from clipforge.db import FlagRow
    from clipforge.pipeline import NIGHT_RUNNING_FLAG

    row = session.get(FlagRow, NIGHT_RUNNING_FLAG)
    if row is not None:
        log.warning("worker start: clearing the nightly_running flag left by an interrupted run (%s)", row.value)
        session.delete(row)


def _nightly(ctx: WorkerContext, run_once: Callable[..., Any], *, rerun: bool) -> None:
    started = ctx.clock()
    failed: str | None = None
    try:
        run_once(ctx.settings)
    except Exception as exc:
        failed = plain_failure(exc)
        raise
    finally:
        from clipforge import costs
        from clipforge.review.deliver import morning_summary_text

        try:
            with session_scope(ctx.factory) as session:
                no_credit = costs.anthropic_no_credit_today(session, ctx.settings.app, now=ctx.clock())
                text = morning_summary_text(
                    session, started - timedelta(hours=4), no_credit=no_credit, new_since=started, failed=failed,
                    rerun=rerun,
                )  # fmt: skip
        except Exception:  # the database itself may be what failed: still tell Carson
            log.exception("nightly_pipeline: morning summary from the database failed")
            run = "This run" if rerun else "Tonight's run"
            text = f"{run} failed, so no new clips: {failed or 'unknown error'}. I'm checking why."
        run_sync(ctx.notifier.send_text(text))


def plain_failure(exc: BaseException) -> str:
    """A failure in words Carson reads (no class names or tracebacks); the detail stays in the job_failed alert."""
    text = " ".join(f"{type(e).__name__}: {e}" for e in _chain(exc)).lower()
    if "disk i/o error" in text or "database disk image is malformed" in text:
        return "the database could not be read"
    if "database is locked" in text:
        return "the database was busy"
    if "spendcap" in text or "spending limit" in text:
        return "the monthly AI spending limit was reached"
    return "something broke in the clip-making step"


def _chain(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in out and len(out) < 10:
        out.append(cur)
        cur = cur.__cause__ or cur.__context__
    return out


# --------------------------------------------------------------------------------------------------
# finder-v3
# --------------------------------------------------------------------------------------------------

CHAT_STALE_S = 10 * 60
CHAT_WATCH_TICK = "chat_watch_tick"
CHAT_WAKE_GAP_S = 15 * 60  # chat_watch runs every 5 min; a longer gap is a host sleep (2026-12-14: alerts on wake)


def job_campaign_discovery(ctx: WorkerContext) -> None:
    """Nightly: read the public directory, check rules, log gaps; join (paced, contentrewards.com) or send a Join
    button. Off unless `discovery.enabled`."""
    if not ctx.settings.app.discovery.enabled:
        return
    from clipforge.crweb.ops import make_joiner, make_rechecker
    from clipforge.discover.service import run_discovery

    on = ctx.settings.app.crweb.enabled
    joiner = make_joiner(ctx.settings, ctx.factory) if on else None
    rechecker = make_rechecker(ctx.settings, ctx.factory) if on else None
    report = run_discovery(ctx.settings, ctx.factory, joiner=joiner, rechecker=rechecker, now=ctx.clock())
    log.info("%s", report.summary())


def job_cr_submit(ctx: WorkerContext) -> None:
    """Every 60 s: submit one live post to its contentrewards.com campaign (off unless crweb is enabled)."""
    if not ctx.settings.app.crweb.enabled:
        return
    from clipforge.crweb.browser import Browser
    from clipforge.crweb.submit import submit_due

    submit_due(ctx.settings, ctx.factory, browser=Browser(ctx.settings, ctx.factory), now=ctx.clock())


def job_cr_preflight(ctx: WorkerContext) -> None:
    """Every 60 s around noon and before the first slot: does each campaign with clips waiting still take
    submissions? A closed one is closed here, before anything is posted for it."""
    if not ctx.settings.app.crweb.enabled:
        return
    from clipforge.crweb.browser import Browser
    from clipforge.crweb.preflight import run_preflight

    run_preflight(ctx.settings, ctx.factory, browser=Browser(ctx.settings, ctx.factory), now=ctx.clock())


def job_cr_rejections(ctx: WorkerContext) -> None:
    """Weekly: read rejection reasons of our submissions into the rule-gap log."""
    if not ctx.settings.app.crweb.enabled:
        return
    from clipforge.crweb.browser import Browser
    from clipforge.crweb.status import read_rejections

    read_rejections(ctx.settings, ctx.factory, browser=Browser(ctx.settings, ctx.factory), now=ctx.clock())


def job_chat_watch(ctx: WorkerContext) -> None:
    """Every 5 min: alert (once an hour) when chat recording is on but the recorder's heartbeat is stale."""
    if not ctx.settings.app.chat.enabled:
        return
    now = ctx.clock()
    with session_scope(ctx.factory) as session:  # this job's own previous run: a long gap means the Mac slept
        prev = get_flag(session, CHAT_WATCH_TICK)
        set_flag(session, CHAT_WATCH_TICK, now.isoformat())
    if prev is None or now - datetime.fromisoformat(prev) > timedelta(seconds=CHAT_WAKE_GAP_S):
        return  # just started or woke up: the chat service was paused too; give it one run to beat again
    age = heartbeat.age_s(ctx.settings.heartbeat_dir, "chat")
    if age is not None and age < CHAT_STALE_S:
        return
    with session_scope(ctx.factory) as session:
        key = "chat_watch_alert"
        last = get_flag(session, key)
        if last is not None and now - datetime.fromisoformat(last) < timedelta(hours=1):
            return
        set_flag(session, key, now.isoformat())
        what = "has never run" if age is None else f"last beat {age / 60:.0f} min ago"
        alerts.raise_alert(
            session, alerts.CHAT_STOPPED, "chat",
            f"Chat recorder {what}: live streams are not being recorded (is the chat service up and the Mac awake?)",
        )  # fmt: skip


def job_weekly_gaps(ctx: WorkerContext) -> None:
    """Sunday 09:00: the rule-gap report to docs/reports/ (for Claude; not sent to Telegram since 2026-12-06)."""
    from clipforge.track.gaps_report import weekly_gap_report

    with session_scope(ctx.factory) as session:
        weekly_gap_report(session, ctx.settings, now=ctx.clock())


def _send_report(ctx: WorkerContext, path_text: str) -> None:
    run_sync(ctx.notifier.send_text(clip_text(path_text, 4000)))


def job_weekly_report(ctx: WorkerContext) -> None:
    """Saturday 08:00: the full digest to docs/reports, three plain lines to Telegram."""
    from clipforge.track.reports import collect_stats, short_text

    now = ctx.clock()
    with session_scope(ctx.factory) as session:
        weekly_report(session, ctx.settings, now=now)
        text = short_text(collect_stats(session, "weekly", now - timedelta(days=7), now), "Last 7 days")
    _send_report(ctx, text)


def job_weekly_learning(ctx: WorkerContext) -> None:
    with session_scope(ctx.factory) as session:
        result = run_weekly_learning(session, ctx.settings, ctx.clock())
    log.info("weekly learning %s: %d positive, %d negative", result.week, result.positives, result.negatives)


def job_monthly_report(ctx: WorkerContext) -> None:
    """First Sunday: the full monthly report to docs/reports (the weekly line already covers Telegram)."""
    with session_scope(ctx.factory) as session:
        monthly_report(session, ctx.settings, now=ctx.clock())


# --------------------------------------------------------------------------------------------------
# Wiring
# --------------------------------------------------------------------------------------------------


def build_jobs(settings: Settings) -> list[JobSpec]:
    """The job table (ARCHITECTURE §4.9). Pure: no I/O, so tests can inspect every trigger."""
    tz = settings.app.tz
    daily = DAILY_MISFIRE_S

    def cron(**fields: Any) -> CronTrigger:
        return CronTrigger(timezone=tz, **fields)

    def every(seconds: int) -> IntervalTrigger:
        return IntervalTrigger(seconds=seconds, timezone=tz)

    def discovery_trigger() -> IntervalTrigger:
        d = settings.app.discovery  # every 2 hours (Carson 2026-12-06), new campaigns spend fast
        return IntervalTrigger(minutes=d.every_minutes, timezone=tz, jitter=d.jitter_minutes * 60 or None)

    return [
        JobSpec("vod_discovery", cron(hour=0, minute=30), job_vod_discovery, daily),
        JobSpec("nightly_pipeline", cron(hour=1, minute=0), job_nightly_pipeline, daily),
        JobSpec("purge_sources", cron(hour=3, minute=30), job_purge_sources, daily),
        JobSpec("backup_db", cron(hour=4, minute=0), job_backup_db, daily),
        JobSpec("youtube_views", cron(hour=12, minute=0), job_youtube_views, daily),
        JobSpec("arm_message", every(60), job_arm_message),
        JobSpec("slot_dispatcher", every(30), job_slot_dispatcher),
        JobSpec("url_poller", every(30), job_url_poller),
        JobSpec("submit_reminders", every(60), job_submit_reminders),
        JobSpec("weekly_report", cron(day_of_week="sat", hour=8, minute=0), job_weekly_report, daily),
        JobSpec("weekly_learning", cron(day_of_week="sat", hour=8, minute=15), job_weekly_learning, daily),
        JobSpec("monthly_report", cron(day_of_week="sun", day="1-7", hour=8, minute=0), job_monthly_report, daily),
        JobSpec("heartbeat", every(60), job_heartbeat),
        JobSpec("rerun_watch", every(60), job_rerun_watch),
        # finder-v3
        JobSpec("campaign_discovery", discovery_trigger(), job_campaign_discovery, daily),
        JobSpec("cr_submit", every(60), job_cr_submit),
        JobSpec("cr_preflight", every(60), job_cr_preflight),
        JobSpec("cr_rejections", cron(day_of_week="sat", hour=7, minute=30), job_cr_rejections, daily),
        JobSpec("chat_watch", every(300), job_chat_watch),
        JobSpec("weekly_gaps", cron(day_of_week="sun", hour=9, minute=0), job_weekly_gaps, daily),
    ]


def _redact(text: str, settings: Settings) -> str:
    for secret in settings.secrets.secret_values():
        text = text.replace(secret, "***")
    return text


def _alert_failure(ctx: WorkerContext, job_id: str, exc: Exception) -> None:
    """At most one operator alert per job per 30 minutes (a job that fails every 30 s must not flood Telegram)."""
    now = ctx.clock()
    with session_scope(ctx.factory) as session:
        key = f"job_failed_alert:{job_id}"
        last = get_flag(session, key)
        if last is not None and now - datetime.fromisoformat(last) < ALERT_THROTTLE:
            return
        set_flag(session, key, now.isoformat())
        text = _redact(f"{type(exc).__name__}: {exc}", ctx.settings)[:300]
        alerts.raise_alert(session, alerts.JOB_FAILED, job_id, f"Job {job_id} failed: {text}")


JOBS_FILE = "jobs.json"


def jobs_path(settings: Settings) -> Path:
    return settings.heartbeat_dir / JOBS_FILE


_JOBS_LOCK = threading.Lock()  # APScheduler runs jobs in a thread pool: two can finish at the same moment
STARTED_KEY = "_worker_started"


def _read_jobs(path: Path) -> dict[str, Any]:
    import json

    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        log.warning("jobs record %s was unreadable; starting it again", path.name)
        return {}
    return data if isinstance(data, dict) else {}


def _write_jobs(path: Path, data: dict[str, Any]) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".jobs-", suffix=".tmp")  # unique per write
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(data, indent=0, sort_keys=True))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def note_worker_started(settings: Settings, at: datetime) -> None:
    with _JOBS_LOCK:
        try:
            data = _read_jobs(jobs_path(settings))
            data[STARTED_KEY] = at.astimezone(UTC).isoformat(timespec="seconds")
            _write_jobs(jobs_path(settings), data)
        except Exception:  # noqa: BLE001 - bookkeeping only
            log.warning("could not note the worker start", exc_info=True)


def note_job(settings: Settings, job_id: str, at: datetime, *, error: str | None = None) -> None:
    """Each job's last run and outcome (2026-12-17, for the Telegram assistant's `jobs` tool). A file the worker alone
    writes, not the database: a job that just failed on the database must still be noted. One lock and a unique temp
    file per write: the first version shared one temp file and two jobs finishing together corrupted it (2026-12-17);
    a damaged file is started again instead of blocking every later write."""
    path = jobs_path(settings)
    with _JOBS_LOCK:
        try:
            data = _read_jobs(path)
            entry: dict[str, Any] = {"at": at.astimezone(UTC).isoformat(timespec="seconds"), "ok": error is None}
            if error is not None:
                entry["error"] = error[:400]
                entry["last_error"], entry["last_error_at"] = error[:400], entry["at"]
            elif isinstance(data.get(job_id), dict) and data[job_id].get("last_error"):
                entry["last_error"] = data[job_id]["last_error"]
                entry["last_error_at"] = data[job_id].get("last_error_at")
            data[job_id] = entry
            _write_jobs(path, data)
        except Exception:  # noqa: BLE001 - bookkeeping only, but visible
            log.warning("could not note job %s", job_id, exc_info=True)


def guarded(ctx: WorkerContext, spec: JobSpec) -> Callable[[], None]:
    """Wrap a job: errors are logged and alerted, never raised into the scheduler."""

    def run() -> None:
        try:
            spec.func(ctx)
        except Exception as exc:
            log.exception("job %s failed", spec.id)
            note_job(ctx.settings, spec.id, ctx.clock(), error=_redact(f"{type(exc).__name__}: {exc}", ctx.settings))
            restart_on_db_io_error(exc, service="worker", heartbeat_dir=ctx.settings.heartbeat_dir)
            try:
                _alert_failure(ctx, spec.id, exc)
            except Exception:
                log.exception("could not record the failure of job %s", spec.id)
        else:
            note_job(ctx.settings, spec.id, ctx.clock())

    run.__name__ = spec.id
    return run


def make_scheduler(ctx: WorkerContext) -> BlockingScheduler:
    """All jobs registered, not started."""
    scheduler = BlockingScheduler(timezone=ctx.settings.app.tz, job_defaults={"coalesce": True, "max_instances": 1})
    for spec in build_jobs(ctx.settings):
        scheduler.add_job(
            guarded(ctx, spec),
            spec.trigger,
            id=spec.id,
            name=spec.id,
            misfire_grace_time=spec.misfire_grace_s,
            replace_existing=True,
        )
    return scheduler


def run_worker(settings: Settings) -> None:
    """`cf worker`: run the scheduler until stopped (SIGINT / SIGTERM)."""
    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        ctx = WorkerContext(
            settings=settings,
            factory=make_session_factory(engine),
            notifier=notifier_from_settings(settings),
            upload_client=UploadPostClient.from_settings(settings),
        )
        scheduler = make_scheduler(ctx)
        mode = settings.publish_mode.value
        if mode == "live":
            log.warning("worker starting in LIVE publish mode: approved clips on armed evenings go out publicly")
        else:
            log.info("worker starting (publish mode %s)", mode)
        heartbeat.beat(settings.heartbeat_dir, "worker")
        note_worker_started(settings, ctx.clock())
        with contextlib.suppress(OSError):
            run_marker_path(settings).unlink()  # a run the restart killed is not going any more
        with session_scope(ctx.factory) as session:
            report_db_io_restart(session, settings.heartbeat_dir, "worker")
            clear_stale_night_flag(session)

        def stop(_signum: int, _frame: object) -> None:
            log.info("worker stopping")
            scheduler.shutdown(wait=False)

        signal.signal(signal.SIGTERM, stop)
        with contextlib.suppress(KeyboardInterrupt, SystemExit):
            scheduler.start()
    finally:
        engine.dispose()
