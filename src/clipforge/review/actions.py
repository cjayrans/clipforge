"""Things Carson can ask for in the Telegram chat (2026-12-06). The assistant (review/assistant.py) only PROPOSES an
action; nothing happens until Carson taps Confirm under it. Confirm runs the same code the existing buttons and
commands run, with actor "operator", so every check still applies (invariants 5, 6, 14-16).

Allowed: tonight (post / skip), clips (approve, reject, new hook, shorter, better moment), submitting (mark
submitted, save a post link), campaigns (check for new ones now, join one, pause one, resume one he paused
himself). Never: live/publish mode, secrets, engagement, posting outside slots, deleting posts, Whop, resuming a
campaign paused for its rules, fixing a halted browser.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import CampaignRow, ClipRow, PostRow, SubmissionRow, record_event, session_scope
from clipforge.review.service import (
    StaleAction,
    approve_clip,
    get_flag,
    reject_clip,
    render_stamp,
    set_flag,
    skip_tonight,
)
from clipforge.schemas import CampaignStatus, RejectReason, SubmissionState

log = logging.getLogger(__name__)

PENDING_FLAG = "assistant_pending_action"
EXPIRES = timedelta(minutes=15)

KINDS: dict[str, str] = {
    "post_tonight": "Post tonight's approved clips (same as tapping Post tonight)",
    "skip_tonight": "Skip tonight: nothing posts",
    "approve_clip": "Approve a clip (args: clip_id)",
    "reject_clip": "Reject a clip (args: clip_id, reason one of off_brief, boring, bad_crop, bad_captions, other)",
    "new_hook": "Make new text on screen for a clip (args: clip_id)",
    "shorter": "Make a shorter version of a clip (args: clip_id)",
    "better_moment": "Reject a clip whose moment is weak and make a clip of a different moment from the same stream "
    "(args: clip_id). Use this, not new_hook, when Carson wants different footage",
    "mark_submitted": "Mark every post of a clip as submitted to Content Rewards (args: clip_id)",
    "save_post_link": "Save a post's link that the platform didn't give us (args: post_id, url)",
    "check_campaigns": "Check Content Rewards for new GTA 6 campaigns now and join the ones that fit",
    "join_campaign": "Check one campaign and join it (args: url, anyway true/false: join even if a rule doesn't fit)",
    "pause_campaign": "Pause a campaign: nothing more is clipped or posted for it (args: campaign_id)",
    "resume_campaign": "Resume a campaign Carson paused himself (args: campaign_id)",
    "rerun_tonight": "Run tonight's clip-making again now (when the 1 am run failed or stopped early); the new clips "
    "and the usual summary follow in Telegram",
    "restart_service": "Restart one part of Clipforge so it starts fresh (args: service, one of worker = clip-making "
    "and posting schedule, bot = this chat, chat = Twitch chat recorder). Fixes a process stuck on a database or "
    "network error. Not while clips are being made (worker)",
}


@dataclass(frozen=True)
class Action:
    kind: str
    args: dict[str, Any]
    summary: str  # what Carson confirms, in plain words


@dataclass
class Runtime:
    """What executing needs (the bot passes its own)."""

    settings: Settings
    factory: sessionmaker[Session]
    clock: Callable[[], datetime]
    new_hook: Callable[[int], Awaitable[str]] | None = None
    shorter: Callable[[int], Awaitable[str]] | None = None
    better_moment: Callable[[int, int], Awaitable[str]] | None = None
    joiner_factory: Callable[[], Any] | None = None  # -> discovery joiner (paced browser)
    rechecker_factory: Callable[[], Any] | None = None


def parse(raw: Any) -> Action | None:
    """The model's proposal, or None (unknown kind, bad args)."""
    if not isinstance(raw, dict) or raw.get("kind") not in KINDS:
        return None
    args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
    summary = str(raw.get("summary") or KINDS[raw["kind"]])[:300]
    for key in ("clip_id", "post_id", "campaign_id"):
        if key in args:
            try:
                args[key] = int(args[key])
            except (TypeError, ValueError):
                return None
    return Action(raw["kind"], args, summary)


