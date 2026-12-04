"""Submit each live post to its Content Rewards campaign within the 30-minute window, through the paced browser
(worker job `cr_submit`, every 60 s). contentrewards.com campaigns only (invariant 14): Whop-hosted ones keep the
Telegram Submit-now message. One attempt per post: a failure alerts the operator at once to submit by hand (the
Submit-now buttons stay the fallback) and is never retried; a CAPTCHA, login prompt or unexpected page halts all
automation (browser.py). At most one submission per tick, spaced by `crweb.min_submit_spacing_s` (invariant 15).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.crweb.browser import Browser, Selectors, StopAutomation
from clipforge.db import CampaignRow, CRActionRow, PostRow, SubmissionRow, session_scope, transition, utcnow
from clipforge.review import alerts
from clipforge.schemas import PostState, PublishMode, SubmissionState, hosted_on

log = logging.getLogger(__name__)


def auto_submits(settings: Settings, submission_url: str, *, made_in: PublishMode | None) -> bool:
    """True when this post is submitted by the browser (so the Submit-now message can say so): a post made in live
    mode, on a contentrewards.com campaign, with automation on and verified selectors."""
    cfg = settings.app.crweb
    if made_in is not PublishMode.LIVE:
        return False  # dry-run and private test posts are never submitted to a brand (COMPLIANCE note 4)
    if not cfg.enabled or hosted_on(submission_url) != "contentrewards":
        return False
    try:
        return Selectors.load(Path(cfg.selectors_path)).verified
    except (OSError, KeyError, TypeError):
        return False


@dataclass(frozen=True)
class Due:
    submission_id: int
    post_id: int
    post_url: str
    submission_url: str
    campaign_name: str
    deadline_at: datetime


def due(session: Session, settings: Settings, *, now: datetime) -> list[Due]:
    margin = timedelta(minutes=settings.app.crweb.submit_margin_minutes)
    tried = set(session.scalars(select(CRActionRow.post_id).where(CRActionRow.kind == "submit")).all())
    out: list[Due] = []
    rows = session.execute(
        select(SubmissionRow, PostRow, CampaignRow)
        .join(PostRow, PostRow.id == SubmissionRow.post_id)
        .join(CampaignRow, CampaignRow.id == SubmissionRow.campaign_id)
        .where(SubmissionRow.state == SubmissionState.AWAITING, PostRow.state == PostState.LIVE)
        .order_by(SubmissionRow.deadline_at)
    ).all()
    for sub, post, camp in rows:
        if post.post_url is None or post.id in tried or hosted_on(camp.submission_url) != "contentrewards":
            continue
        if post.publish_mode != PublishMode.LIVE.value:
            continue  # made in dry-run or private mode (or before modes were recorded): never auto-submitted
        if (urlsplit(post.post_url).hostname or "").endswith(".invalid"):
            continue  # dry-run fake URL: never submitted
        if sub.deadline_at - margin <= now:
            continue
        out.append(Due(sub.id, post.id, post.post_url, camp.submission_url, camp.name, sub.deadline_at))
    return out


def submit_due(
    settings: Settings, factory: sessionmaker[Session], *, browser: Browser, now: datetime | None = None
) -> int:
    """Submit at most one due post. Returns 1 when one was submitted."""
    now = now or utcnow()
    if browser.usable() is not None:
        return 0
    with session_scope(factory) as s:
        items = due(s, settings, now=now)
        if not items:
            return 0
        try:
            pace.check(s, settings, "submit", now=now)
        except ComplianceError:
            return 0  # spacing: the next tick tries again (the margin keeps it inside the deadline)
        item = items[0]
        action_id = pace.record(s, "submit", item.submission_url, "started", post_id=item.post_id, now=now).id
    sel = browser.sel
    try:
        with browser.open() as cr:
            cr.goto(item.submission_url)
            cr.click(sel.submit_open, "the Submit button")
            cr.wait_any([sel.submit_url_input], "the submit form")
            cr.fill(sel.submit_url_input, item.post_url, "the post URL field")
            if sel.submit_accept:
                cr.click(sel.submit_accept, "the requirements checkbox")
            cr.click(sel.submit_confirm, "the confirm button")
            if sel.submit_success:
                cr.wait_any([sel.submit_success], "the submitted confirmation")
            else:  # no confirmation text known: the form closing is the confirmation
                cr.wait_gone(sel.submit_url_input, "closing the submit form")
    except StopAutomation as exc:
        _failed(factory, item, action_id, f"automation stopped: {exc}", halted=True)
        return 0
    except Exception as exc:  # noqa: BLE001 - any browser failure: tell the operator to submit by hand, now
        _failed(factory, item, action_id, f"{type(exc).__name__}: {exc}"[:300], halted=False)
        return 0
    with session_scope(factory) as s:
        pace.finish(s, action_id, "ok", "submitted")
        sub = s.get(SubmissionRow, item.submission_id)
        if sub is not None and sub.state is SubmissionState.AWAITING:
            sub.submitted_at = utcnow()
            transition(s, sub, SubmissionState.SUBMITTED, actor="system", detail="auto-submitted on Content Rewards")
        alerts.raise_alert(
            s, alerts.POST_URL_READY, item.post_id, f"Auto-submitted to {item.campaign_name}: {item.post_url}"
        )
    return 1


def _failed(factory: sessionmaker[Session], item: Due, action_id: int, why: str, *, halted: bool) -> None:
    with session_scope(factory) as s:
        pace.finish(s, action_id, "halted" if halted else "failed", why)
        alerts.raise_alert(
            s, alerts.CR_SUBMIT_FAILED, item.post_id,
            f"SUBMIT BY HAND: auto-submit to {item.campaign_name} failed ({why}). Post: {item.post_url} "
            f"Submit here: {item.submission_url} before {item.deadline_at:%H:%M} UTC, then tap Submitted.",
        )  # fmt: skip
