"""Pace limits for the Content Rewards browser (COMPLIANCE invariant 15), from the `cr_actions` log."""

from __future__ import annotations

import random
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipforge import compliance
from clipforge.config import Settings
from clipforge.db import CRActionRow, utcnow


def counts(session: Session, *, now: datetime | None = None) -> compliance.PaceCounts:
    """Seconds since the last join attempt (whatever its outcome) and since the last action of any kind."""
    now = now or utcnow()
    last_join = session.scalar(select(func.max(CRActionRow.at)).where(CRActionRow.kind == "join"))
    last = session.scalar(select(func.max(CRActionRow.at)))
    return compliance.PaceCounts(
        _since(now, last_join),
        _since(now, last),
    )


def _since(now: datetime, at: datetime | None) -> float | None:
    if at is None:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return (now - at).total_seconds()


def join_gap_s(settings: Settings, rng: random.Random | None = None) -> float:
    """A random gap to wait between two joins, from `crweb.join_spacing_s` (invariant 15)."""
    low, high = settings.app.crweb.join_spacing_s
    return (rng or random).uniform(low, high)


def check(session: Session, settings: Settings, kind: str, *, now: datetime | None = None) -> None:
    """Raises ComplianceError (#15) when `kind` may not run now."""
    cfg = settings.app.crweb
    compliance.assert_pace(
        kind,
        counts(session, now=now),
        join_gap_s=cfg.join_spacing_s[0],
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
