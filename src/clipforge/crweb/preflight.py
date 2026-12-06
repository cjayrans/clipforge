"""Before an evening, check that each campaign with clips waiting to post still takes submissions on Content Rewards
(worker job `cr_preflight`, every 60 s). A read of the campaign's joined page, no clicks (pace kind `read`, spaced like
every action, invariant 15). A campaign whose Submit button is off (out of budget, paused by the brand, not joined) is
closed (`submit.block_campaign`) before anything is posted for it: on 2026-12-05 six posts went out for a campaign
that had run out of budget and none could be submitted.

Two checks a day per campaign: from 5 minutes before the Arm message ("noon"), and in the 20 minutes before the first
slot ("evening").
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.crweb.browser import Browser, StopAutomation
from clipforge.crweb.submit import block_campaign
from clipforge.db import CampaignRow, CandidateRow, ClipRow, SourceRow, session_scope, utcnow
from clipforge.publish.dispatcher import submission_page_problem
from clipforge.publish.slots import first_slot_at, plan_slots
from clipforge.review.evening import arm_time, local_day
from clipforge.review.service import get_flag, set_flag
from clipforge.schemas import CampaignStatus, ClipState, hosted_on

log = logging.getLogger(__name__)

BEFORE_ARM = timedelta(minutes=5)
BEFORE_FIRST_SLOT = timedelta(minutes=20)


def window(settings: Settings, now: datetime) -> str | None:
    """Which check is due now: "noon", "evening" or None."""
    day = local_day(settings, now)
    first = first_slot_at(plan_slots(settings.app, day))
    if first is None or now >= first:
        return None
    if now >= first - BEFORE_FIRST_SLOT:
        return "evening"
    arm = arm_time(settings, day)
    if arm is not None and now >= arm - BEFORE_ARM:
        return "noon"
    return None


def campaigns_waiting(session: Session) -> list[CampaignRow]:
    """ACTIVE contentrewards.com campaigns with an approved or scheduled clip."""
    ids = session.scalars(
        select(SourceRow.campaign_id)
        .join(CandidateRow, CandidateRow.source_id == SourceRow.id)
        .join(ClipRow, ClipRow.candidate_id == CandidateRow.id)
        .where(ClipRow.state.in_([ClipState.APPROVED, ClipState.SCHEDULED]))
        .distinct()
    ).all()
    rows = [session.get(CampaignRow, i) for i in sorted(set(ids))]
    return [
        r
        for r in rows
        if r is not None
        and r.status is CampaignStatus.ACTIVE
        and hosted_on(r.submission_url) == "contentrewards"
        and submission_page_problem(r.submission_url) is None  # a directory link has no Submit button to read
    ]


def flag_key(campaign_id: int, settings: Settings, now: datetime, name: str) -> str:
    return f"cr_preflight:{campaign_id}:{local_day(settings, now).isoformat()}:{name}"


def run_preflight(
    settings: Settings, factory: sessionmaker[Session], *, browser: Browser, now: datetime | None = None
) -> int:
    """Check at most one campaign per call. Returns 1 when a page was read."""
    now = now or utcnow()
    name = window(settings, now)
    if name is None or browser.usable() is not None:
        return 0
    with session_scope(factory) as s:
        todo = [c for c in campaigns_waiting(s) if get_flag(s, flag_key(c.id, settings, now, name)) is None]
        if not todo:
            return 0
        camp = todo[0]
        campaign_id, url = camp.id, camp.submission_url
        try:
            pace.check(s, settings, "read", now=now)
        except ComplianceError:
            return 0  # spacing: next tick
        action_id = pace.record(s, "read", url, "started", now=now).id
    try:
        with browser.open() as cr:
            cr.goto(url)
            reason = cr.submit_blocked()
    except StopAutomation as exc:  # the browser set the halt flag; submissions fall back to the hand message
        with session_scope(factory) as s:
            pace.finish(s, action_id, "halted", str(exc))
        return 0
    with session_scope(factory) as s:
        pace.finish(s, action_id, "blocked" if reason else "ok", reason or "submit open")
        set_flag(s, flag_key(campaign_id, settings, now, name), reason or "open")
        if reason:
            log.warning("campaign %s does not take submissions: %s", campaign_id, reason)
            block_campaign(s, settings, campaign_id, reason)
    return 1
