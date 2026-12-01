"""The rule-gap log (`rule_gaps`): every campaign rule we could not support or read clearly, and Content Rewards
rejection reasons of our submissions, for the weekly enhancement report. One row per campaign, stage and rule; a
rule seen again refreshes the money columns and `last_seen_at` (so a nightly re-check never inflates the counts)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.db import RuleGapRow, utcnow
from clipforge.schemas import CampaignRule, RuleVerdict

Stage = str  # pre_join | post_join | clip_rejection


def rule_key(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text.lower()).strip().encode("utf-8")).hexdigest()[:64]


def log_gaps(
    session: Session,
    rules: Sequence[CampaignRule],
    *,
    stage: Stage,
    campaign_name: str,
    campaign_url: str,
    rate_usd: float | None,
    budget_remaining_usd: float | None,
    campaign_id: int | None = None,
    now: datetime | None = None,
) -> int:
    """Write the unsupported/unclear rules. Returns how many were new."""
    now = now or utcnow()
    new = 0
    for r in rules:
        if r.verdict is RuleVerdict.SUPPORTED:
            continue
        key = rule_key(r.text)
        row = session.scalars(
            select(RuleGapRow).where(
                RuleGapRow.campaign_url == campaign_url, RuleGapRow.stage == stage, RuleGapRow.rule_key == key
            )
        ).first()
        if row is None:
            row = RuleGapRow(at=now, campaign_url=campaign_url, stage=stage, rule_key=key)
            session.add(row)
            new += 1
        row.last_seen_at = now
        row.campaign_name = campaign_name[:200]
        row.campaign_id = campaign_id
        row.rate_usd = rate_usd
        row.budget_remaining_usd = budget_remaining_usd
        row.rule_text = r.text[:1000]
        row.category = r.category.value
        row.verdict = r.verdict.value
        row.why = r.why
        row.enhancement = r.enhancement or "Add a pipeline capability for this rule"
    session.flush()
    return new


def log_rejection(
    session: Session,
    *,
    campaign_name: str,
    campaign_url: str,
    campaign_id: int | None,
    reason: str,
    rate_usd: float | None,
    budget_remaining_usd: float | None,
    now: datetime | None = None,
) -> bool:
    """A Content Rewards rejection reason of one of our submissions (category other, verdict rejected)."""
    now = now or utcnow()
    key = rule_key(reason)
    row = session.scalars(
        select(RuleGapRow).where(
            RuleGapRow.campaign_url == campaign_url, RuleGapRow.stage == "clip_rejection", RuleGapRow.rule_key == key
        )
    ).first()
    created = row is None
    if row is None:
        row = RuleGapRow(
            at=now, campaign_url=campaign_url, stage="clip_rejection", rule_key=key, category="other",
            verdict="rejected", enhancement="Find out why the brand rejected it and add a check before review",
        )  # fmt: skip
        session.add(row)
    row.last_seen_at = now
    row.campaign_name = campaign_name[:200]
    row.campaign_id = campaign_id
    row.rule_text = reason[:1000]
    row.why = "rejected by the campaign after submission"
    row.rate_usd = rate_usd
    row.budget_remaining_usd = budget_remaining_usd
    session.flush()
    return created


def log_join_outcome(
    session: Session,
    deferred: Sequence[CampaignRule],
    *,
    campaign_name: str,
    campaign_url: str,
    campaign_id: int | None,
    active: bool,
    rate_usd: float | None,
    budget_remaining_usd: float | None,
    still_blocked: Sequence[CampaignRule] = (),
    now: datetime | None = None,
) -> None:
    """A campaign joined with rules deferred to the post-join check: one `join_outcome` row per deferred rule,
    verdict `resolved` (the full brief made it ACTIVE) or `paused` (something was still unsupported or unclear)."""
    now = now or utcnow()
    why = (
        "the full brief after joining supported every rule: campaign ACTIVE"
        if active
        else "still blocked after joining: " + "; ".join(f"{r.verdict.value}: {r.text[:80]}" for r in still_blocked[:3])
    )
    for r in deferred:
        key = rule_key(r.text)
        row = session.scalars(
            select(RuleGapRow).where(
                RuleGapRow.campaign_url == campaign_url, RuleGapRow.stage == "join_outcome", RuleGapRow.rule_key == key
            )
        ).first()
        if row is None:
            row = RuleGapRow(at=now, campaign_url=campaign_url, stage="join_outcome", rule_key=key)
            session.add(row)
        row.last_seen_at = now
        row.campaign_name = campaign_name[:200]
        row.campaign_id = campaign_id
        row.rate_usd = rate_usd
        row.budget_remaining_usd = budget_remaining_usd
        row.rule_text = r.text[:1000]
        row.category = r.category.value
        row.verdict = "resolved" if active else "paused"
        row.why = why[:400]
        row.enhancement = r.enhancement or "Read this detail before joining (it shows only after joining)"
    session.flush()
