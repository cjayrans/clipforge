# ruff: noqa: F811  (the `on` and `db` fixtures come from tests.crweb.test_browser)
"""Invariant 14, 2026-12-12 carve-out: a campaign page that shows neither Join Campaign nor Submit clip closes only
that campaign, and only when it is surely the campaign's rendered, signed-in page. Every other page with no button
halts with a screenshot and closes nothing, for every caller: submit, preflight, join, re-check."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.crweb import preflight
from clipforge.crweb.browser import NO_BUTTON_FLAG, Browser, Selectors, halted
from clipforge.crweb.submit import submit_due
from clipforge.db import CampaignRow, CRActionRow, FlagRow, session_scope, utcnow
from clipforge.discover import recheck
from clipforge.rank.claude_client import ClaudeClient
from clipforge.schemas import CampaignStatus
from tests.crweb.fakes import SEL, FakeContext, FakePage, Screen
from tests.crweb.test_browser import CAMP, NOW, _live_post, db, on  # noqa: F401
from tests.crweb.test_join import CAMP as JOIN_CAMP
from tests.crweb.test_join import run as run_join
from tests.crweb.test_preflight import EVENING, _waiting
from tests.discover.pages import detail_page
from tests.discover.test_service import GOOD_RULES
from tests.rank.anthropic_mock import FakeAnthropic, json_text
from tests.support.factories import Factory

ENDED = "This campaign has ended."
ScreenMaker = Callable[[str], Screen]


def _browser(on: Settings, db: sessionmaker[Session], page: FakePage, sel: Selectors) -> Browser:
    return Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=sel, sleep=lambda _s: None)


def _status(db: sessionmaker[Session], cid: int) -> CampaignStatus:
    with session_scope(db) as s:
        row = s.get(CampaignRow, cid)
        assert row is not None
        return row.status


def via_submit(on: Settings, db: sessionmaker[Session], make: ScreenMaker, sel: Selectors) -> tuple[bool, FakePage]:
    with session_scope(db) as s:
        cid = _live_post(Factory(s)).campaign_id
    page = FakePage({CAMP: make(CAMP)})
    submit_due(on, db, browser=_browser(on, db, page, sel), now=NOW + timedelta(minutes=2))
    return _status(db, cid) is not CampaignStatus.ACTIVE, page


def via_preflight(on: Settings, db: sessionmaker[Session], make: ScreenMaker, sel: Selectors) -> tuple[bool, FakePage]:
    cid = _waiting(db)
    page = FakePage({CAMP: make(CAMP)})
    preflight.run_preflight(on, db, browser=_browser(on, db, page, sel), now=EVENING)
    return _status(db, cid) is not CampaignStatus.ACTIVE, page


def via_join(on: Settings, db: sessionmaker[Session], make: ScreenMaker, sel: Selectors) -> tuple[bool, FakePage]:
    if sel is not SEL:
        pytest.skip("the join helper uses the default selectors; empty markers are covered by the other callers")
    decision, page = run_join(on, db, {JOIN_CAMP: make(JOIN_CAMP)}, GOOD_RULES)
    return decision == "join_failed", page


class _Directory:
    def get(self, u: str) -> str:
        return detail_page("abc", description="Clip the streamer's GTA 6 streams.")


def via_recheck(on: Settings, db: sessionmaker[Session], make: ScreenMaker, sel: Selectors) -> tuple[bool, FakePage]:
    with session_scope(db) as s:
        cid = Factory(s).campaign(status="paused", url=CAMP, submission_url=CAMP).id
    page = FakePage({CAMP: make(CAMP)})
    fake = FakeAnthropic(default=lambda _b: json_text(GOOD_RULES))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, backoff_s=0, http_client=fake.http_client())
    recheck.recheck_campaign(on, db, cid, browser=_browser(on, db, page, sel), claude=claude, directory=_Directory(),
                             now=NOW)  # fmt: skip
    with session_scope(db) as s:
        outcomes = [a.outcome for a in s.scalars(select(CRActionRow))]
    return "blocked" in outcomes, page


CALLERS = [via_submit, via_preflight, via_join, via_recheck]


def _signed_in(main: str | None) -> ScreenMaker:
    def make(url: str) -> Screen:
        elements = {"text=Earnings": ""}
        if main is not None:
            elements["main"] = main
        return Screen(url, elements=elements)

    return make


HALTING: dict[str, ScreenMaker] = {
    "signed out": lambda url: Screen(url, elements={"main": ENDED}),
    "captcha": lambda url: Screen(url, elements={"text=Earnings": "", "main": ENDED, "text=Verify you are human": ""}),
    "not rendered (no main)": _signed_in(None),
    "empty main": _signed_in("   "),
    "error page": _signed_in("Something went wrong. Please try again."),
    "page could not be found": _signed_in("This page could not be found."),
    "still loading": lambda url: Screen(  # 2026-12-09: the page never finished loading its status and button
        url, elements={"text=Earnings": "", "main": "Campaign\nChecking status...", SEL.loading_markers[0]: ""}
    ),
    "moved to another page": lambda url: Screen(
        "https://contentrewards.com/c/discover", elements={"text=Earnings": "", "main": "Discover campaigns"}
    ),
}


@pytest.mark.parametrize("caller", CALLERS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("case", sorted(HALTING))
def test_a_page_with_no_button_that_is_not_surely_the_campaign_halts(
    on: Settings, db: sessionmaker[Session], caller: Callable[..., tuple[bool, FakePage]], case: str
) -> None:
    closed, page = caller(on, db, HALTING[case], SEL)
    assert not closed
    assert page.shots  # a screenshot for the operator
    assert all(kind != "click" for kind, _ in page.actions)
    with session_scope(db) as s:
        assert halted(s) is not None


@pytest.mark.parametrize("caller", [via_submit, via_preflight, via_recheck], ids=lambda f: f.__name__)
def test_without_signed_in_markers_a_page_with_no_button_halts(
    on: Settings, db: sessionmaker[Session], caller: Callable[..., tuple[bool, FakePage]]
) -> None:
    """Without the markers nothing proves the page is signed in (a signed-out page also lacks the buttons)."""
    closed, page = caller(on, db, _signed_in(ENDED), replace(SEL, signed_in_markers=[]))
    assert not closed
    with session_scope(db) as s:
        assert halted(s) is not None


@pytest.mark.parametrize("caller", CALLERS, ids=lambda f: f.__name__)
def test_a_second_campaign_with_no_button_on_one_day_halts(
    on: Settings, db: sessionmaker[Session], caller: Callable[..., tuple[bool, FakePage]]
) -> None:
    """Renamed buttons would close every campaign one by one: the second such page of a day halts instead."""
    with session_scope(db) as s:
        s.add(FlagRow(key=NO_BUTTON_FLAG, value=utcnow().astimezone(on.app.tz).date().isoformat()))
    closed, page = caller(on, db, _signed_in(ENDED), SEL)
    assert not closed
    with session_scope(db) as s:
        assert halted(s) is not None


@pytest.mark.parametrize("caller", CALLERS, ids=lambda f: f.__name__)
def test_the_signed_in_rendered_campaign_page_closes_only_that_campaign(
    on: Settings, db: sessionmaker[Session], caller: Callable[..., tuple[bool, FakePage]]
) -> None:
    closed, page = caller(on, db, _signed_in(ENDED), SEL)
    assert closed
    assert page.shots == []
    assert all(kind != "click" for kind, _ in page.actions)
    with session_scope(db) as s:
        assert halted(s) is None


class _LateCaptchaPage(FakePage):
    """The CAPTCHA shows up only while the code waits for a button (after goto's own page check)."""

    def wait_for_timeout(self, timeout: float) -> None:
        self.screen.elements["text=Verify you are human"] = ""


def test_a_captcha_that_appears_while_waiting_for_a_button_halts(on: Settings, db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        cid = _live_post(Factory(s)).campaign_id
    page = _LateCaptchaPage({CAMP: _signed_in(ENDED)(CAMP)})
    submit_due(on, db, browser=_browser(on, db, page, SEL), now=NOW + timedelta(minutes=2))
    assert _status(db, cid) is CampaignStatus.ACTIVE
    assert page.shots
    assert "captcha" in page.shots[0]
    with session_scope(db) as s:
        assert (halted(s) or "").startswith("captcha")
