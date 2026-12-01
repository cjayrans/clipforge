"""Weekly read-only pass over our Content Rewards submissions: rejection reasons go to the rule-gap log (stage
clip_rejection). Only reads pages (no clicks besides navigation); paced and halted like every browser action. The
reconcile flow (operator) stays the source of truth for brand decisions; this only collects the reasons."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.crweb.browser import Browser, StopAutomation
from clipforge.db import CampaignRow, PostRow, SubmissionRow, session_scope, utcnow
from clipforge.discover import gaps
from clipforge.schemas import SubmissionState, hosted_on

REASON_RE = re.compile(r"(?:reason|rejected because|rejection reason)\s*[:\-]?\s*(.{3,300}?)(?:\n|$)", re.I)


@dataclass(frozen=True)
class OurPost:
    post_url: str
    campaign_id: int
    campaign_name: str
    campaign_url: str
    rate_usd: float | None
    budget_remaining_usd: float | None


def rejections_from_text(page_text: str, posts: Sequence[OurPost]) -> list[tuple[OurPost, str]]:
    """For each of our post URLs on the page, the rejection reason shown near it (within the next 600 chars), if the
    text there says rejected."""
    out: list[tuple[OurPost, str]] = []
    for p in posts:
        i = page_text.find(p.post_url)
        if i < 0:
            continue
        near = page_text[i : i + 600]
        if "reject" not in near.lower():
            continue
        m = REASON_RE.search(near)
        out.append((p, (m.group(1).strip() if m else "rejected (no reason shown)")[:300]))
    return out


def submitted_posts(session: Session) -> list[OurPost]:
    rows = session.execute(
        select(PostRow, CampaignRow)
        .join(SubmissionRow, SubmissionRow.post_id == PostRow.id)
        .join(CampaignRow, CampaignRow.id == SubmissionRow.campaign_id)
        .where(SubmissionRow.state == SubmissionState.SUBMITTED, PostRow.post_url.is_not(None))
    ).all()
    return [
        OurPost(post.post_url or "", camp.id, camp.name, camp.url, camp.cpm_usd, camp.budget_remaining_usd)
        for post, camp in rows
        if hosted_on(camp.submission_url) == "contentrewards"
    ]


def read_rejections(
    settings: Settings, factory: sessionmaker[Session], *, browser: Browser, now: datetime | None = None
) -> int:
    """Returns how many new rejection reasons were logged."""
    now = now or utcnow()
    if browser.usable() is not None:
        return 0
    with session_scope(factory) as s:
        posts = submitted_posts(s)
        if not posts:
            return 0
        try:
            pace.check(s, settings, "read", now=now)
        except ComplianceError:
            return 0
        action_id = pace.record(s, "read", browser.sel.submissions_url, "started", now=now).id
    try:
        with browser.open() as cr:
            cr.goto(browser.sel.submissions_url)
            text = cr.text("main", "the submissions list")
    except StopAutomation as exc:  # Browser.open turns any other browser error into StopAutomation too
        with session_scope(factory) as s:
            pace.finish(s, action_id, "halted", str(exc))
        return 0
    new = 0
    with session_scope(factory) as s:
        pace.finish(s, action_id, "ok", f"{len(text)} chars")
        for post, reason in rejections_from_text(text, posts):
            new += gaps.log_rejection(
                s, campaign_name=post.campaign_name, campaign_url=post.campaign_url, campaign_id=post.campaign_id,
                reason=reason, rate_usd=post.rate_usd, budget_remaining_usd=post.budget_remaining_usd, now=now,
            )  # fmt: skip
    return new
