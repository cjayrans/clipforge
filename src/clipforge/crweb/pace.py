"""Pace limits for the Content Rewards browser (COMPLIANCE invariant 15), from the `cr_actions` log."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipforge import compliance
from clipforge.config import Settings
from clipforge.costs import day_start_utc
from clipforge.db import CRActionRow, utcnow


def counts(session: Session, settings: Settings, *, now: datetime | None = None) -> compliance.PaceCounts:
    """Joins tonight (operator-timezone day) and in the last 7 days (attempts count, whatever their outcome), and
    seconds since the last action of any kind."""
    now = now or utcnow()
    joins = select(func.count()).select_from(CRActionRow).where(CRActionRow.kind == "join")
    tonight = session.scalar(joins.where(CRActionRow.at >= day_start_utc(now, settings.app.tz))) or 0
    week = session.scalar(joins.where(CRActionRow.at >= now - timedelta(days=7))) or 0
    last = session.scalar(select(func.max(CRActionRow.at)))
    since = (now - last).total_seconds() if last is not None else None
    return compliance.PaceCounts(int(tonight), int(week), since)


def check(session: Session, settings: Settings, kind: str, *, now: datetime | None = None) -> None:
    """Raises ComplianceError (#15) when `kind` may not run now."""
    cfg = settings.app.crweb
    compliance.assert_pace(
        kind,
        counts(session, settings, now=now),
        max_per_night=cfg.max_joins_per_night,
        max_per_week=cfg.max_joins_per_week,
        min_spacing_s=cfg.min_submit_spacing_s,
    )


def record(
    session: Session, kind: str, url: str, outcome: str, *, detail: str = "", post_id: int | None = None,
    now: datetime | None = None,
) -> CRActionRow:  # fmt: skip
    row = CRActionRow(at=now or utcnow(), kind=kind, url=url, outcome=outcome, detail=detail[:2000], post_id=post_id)
    session.add(row)
    session.flush()
    return row


def finish(session: Session, action_id: int, outcome: str, detail: str = "") -> None:
    """Set the outcome of an action recorded as `started` (one row per action: the limits count rows)."""
    row = session.get(CRActionRow, action_id)
    if row is not None:
        row.outcome = outcome
        row.detail = detail[:2000]
        session.flush()
