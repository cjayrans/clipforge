"""Deliver operator alerts to Telegram and watch the worker heartbeat (the bot's background tasks).

Alerts are `events(entity="alert")` rows written by any module (see review.alerts; ingest uses the same convention);
the spend-cap pause (`events(entity="pipeline", to_state="paused")`, written by costs.pause) is delivered too.
A cursor in `flags` (`alerts_cursor` = last delivered event id) makes delivery at-least-once and restart-safe.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, time

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import heartbeat
from clipforge.config import Settings
from clipforge.db import EventRow, session_scope
from clipforge.review import alerts
from clipforge.review.notify import Notifier, NotifyError
from clipforge.review.service import get_flag, set_flag

log = logging.getLogger(__name__)

ALERT_CURSOR = "alerts_cursor"
WATCH_START = time(19, 30)
WATCH_END = time(21, 0)


def alert_text(event: EventRow) -> str | None:
    """What Telegram shows for this alert, or None (stored and logged only: alerts.TELEGRAM_KINDS)."""
    if event.entity == "pipeline":
        return "Monthly AI spending limit reached: clip-making is paused. Ask Claude if you want to raise it."
    return alerts.telegram_text(event.to_state or "", event.detail or "")


ProblemHook = Callable[[str, str, str], None]  # (kind, entity_id, detail) of every alert passed, sent or not


async def deliver_pending_alerts(
    factory: sessionmaker[Session], notifier: Notifier, *, limit: int = 20, on_problem: ProblemHook | None = None
) -> int:
    """Send pending alerts. `on_problem` (2026-12-17) sees every alert the cursor passes, including the ones kept out
    of Telegram (job_failed), so the bot can start a diagnosis."""
    with session_scope(factory) as session:
        cursor = int(get_flag(session, ALERT_CURSOR) or 0)
        pending = session.scalars(
            select(EventRow)
            .where(
                EventRow.id > cursor,
                or_(
                    EventRow.entity == alerts.ALERT_ENTITY,
                    and_(EventRow.entity == "pipeline", EventRow.to_state == "paused"),
                ),
            )
            .order_by(EventRow.id)
            .limit(limit)
        ).all()
        items = [(e.id, alert_text(e), e.to_state or "", str(e.entity_id or ""), e.detail or "") for e in pending]
    sent = 0
    for event_id, text, kind, entity_id, detail in items:
        if text is not None:
            try:
                await notifier.send_text(text)
            except NotifyError as exc:
                log.warning("alert %s not delivered (%s); will retry", event_id, exc)
                break
            sent += 1
        with session_scope(factory) as session:  # sent, or not for Telegram: move the cursor past it
            set_flag(session, ALERT_CURSOR, str(event_id))
        if on_problem is not None:
            try:
                on_problem(kind, entity_id, detail)
            except Exception:  # noqa: BLE001 - a diagnosis must never hold up alerts
                log.exception("alert %s: diagnosis hook failed", event_id)
    return sent


def worker_is_stale(settings: Settings, now: datetime) -> bool:
    """PRD F14: during 19:30-21:00 local, the worker heartbeat is missing or older than 10 minutes."""
    local = now.astimezone(settings.app.tz)
    if not WATCH_START <= local.time().replace(tzinfo=None) < WATCH_END:
        return False
    age = heartbeat.age_s(settings.heartbeat_dir, "worker", now=now.timestamp())
    return age is None or age > heartbeat.ALERT_AFTER_S


def check_worker_heartbeat(session: Session, settings: Settings, now: datetime) -> bool:
    """Raise a worker_stale alert at most once per evening. Returns True when one was raised."""
    if not worker_is_stale(settings, now):
        return False
    day = now.astimezone(settings.app.tz).date().isoformat()
    key = f"worker_stale_alert:{day}"
    if get_flag(session, key) is not None:
        return False
    set_flag(session, key, now.isoformat())
    alerts.raise_alert(
        session,
        alerts.WORKER_STALE,
        day,
        "The worker heartbeat is older than 10 minutes. Tonight's slots may not publish.",  # sent as WORKER_STALE text
    )
    return True


def morning_summary_text(
    session: Session,
    since: datetime,
    *,
    no_credit: bool = False,
    new_since: datetime | None = None,
    failed: str | None = None,
    rerun: bool = False,
) -> str:
    """One line after the nightly run (Carson, 2026-12-06): how many clips wait for review, why there are none, and
    how many problems were only logged (alerts kept out of Telegram). `no_credit`: the Anthropic account ran out of
    credit today (its own alert already went out), which is then the reason given.

    2026-12-17: "new" counts only clips that reached review since `new_since` (the run's start; default `since`).
    Clips from earlier nights still waiting are named as such (their videos are higher up in the chat). `failed`: the
    run crashed (a plain reason); the summary says so instead of "nothing good enough". `rerun`: Carson started this run
    from Telegram during the day, so it is "this run", not "tonight's run".

    2026-12-18: good moments whose render failed (`render_failed` since the run started) are named as such ("I found 3
    good moments but couldn't turn them into clips") instead of "no new streams, or nothing good enough"; their
    diagnosis follows. `/queue` sends the waiting clips' videos again."""
    from sqlalchemy import func

    from clipforge.db import CampaignRow, ClipRow
    from clipforge.schemas import CampaignStatus, ClipState

    pending = set(session.scalars(select(ClipRow.id).where(ClipRow.state == ClipState.PENDING_REVIEW)))
    reached = {
        int(e)
        for e in session.scalars(
            select(EventRow.entity_id).where(
                EventRow.entity == "clip",
                EventRow.to_state == ClipState.PENDING_REVIEW.value,
                EventRow.at >= (new_since or since),
            )
        )
        if str(e).isdigit()
    }
    new = len(pending & reached)
    waiting = len(pending) - new
    active = (
        session.scalar(select(func.count()).select_from(CampaignRow).where(CampaignRow.status == CampaignStatus.ACTIVE))
        or 0
    )
    logged = list(session.scalars(select(EventRow).where(EventRow.entity == alerts.ALERT_ENTITY, EventRow.at >= since)))
    # 2026-12-18: good moments lost at the render step are news, not "nothing good enough" (they are named, and not
    # counted again among the problems).
    lost_events = [e for e in logged if e.to_state == alerts.RENDER_FAILED and e.at >= (new_since or since)]
    lost = len({str(e.entity_id) for e in lost_events})
    facecam = any("facecam" in (e.detail or "") or "no layout fits" in (e.detail or "") for e in lost_events)
    why = "the facecam check failed" if facecam else "the video step failed"
    problems = sum(1 for e in logged if e.to_state in alerts.PROBLEM_KINDS and e.to_state != alerts.RENDER_FAILED)
    if failed is not None:
        run = "This run" if rerun else "Tonight's run"
        line = f"{run} failed, so no new clips: {failed}. I'm checking why (next message)."
        problems = 0  # the failure is the news; its diagnosis follows
    elif new:
        line = f"{new} new clip{'s' if new != 1 else ''} below. Tap Approve on the ones you want posted tonight."
        if lost:
            line += (
                f"\n{lost} more good moment{'s' if lost != 1 else ''} couldn't be made into "
                f"{'clips' if lost != 1 else 'a clip'} ({why}). I'm checking why (next message)."
            )
    elif lost and active:
        line = (
            f"No new clips: I found {lost} good moment{'s' if lost != 1 else ''} but couldn't turn "
            f"{'them into clips' if lost != 1 else 'it into a clip'} ({why}). I'm checking why (next message)."
        )
    elif not active:
        line = (
            "No clips today: no campaign is active. Every 2 hours I look for GTA 6 campaigns I can do and "
            "join them myself. You'll get a message when I join one."
        )
    elif no_credit:
        line = "No new clips today: the Claude (Anthropic) account is out of credit (see the message about it)."
    else:
        line = "No new clips today: no new streams from your streamers, or nothing good enough."
    if waiting:
        plural = "s" if waiting != 1 else ""
        verb = "waits" if waiting == 1 else "wait"
        them = "it" if waiting == 1 else "them"
        line += f"\n{waiting} clip{plural} from earlier still {verb} for you: type /queue to get {them} again."
    if problems:
        plural = "s" if problems != 1 else ""
        when = "during the run" if rerun else "overnight"
        line += (
            f"\n{problems} thing{plural} went wrong {when}. Nothing for you to do; "
            "if this shows up every day, ask me what happened."
        )
    return line
