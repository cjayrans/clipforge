"""Deliver operator alerts to Telegram and watch the worker heartbeat (the bot's background tasks).

Alerts are `events(entity="alert")` rows written by any module (see review.alerts; ingest uses the same convention);
the spend-cap pause (`events(entity="pipeline", to_state="paused")`, written by costs.pause) is delivered too.
A cursor in `flags` (`alerts_cursor` = last delivered event id) makes delivery at-least-once and restart-safe.
"""

from __future__ import annotations

import logging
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


async def deliver_pending_alerts(factory: sessionmaker[Session], notifier: Notifier, *, limit: int = 20) -> int:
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
        items = [(e.id, alert_text(e)) for e in pending]
    sent = 0
    for event_id, text in items:
        if text is None:  # not for Telegram: just move the cursor past it
            with session_scope(factory) as session:
                set_flag(session, ALERT_CURSOR, str(event_id))
            continue
        try:
            await notifier.send_text(text)
        except NotifyError as exc:
            log.warning("alert %s not delivered (%s); will retry", event_id, exc)
            break
        with session_scope(factory) as session:
            set_flag(session, ALERT_CURSOR, str(event_id))
        sent += 1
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


def morning_summary_text(session: Session, since: datetime, *, no_credit: bool = False) -> str:
    """One line after the nightly run (Carson, 2026-12-06): how many clips wait for review, why there are none, and
    how many problems were only logged (alerts kept out of Telegram). `no_credit`: the Anthropic account ran out of
    credit today (its own alert already went out), which is then the reason given."""
    from sqlalchemy import func

    from clipforge.db import CampaignRow, ClipRow
    from clipforge.schemas import CampaignStatus, ClipState

    new = (
        session.scalar(select(func.count()).select_from(ClipRow).where(ClipRow.state == ClipState.PENDING_REVIEW)) or 0
    )
    active = (
        session.scalar(select(func.count()).select_from(CampaignRow).where(CampaignRow.status == CampaignStatus.ACTIVE))
        or 0
    )
    logged = [
        e.to_state
        for e in session.scalars(select(EventRow).where(EventRow.entity == alerts.ALERT_ENTITY, EventRow.at >= since))
    ]
    problems = sum(1 for k in logged if k in alerts.PROBLEM_KINDS)
    if new:
        line = f"{new} new clip{'s' if new != 1 else ''} below. Tap Approve on the ones you want posted tonight."
    elif not active:
        line = (
            "No clips today: no campaign is active. Every 2 hours I look for GTA 6 campaigns I can do and "
            "join them myself. You'll get a message when I join one."
        )
    elif no_credit:
        line = "No new clips today: the Claude (Anthropic) account is out of credit (see the message about it)."
    else:
        line = "No new clips today: no new streams from your streamers, or nothing good enough."
    if problems:
        plural = "s" if problems != 1 else ""
        line += (
            f"\n{problems} thing{plural} went wrong overnight. Nothing for you to do; "
            "if this shows up every day, ask Claude to check."
        )
    return line