def describe(session: Session, settings: Settings, action: Action) -> Action | None:
    """The Confirm text, built in code from what will actually run (never the model's words), and the action with
    the clip's current render pinned (a re-render before Confirm makes it stale: invariant 5). None when the clip,
    post or campaign doesn't exist (nothing is proposed)."""
    from clipforge.db import DiscoveredCampaignRow
    from clipforge.publish.queries import lineage

    a = dict(action.args)
    tz = settings.app.tz

    def clip_text(clip: ClipRow) -> str:
        lin = lineage(session, clip)
        hook = f' "{lin.candidate.hook}"' if lin.candidate.hook else ""
        made = clip.rendered_at.astimezone(tz)
        return f"the {lin.campaign.name} clip{hook} ({clip.duration_s:.0f} sec, made {made:%a %H:%M})"

    k = action.kind
    if k in ("approve_clip", "reject_clip", "new_hook", "shorter", "better_moment", "mark_submitted"):
        clip = session.get(ClipRow, a.get("clip_id") or 0)
        if clip is None:
            return None
        a["stamp"] = render_stamp(clip.rendered_at)
        what = {
            "approve_clip": "Approve", "reject_clip": "Reject", "new_hook": "Make new on-screen text for",
            "shorter": "Make a shorter version of", "mark_submitted": "Mark as submitted",
            "better_moment": "Reject and replace with a different moment from the same stream:",
        }[k]  # fmt: skip
        text = f"{what} {clip_text(clip)}"
        if k == "reject_clip":
            try:
                a["reason"] = RejectReason(str(a.get("reason") or "other")).value
            except ValueError:
                a["reason"] = RejectReason.OTHER.value
            text += f" (reason: {a['reason'].replace('_', ' ')})"
        return Action(k, a, text)
    if k == "save_post_link":
        post = session.get(PostRow, a.get("post_id") or 0)
        if post is None or not a.get("url"):
            return None
        clip = session.get(ClipRow, post.clip_id)
        of = f" for {clip_text(clip)}" if clip else ""
        return Action(k, a, f"Save this {post.platform.value} link{of}: {a['url']}")
    if k in ("pause_campaign", "resume_campaign"):
        camp = session.get(CampaignRow, a.get("campaign_id") or 0)
        if camp is None:
            return None
        return Action(k, a, f"{'Pause' if k == 'pause_campaign' else 'Resume'} the campaign {camp.name}")
    if k == "join_campaign":
        url = str(a.get("url") or "").strip()
        if not url:
            return None
        row = session.scalars(select(DiscoveredCampaignRow).where(DiscoveredCampaignRow.url == url)).first()
        name = row.title if row is not None else url
        a["anyway"] = bool(a.get("anyway"))
        tail = " even if a rule doesn't fit (then it is joined but never clipped)" if a["anyway"] else ""
        return Action(k, a, f"Join the campaign {name}{tail} ({url})")
    if k == "post_tonight":
        return Action(k, {}, "Post tonight's approved clips (same as tapping Post tonight)")
    if k == "skip_tonight":
        return Action(k, {}, "Skip tonight: nothing posts")
    if k == "check_campaigns":
        return Action(k, {}, "Check Content Rewards for new GTA 6 campaigns now and join the ones that fit")
    if k == "rerun_tonight":
        return Action(k, {}, "Run tonight's clip-making again now (new clips and a summary follow)")
    if k == "restart_service":
        from clipforge.review.remote import SERVICES

        service = str(a.get("service") or "")
        if service not in SERVICES:
            return None
        what = {"worker": "the clip-making and posting part", "bot": "this chat bot",
                "chat": "the Twitch chat recorder"}[service]  # fmt: skip
        return Action(k, {"service": service}, f"Restart {what} (back in about a minute)")
    return None


def store_pending(session: Session, action: Action, now: datetime) -> int:
    """Remember the one action waiting for Confirm. Returns the nonce the buttons carry."""
    nonce = secrets.randbelow(10**9)
    payload = {
        "nonce": nonce,
        "at": now.isoformat(),
        "kind": action.kind,
        "args": action.args,
        "summary": action.summary,
    }
    set_flag(session, PENDING_FLAG, json.dumps(payload))
    return nonce


