"""The evening flow (PRD §4.3, docs/ARCHITECTURE.md §4.6): arm message, arming, submit-now messages, reminders,
Submitted / Missed.

Sending functions are async and take a plain session: the worker calls them through `notify.run_sync`, the bot awaits
them. All are idempotent and safe to call every minute: each message is sent once (`evenings.arm_message_id`,
`submissions.notice_sent_at`, `submissions.reminder_sent_at`), and a failed send is simply retried on the next call.
Message timestamps are written only after Telegram accepted the message.

Rules: arming is closed once the evening is skipped or the first slot has arrived (an unarmed evening is skipped at the
first slot, invariant 6). Submitting is automatic (crweb/submit.py); the operator gets one plain Submit-by-hand message
per clip only when that could not happen, and one result message after the last slot. A submission whose deadline
passes without a tap stays AWAITING (the operator may have submitted without tapping); it shows up in /reconcile.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import CampaignRow, ClipRow, CRActionRow, EveningRow, PostRow, SubmissionRow, record_event, transition
from clipforge.publish.dispatcher import approved_queue, fill_slots, get_or_create_evening
from clipforge.publish.queries import lineage
from clipforge.publish.slots import assign_clips, first_slot_at, plan_slots
from clipforge.review import keyboards
from clipforge.review.notify import Notifier
from clipforge.review.service import StaleAction, get_flag, set_flag, skip_tonight
from clipforge.schemas import Platform, PostState, PublishMode, Slot, SubmissionState, hosted_on

log = logging.getLogger(__name__)


def local_day(settings: Settings, now: datetime) -> date:
    return now.astimezone(settings.app.tz).date()


# --------------------------------------------------------------------------------------------------
# Arming
# --------------------------------------------------------------------------------------------------


def arm_time(settings: Settings, day: date) -> datetime | None:
    """When the arm message goes out: at `arm_message_at` (local) when set and before the first slot, else
    `arm_message_minutes_before_first_slot` before the first slot."""
    first = first_slot_at(plan_slots(settings.app, day))
    if first is None:
        return None
    fixed = settings.app.arm_message_at
    if fixed is not None:
        at = datetime.combine(day, fixed, tzinfo=settings.app.tz)
        if at < first:
            return at
    return first - timedelta(minutes=settings.app.arm_message_minutes_before_first_slot)


def arm_evening(session: Session, settings: Settings, now: datetime, *, day: date | None = None) -> EveningRow:
    """The operator arms tonight. Nothing publishes before this (invariant 6). Assigns approved clips to slots."""
    today = local_day(settings, now)
    if day is not None and day != today:
        raise StaleAction("that arm message is for another evening")
    row = get_or_create_evening(session, settings, today)
    if row.skipped:
        raise StaleAction("tonight was skipped; arming is closed")
    if row.armed_at is not None:
        raise StaleAction("tonight is already armed")
    first = first_slot_at([Slot.model_validate(s) for s in row.slots_json])
    if first is not None and now >= first:
        raise StaleAction("the first slot has already arrived; tonight will be skipped")
    row.armed_at = now
    record_event(session, "evening", today.isoformat(), "unarmed", "armed", actor="operator", detail="armed tonight")
    fill_slots(session, settings, row, now)
    session.flush()
    return row


def skip_from_button(session: Session, settings: Settings, now: datetime, *, day: date | None = None) -> EveningRow:
    if day is not None and day != local_day(settings, now):
        raise StaleAction("that arm message is for another evening")
    return skip_tonight(session, settings, now)


def arm_message_text(session: Session, settings: Settings, day: date, slots: list[Slot]) -> str:
    tz = settings.app.tz
    filled = [s for s in slots if s.clip_id is not None]
    lines = [f"Ready to post tonight: {len(filled)} clip{'s' if len(filled) != 1 else ''}."]
    for slot in filled:
        clip = session.get(ClipRow, slot.clip_id)
        if clip is not None:
            lin = lineage(session, clip)
            hook = f' "{lin.candidate.hook}"' if lin.candidate.hook else ""
            lines.append(f"{slot.at.astimezone(tz):%H:%M}  {lin.campaign.name}:{hook}")
    lines.append("Tap Post tonight to post them, or Skip tonight to wait until tomorrow.")
    return "\n".join(lines)


async def send_arm_message(session: Session, settings: Settings, notifier: Notifier, now: datetime) -> bool:
    """Send the Arm / Skip message once, between its send time and the first slot. Returns True when sent."""
    day = local_day(settings, now)
    start = arm_time(settings, day)
    first = first_slot_at(plan_slots(settings.app, day))
    if start is None or first is None or not start <= now < first:
        return False
    row = session.get(EveningRow, day)
    if row is not None and (row.arm_message_id is not None or row.armed_at is not None or row.skipped):
        return False
    queue = approved_queue(session, settings)
    if not queue:
        return False  # nothing to post: no message (it goes out as soon as a clip is approved, until the first slot)
    row = get_or_create_evening(session, settings, day)
    # Show which approved clips would take which slot (not stored: assignment happens when armed).
    shown = assign_clips([Slot.model_validate(s) for s in row.slots_json], queue)
    text = arm_message_text(session, settings, day, shown)
    message_id = await notifier.send_text(text, keyboards.arm_keyboard(day))
    row.arm_message_id = message_id or 0  # 0 = sent without a Telegram id (not configured): do not resend
    session.flush()
    return True


# --------------------------------------------------------------------------------------------------
# Submitting: auto-submit first (crweb/submit.py); one Submit-by-hand message per clip only when it could not
# --------------------------------------------------------------------------------------------------

PLATFORM_NAMES = {
    Platform.TIKTOK: "TikTok",
    Platform.INSTAGRAM: "Instagram",
    Platform.YOUTUBE: "YouTube",
    Platform.X: "X",
}
# Where to copy a post's link when the platform has not released it to us yet.
COPY_LINK_FROM = {
    Platform.TIKTOK: "open TikTok, tap Profile, open your newest video, tap Share, tap Copy link",
    Platform.INSTAGRAM: "open Instagram, tap your profile picture, open your newest reel, tap Share, tap Copy link",
    Platform.YOUTUBE: "open YouTube, tap You, tap Your videos, open the newest, tap Share, tap Copy link",
    Platform.X: "open X, tap your profile, open your newest post, tap Share, tap Copy link",
}
SETTLE = timedelta(minutes=3)  # wait for the clip's other platforms before writing the one message
HAND_AFTER = timedelta(minutes=12)  # auto-submit had its chance (a handful of posts, 90 s apart)
HAND_REMINDER_MINUTES = 8


def _auto_ready(session: Session, settings: Settings) -> bool:
    """The browser can submit right now (on, verified selectors, a saved login, not halted)."""
    from clipforge.crweb.browser import Selectors, halted

    cfg = settings.app.crweb
    if not cfg.enabled or not (settings.data_dir / cfg.profile_dir).is_dir():
        return False
    try:
        if not Selectors.load(Path(cfg.selectors_path)).verified:
            return False
    except (OSError, KeyError, TypeError):
        return False
    return halted(session) is None


def _submit_outcome(session: Session, post_id: int) -> str | None:
    return session.scalar(
        select(CRActionRow.outcome)
        .where(CRActionRow.kind == "submit", CRActionRow.post_id == post_id)
        .order_by(CRActionRow.id.desc())
        .limit(1)
    )


def _needs_hand(
    session: Session, settings: Settings, post: PostRow, campaign: CampaignRow, now: datetime, auto_ready: bool
) -> bool | None:
    """True: the operator must submit it. False: never (test post, or auto-submit did it). None: not yet known."""
    if post.publish_mode != PublishMode.LIVE.value:
        return False  # dry-run and private test posts are never submitted
    if post.published_at is None:
        return None
    auto = auto_ready and hosted_on(campaign.submission_url) == "contentrewards"
    if not auto:
        return True if post.post_url is not None or now >= post.published_at + SETTLE else None
    outcome = _submit_outcome(session, post.id)
    if outcome in ("failed", "halted"):
        return True
    if outcome in ("ok", "started", "blocked"):
        return False if outcome != "started" else None
    return True if now >= post.published_at + HAND_AFTER else None


def _hand_rows(session: Session, where: Any) -> list[tuple[SubmissionRow, PostRow, CampaignRow]]:
    return [
        (sub, post, camp)
        for sub, post, camp in session.execute(
            select(SubmissionRow, PostRow, CampaignRow)
            .join(PostRow, PostRow.id == SubmissionRow.post_id)
            .join(CampaignRow, CampaignRow.id == SubmissionRow.campaign_id)
            .where(SubmissionRow.state == SubmissionState.AWAITING, where)
            .order_by(SubmissionRow.id)
        ).all()
    ]


def _link_lines(post: PostRow) -> list[str]:
    if post.post_url:
        return [post.post_url]
    name = PLATFORM_NAMES[post.platform]
    return [f"({name} hasn't given us this link yet. Get it yourself: {COPY_LINK_FROM[post.platform]}.)"]


def hand_text(settings: Settings, campaign: CampaignRow, posts: list[PostRow], deadline: datetime) -> str:
    """Step by step, nothing to work out (Carson, 2026-12-06: name every button, show every link where it is used).
    Labels match the Content Rewards page as read on 2026-12-03 (config/crweb_selectors.yaml)."""
    tz = settings.app.tz
    n = len(posts)
    links = "1 link" if n == 1 else f"{n} links"
    lines = [
        f"ACTION NEEDED by {deadline.astimezone(tz):%H:%M}: auto-submit didn't work, so submit tonight's "
        f"{campaign.name} clip yourself ({links}).",
        "",
        "1. Tap this link to open the campaign (sign in if it asks):",
        campaign.submission_url,
        '2. On that page, tap the "Submit clip" button. A box opens.',
        "3. Copy this link (press and hold it, then tap Copy):",
        *_link_lines(posts[0]),
        '4. Paste it into the "Clip link" box.',
        '5. Tick the box "I\'ve read the requirements".',
        '6. Tap "Submit clip".',
    ]
    for i, post in enumerate(posts[1:]):
        lines += ["", "Now do steps 2-6 again with this link:" if i == 0 else "And once more with this link:"]
        lines += _link_lines(post)
    lines += ["", "When it's done, tap Done below. If it didn't work, tap Couldn't."]
    return "\n".join(lines)


async def send_submission_notices(session: Session, settings: Settings, notifier: Notifier, now: datetime) -> int:
    """One Submit-by-hand message per clip, only for its posts that auto-submit could not submit. Posts that need
    nothing (test posts, auto-submitted ones) are closed silently. Returns how many messages were sent."""
    auto_ready = _auto_ready(session, settings)
    groups: dict[int, list[tuple[SubmissionRow, PostRow, CampaignRow]]] = {}
    for sub, post, camp in _hand_rows(session, SubmissionRow.notice_sent_at.is_(None)):
        need = _needs_hand(session, settings, post, camp, now, auto_ready)
        if need is False:
            sub.notice_sent_at = now
            sub.reminder_sent_at = now  # nothing to remind about
        elif need:
            groups.setdefault(post.clip_id, []).append((sub, post, camp))
    sent = 0
    for clip_id, rows in groups.items():
        first = min(p.published_at for _s, p, _c in rows if p.published_at is not None)
        siblings = session.scalars(
            select(PostRow).where(
                PostRow.clip_id == clip_id, PostRow.state.in_([PostState.QUEUED, PostState.PUBLISHING])
            )
        ).all()
        waiting = [p for p in siblings if p.post_url is None and p.published_at is None]
        if waiting and now < first + SETTLE:
            continue  # the clip's other platforms are still going out: one message for all of them
        deadline = min(s.deadline_at for s, _p, _c in rows)
        text = hand_text(settings, rows[0][2], [p for _s, p, _c in rows], deadline)
        await notifier.send_text(text, keyboards.hand_keyboard(clip_id))
        for sub, _p, _c in rows:
            sub.notice_sent_at = now
        session.flush()
        sent += 1
    return sent


async def send_reminders(session: Session, settings: Settings, notifier: Notifier, now: datetime) -> int:
    """One reminder per clip, a few minutes before the deadline, while a Submit-by-hand is still open."""
    groups: dict[int, list[tuple[SubmissionRow, PostRow, CampaignRow]]] = {}
    for sub, post, camp in _hand_rows(
        session, and_(SubmissionRow.notice_sent_at.is_not(None), SubmissionRow.reminder_sent_at.is_(None))
    ):
        if now >= sub.deadline_at - timedelta(minutes=HAND_REMINDER_MINUTES):
            groups.setdefault(post.clip_id, []).append((sub, post, camp))
    sent = 0
    for clip_id, rows in groups.items():
        left = max(0, int((min(s.deadline_at for s, _p, _c in rows) - now).total_seconds() // 60))
        await notifier.send_text(
            f"{left} minutes left to submit the {rows[0][2].name} clip. Follow the steps in the message above, "
            "then tap Done.",
            keyboards.hand_keyboard(clip_id),
        )
        for sub, _p, _c in rows:
            sub.reminder_sent_at = now
        session.flush()
        sent += 1
    return sent


def _hand_subs(session: Session, clip_id: int) -> list[SubmissionRow]:
    subs = list(
        session.scalars(
            select(SubmissionRow)
            .join(PostRow, PostRow.id == SubmissionRow.post_id)
            .where(
                PostRow.clip_id == clip_id,
                SubmissionRow.state == SubmissionState.AWAITING,
                SubmissionRow.notice_sent_at.is_not(None),
            )
        )
    )
    if not subs:
        raise StaleAction("already done")
    return subs


def hand_done(session: Session, clip_id: int, now: datetime) -> int:
    """Done on a Submit-by-hand message: every open submission of that clip is submitted."""
    subs = _hand_subs(session, clip_id)
    for sub in subs:
        mark_submitted(session, sub.id, now)
    return len(subs)


def hand_missed(session: Session, clip_id: int, now: datetime) -> int:
    subs = _hand_subs(session, clip_id)
    for sub in subs:
        mark_missed(session, sub.id, now)
    return len(subs)


# --------------------------------------------------------------------------------------------------
# The evening result: one message after the last slot
# --------------------------------------------------------------------------------------------------

RESULT_AFTER = timedelta(minutes=35)


def evening_result_text(session: Session, settings: Settings, row: EveningRow) -> str | None:
    slots = [Slot.model_validate(s) for s in row.slots_json]
    times = [s.at for s in slots]
    if not times:
        return None
    posts = session.scalars(select(PostRow).where(PostRow.slot_at.in_(times))).all()
    if not posts:
        return None  # nothing was scheduled: no message
    live = [p for p in posts if p.state is PostState.LIVE or p.published_at is not None]
    failed = [p for p in posts if p.state is PostState.FAILED]
    clips = len({p.clip_id for p in live})
    platforms = ", ".join(dict.fromkeys(PLATFORM_NAMES[p.platform] for p in live))
    lines = [f"Tonight: {clips} clip{'s' if clips != 1 else ''} posted" + (f" ({platforms})." if platforms else ".")]
    if failed:
        lines.append("Didn't post: " + ", ".join(PLATFORM_NAMES[p.platform] for p in failed) + ".")
    subs = session.scalars(select(SubmissionRow).where(SubmissionRow.post_id.in_([p.id for p in live]))).all()
    real = [s for s in subs if (session.get(PostRow, s.post_id) or PostRow()).publish_mode == PublishMode.LIVE.value]
    if real:
        done = sum(1 for s in real if s.state is SubmissionState.SUBMITTED)
        if done == len(real):
            done_text = "Submitted" if done == 1 else f"All {done} submitted"
            lines.append(f"{done_text} to Content Rewards. Nothing for you to do.")
        else:
            lines.append(f"Submitted to Content Rewards: {done} of {len(real)}.")
    return "\n".join(lines)


async def send_evening_result(session: Session, settings: Settings, notifier: Notifier, now: datetime) -> bool:
    day = local_day(settings, now)
    row = session.get(EveningRow, day)
    if row is None or row.armed_at is None or row.skipped:
        return False
    slots = [Slot.model_validate(s) for s in row.slots_json]
    if not slots or now < max(s.at for s in slots) + RESULT_AFTER:
        return False
    key = f"evening_result:{day.isoformat()}"
    if get_flag(session, key) is not None:
        return False
    text = evening_result_text(session, settings, row)
    if text:
        await notifier.send_text(text)
    set_flag(session, key, now.isoformat())
    return True


def _awaiting(session: Session, submission_id: int) -> SubmissionRow:
    sub = session.get(SubmissionRow, submission_id)
    if sub is None:
        raise StaleAction(f"submission {submission_id} no longer exists")
    if sub.state is not SubmissionState.AWAITING:
        raise StaleAction(f"submission {submission_id} is already {sub.state.value}")
    return sub


def mark_submitted(session: Session, submission_id: int, now: datetime) -> SubmissionRow:
    sub = _awaiting(session, submission_id)
    sub.submitted_at = now
    detail = "submitted"
    if now > sub.deadline_at:
        sub.note = (sub.note + " submitted after the deadline").strip()
        detail = "submitted after the deadline"
    transition(session, sub, SubmissionState.SUBMITTED, actor="operator", detail=detail)
    return sub


def mark_missed(session: Session, submission_id: int, now: datetime) -> SubmissionRow:
    sub = _awaiting(session, submission_id)
    transition(session, sub, SubmissionState.MISSED, actor="operator", detail="marked missed")
    return sub
