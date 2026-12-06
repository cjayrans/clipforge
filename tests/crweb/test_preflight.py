"""Before an evening: a campaign with clips waiting must still take submissions on Content Rewards (2026-12-05: six
posts went out for a campaign that had run out of budget). Read only, paced, at most one page per tick."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.crweb import preflight
from clipforge.crweb.browser import halted
from clipforge.db import CampaignRow, ClipRow, CRActionRow, EventRow, session_scope
from clipforge.schemas import CampaignStatus, ClipState
from tests.crweb.fakes import FakePage, Screen
from tests.crweb.test_browser import CAMP, browser, db, on  # noqa: F401
from tests.publish.test_dispatcher import approved_clip
from tests.support.factories import Factory

NOON = datetime(2026, 11, 23, 17, 0, tzinfo=UTC)  # Monday 12:00 ET (arm_message_at unset in tests: see window())
EVENING = datetime(2026, 11, 24, 0, 55, tzinfo=UTC)  # Monday 19:55 ET, 15 min before the first slot


def _waiting(db: sessionmaker[Session]) -> int:  # noqa: F811
    with session_scope(db) as s:
        clip = approved_clip(Factory(s), s)
        camp = s.scalars(select(CampaignRow)).one()
        camp.submission_url = CAMP
        assert clip.state is ClipState.APPROVED
        return camp.id


def test_windows(on: Settings) -> None:  # noqa: F811
    assert preflight.window(on, EVENING) == "evening"
    assert preflight.window(on, EVENING - timedelta(minutes=10)) is None  # 19:45: before both windows in tests
    assert preflight.window(on, datetime(2026, 11, 23, 15, 0, tzinfo=UTC)) is None  # 10:00 ET
    assert preflight.window(on, datetime(2026, 11, 24, 1, 10, tzinfo=UTC)) is None  # the first slot itself


def test_an_open_campaign_is_read_once_per_window_without_clicks(
    on: Settings,  # noqa: F811
    db: sessionmaker[Session],  # noqa: F811
) -> None:
    cid = _waiting(db)
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Submit": "", "text=Earnings": "", "main": "Joined"})})
    assert preflight.run_preflight(on, db, browser=browser(on, db, page), now=EVENING) == 1
    assert preflight.run_preflight(on, db, browser=browser(on, db, page), now=EVENING + timedelta(minutes=3)) == 0
    assert all(kind == "goto" for kind, _ in page.actions)
    with session_scope(db) as s:
        assert s.get(CampaignRow, cid).status is CampaignStatus.ACTIVE  # type: ignore[union-attr]
        assert [(a.kind, a.outcome) for a in s.scalars(select(CRActionRow))] == [("read", "ok")]


def test_a_campaign_out_of_budget_is_closed_before_anything_posts(
    on: Settings,  # noqa: F811
    db: sessionmaker[Session],  # noqa: F811
) -> None:
    cid = _waiting(db)
    text = "Joined · Paused\nSubmit clip\nThis campaign is out of budget. Scheduled payouts still go out."
    page = FakePage(
        {CAMP: Screen(CAMP, elements={"text=Submit": "", "text=Earnings": "", "main": text}, disabled={"text=Submit"})}
    )
    assert preflight.run_preflight(on, db, browser=browser(on, db, page), now=EVENING) == 1
    with session_scope(db) as s:
        assert halted(s) is None  # a campaign stop, not a halt
        assert s.get(CampaignRow, cid).status is CampaignStatus.DRAINED  # type: ignore[union-attr]
        assert {c.state for c in s.scalars(select(ClipRow))} == {ClipState.EXPIRED}
        (alert,) = s.scalars(select(EventRow).where(EventRow.to_state == "campaign_closed")).all()
        assert "ran out of money" in alert.detail


def test_a_campaign_not_joined_is_paused(on: Settings, db: sessionmaker[Session]) -> None:  # noqa: F811
    cid = _waiting(db)
    page = FakePage(
        {CAMP: Screen(CAMP, elements={"text=Join Campaign": "", "text=Earnings": "", "main": "Join this campaign"})}
    )
    assert preflight.run_preflight(on, db, browser=browser(on, db, page), now=EVENING) == 1
    with session_scope(db) as s:
        assert s.get(CampaignRow, cid).status is CampaignStatus.PAUSED  # type: ignore[union-attr]


def test_nothing_runs_outside_the_windows(on: Settings, db: sessionmaker[Session]) -> None:  # noqa: F811
    _waiting(db)
    page = FakePage({})
    assert preflight.run_preflight(on, db, browser=browser(on, db, page), now=NOON - timedelta(hours=2)) == 0
    assert page.actions == []