def take_pending(session: Session, nonce: int, now: datetime) -> Action:
    """The confirmed action (then forgotten). Stale or replaced: StaleAction."""
    raw = get_flag(session, PENDING_FLAG)
    data = json.loads(raw) if raw else None
    if not data or data.get("nonce") != nonce:
        raise StaleAction("that request was replaced or already done")
    set_flag(session, PENDING_FLAG, "")
    if now - datetime.fromisoformat(data["at"]) > EXPIRES:
        raise StaleAction("that request is more than 15 minutes old; ask again")
    return Action(data["kind"], data["args"], data["summary"])


def cancel_pending(session: Session) -> None:
    set_flag(session, PENDING_FLAG, "")


# --------------------------------------------------------------------------------------------------
# Executing (after Confirm)
# --------------------------------------------------------------------------------------------------


def _clip(session: Session, clip_id: Any) -> ClipRow:
    clip = session.get(ClipRow, int(clip_id))
    if clip is None:
        raise StaleAction("I can't find that clip")
    return clip


def _mark_submitted(session: Session, clip_id: int, now: datetime) -> int:
    from clipforge.review.evening import mark_submitted

    subs = session.scalars(
        select(SubmissionRow)
        .join(PostRow, PostRow.id == SubmissionRow.post_id)
        .where(PostRow.clip_id == clip_id, SubmissionRow.state == SubmissionState.AWAITING)
    ).all()
    if not subs:
        raise StaleAction("nothing of that clip is waiting to be submitted")
    for sub in subs:
        mark_submitted(session, sub.id, now)
    return len(subs)


def _sync(rt: Runtime, action: Action) -> str:
    """Everything that runs in one database transaction."""
    from clipforge.ingest import registry
    from clipforge.publish.manual_url import attach_post_url
    from clipforge.review.evening import arm_evening

    now = rt.clock()
    a = action.args
    with session_scope(rt.factory) as s:
        record_event(s, "assistant", "action", None, action.kind, actor="operator", detail=action.summary)
        if action.kind == "post_tonight":
            arm_evening(s, rt.settings, now)
            return "Done: tonight's clips will post. You'll get one message with the result."
        if action.kind == "skip_tonight":
            skip_tonight(s, rt.settings, now)
            return "Done: nothing posts tonight. Approved clips wait for tomorrow."
        if action.kind == "approve_clip":
            clip = _clip(s, a.get("clip_id"))
            approve_clip(s, clip.id, stamp=int(a.get("stamp", 0)), now=now)  # the render he was shown
            return "Approved. Before posting, I'll ask you to tap Post tonight."
        if action.kind == "reject_clip":
            clip = _clip(s, a.get("clip_id"))
            try:
                reason = RejectReason(str(a.get("reason") or "other"))
            except ValueError:
                reason = RejectReason.OTHER
            reject_clip(s, clip.id, reason, stamp=int(a.get("stamp", 0)), now=now)
            return "Rejected. It won't be posted."
        if action.kind == "mark_submitted":
            n = _mark_submitted(s, int(a.get("clip_id", 0)), now)
            return f"Marked submitted ({n} post{'s' if n != 1 else ''})."
        if action.kind == "save_post_link":
            attach_post_url(s, rt.settings, int(a.get("post_id", 0)), str(a.get("url") or ""), now)
            return "Saved the link."
        if action.kind in ("pause_campaign", "resume_campaign"):
            camp = s.get(CampaignRow, int(a.get("campaign_id", 0)))
            if camp is None:
                raise StaleAction("I can't find that campaign")
            if action.kind == "pause_campaign":
                registry.set_campaign_status(s, rt.settings, camp.id, CampaignStatus.PAUSED, actor="operator",
                                             detail="paused from Telegram")  # fmt: skip
                return f"Paused {camp.name}. Nothing more is clipped or posted for it."
            from clipforge.discover.recheck import paused_by_operator

            if camp.status is not CampaignStatus.PAUSED or not paused_by_operator(s, camp.id):
                raise StaleAction(
                    f"{camp.name} was stopped by the system (out of money or a rule we can't do), so I can't resume it "
                    "from here. Ask Claude Code."
                )
            registry.set_campaign_status(s, rt.settings, camp.id, CampaignStatus.ACTIVE, actor="operator",
                                         detail="resumed from Telegram")  # fmt: skip
            return f"Resumed {camp.name}."
        if action.kind == "rerun_tonight":
            from clipforge.review.remote import nightly_running, request_rerun

            if nightly_running(s, now):
                raise StaleAction("Tonight's clip-making is already running; the summary comes when it ends.")
            request_rerun(s, now)
            return (
                "Starting tonight's clip-making within a minute. It takes up to a few hours; new clips and a summary "
                "follow here."
            )
        if action.kind == "restart_service":
            from clipforge.review.remote import nightly_running, request_restart

            service = str(a.get("service") or "")
            if service == "worker" and nightly_running(s, now):
                raise StaleAction("Clips are being made right now, so I won't restart that part. Ask again later.")
            request_restart(s, service, now)
            return f"Restarting the {service} now. It's back in about a minute; ask me to check it afterwards."
    raise StaleAction("I can't do that one")


def _campaigns(rt: Runtime, action: Action) -> str:
    """Slow, browser and network work: run in a thread."""
    from clipforge.discover.service import check_and_join, run_discovery

    with session_scope(rt.factory) as s:
        record_event(s, "assistant", "action", None, action.kind, actor="operator", detail=action.summary)
    joiner = rt.joiner_factory() if rt.joiner_factory and rt.settings.app.crweb.enabled else None
    if action.kind == "join_campaign":
        res = check_and_join(rt.settings, rt.factory, str(action.args.get("url") or ""),
                             anyway=bool(action.args.get("anyway")), joiner=joiner, now=rt.clock())  # fmt: skip
        return res.text
    rechecker = rt.rechecker_factory() if rt.rechecker_factory and rt.settings.app.crweb.enabled else None
    report = run_discovery(rt.settings, rt.factory, joiner=joiner, rechecker=rechecker, now=rt.clock())
    joined = [c.listing.title for c in report.items if c.decision == "joined"]
    paused = [c.listing.title for c in report.items if c.decision == "paused"]
    read = len(report.by("skipped", "joined", "paused", "deferred", "join_button"))
    lines = [f"Checked {report.listings} GTA 6 campaigns ({read} read in full)."]
    lines.append(f"Joined: {', '.join(joined)}." if joined else "None of the new ones fit, so I joined nothing.")
    if paused:
        lines.append(f"Joined but not clipped (rules don't fit): {', '.join(paused)}.")
    if report.by("deferred"):
        lines.append("Some had to wait: joins are spaced a few minutes apart. The next check picks them up.")
    return "\n".join(lines)


async def execute(rt: Runtime, action: Action) -> str:
    """Run a confirmed action. StaleAction texts are plain and safe to show."""
    if action.kind == "better_moment":
        if rt.better_moment is None:
            raise StaleAction("that isn't available right now")
        with session_scope(rt.factory) as s:
            record_event(s, "assistant", "action", None, action.kind, actor="operator", detail=action.summary)
        return await rt.better_moment(int(action.args.get("clip_id", 0)), int(action.args.get("stamp", 0)))
    if action.kind in ("new_hook", "shorter"):
        hook = rt.new_hook if action.kind == "new_hook" else rt.shorter
        if hook is None:
            raise StaleAction("that isn't available right now")
        with session_scope(rt.factory) as s:
            record_event(s, "assistant", "action", None, action.kind, actor="operator", detail=action.summary)
        return await hook(int(action.args.get("clip_id", 0)))
    if action.kind in ("check_campaigns", "join_campaign"):
        return await asyncio.to_thread(_campaigns, rt, action)
    return await asyncio.to_thread(_sync, rt, action)
