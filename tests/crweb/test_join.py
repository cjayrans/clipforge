# ruff: noqa: E501  (rule fixtures read best one per line)
"""Joining with the paced browser: the full brief is checked again after joining; a newly revealed rule we cannot
follow registers the campaign PAUSED, logs the gap (post_join) and alerts; the pace defers the next join."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.crweb.browser import Browser
from clipforge.crweb.join import join_campaign
from clipforge.db import CampaignRow, EventRow, RuleGapRow, make_session_factory, session_scope
from clipforge.discover.directory import parse_detail, parse_directory
from clipforge.discover.rules import Extraction
from clipforge.rank.claude_client import ClaudeClient
from clipforge.schemas import CampaignStatus
from tests.crweb.fakes import SEL, FakeContext, FakePage, Screen
from tests.discover.pages import card, detail_page, directory, url
from tests.discover.test_service import GOOD, GOOD_RULES, extraction
from tests.rank.anthropic_mock import FakeAnthropic, json_text

NOW = datetime(2026, 11, 28, 3, 40, tzinfo=UTC)
CAMP = url("a")
BRIEF = GOOD + " Creator requirements: Accounts must be dedicated to this streamer only. Check the requirement doc."
JOINED = {
    CAMP: Screen(CAMP, elements={"text=Join Campaign": ""}, clicks={"text=Join Campaign": "joined"}),
    "joined": Screen(CAMP, elements={"text=Submit": "", "main": BRIEF}),
}


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def on(settings: Settings) -> Settings:
    app = settings.app.model_copy(update={"crweb": settings.app.crweb.model_copy(update={"enabled": True})})
    s = Settings(app, settings.secrets, settings.env)
    (s.data_dir / app.crweb.profile_dir).mkdir(parents=True, exist_ok=True)
    return s


def run(
    on: Settings, db: sessionmaker[Session], screens: dict[str, Screen], brief_rules: dict[str, Any]
) -> tuple[str, FakePage]:
    page = FakePage(dict(screens))
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    fake = FakeAnthropic(default=lambda _body: json_text(brief_rules))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    lst = parse_directory(directory(card("a")))[0]
    detail = parse_detail(detail_page("a", description=GOOD), lst)
    ext = Extraction(kind="stream_clipping", channels=["streamer_a"], summary="")
    return join_campaign(on, db, detail, [], ext, browser=br, claude=claude, now=NOW), page


def test_join_reads_the_brief_and_registers_the_campaign_active(on: Settings, db: sessionmaker[Session]) -> None:
    decision, page = run(on, db, JOINED, GOOD_RULES)
    assert decision == "joined"
    assert ("click", "text=Join Campaign") in page.actions
    with session_scope(db) as s:
        camp = s.scalars(select(CampaignRow)).one()
        assert camp.status is CampaignStatus.ACTIVE
        assert camp.stream_channels == ["streamer_a"]
        assert camp.auto_register_vods
    assert (on.data_dir / "campaigns" / f"{camp.slug}.json").is_file()


def test_a_rule_revealed_after_joining_pauses_the_campaign(on: Settings, db: sessionmaker[Session]) -> None:
    rules = extraction(
        GOOD_RULES["rules"]
        + [
            {
                "text": "Accounts must be dedicated to this streamer only",
                "category": "account_requirements",
                "capability": "dedicated_account",
                "enhancement": "A second account set per streamer",
            }
        ],
        channels=["streamer_a"],
    )
    decision, _ = run(on, db, JOINED, rules)
    assert decision == "paused"
    with session_scope(db) as s:
        camp = s.scalars(select(CampaignRow)).one()
        assert camp.status is CampaignStatus.PAUSED
        gap = s.scalars(select(RuleGapRow)).one()
        assert (gap.stage, gap.category) == ("post_join", "account_requirements")
        alert = s.scalars(select(EventRow).where(EventRow.to_state == "campaign_paused")).one()
        assert "PAUSED" in alert.detail


def test_the_second_join_of_a_night_is_deferred(on: Settings, db: sessionmaker[Session]) -> None:
    first, _ = run(on, db, JOINED, GOOD_RULES)
    assert first == "joined"
    second, page = run(on, db, JOINED, GOOD_RULES)
    assert second == "deferred"
    assert page.actions == []


def test_a_captcha_during_join_halts_everything(on: Settings, db: sessionmaker[Session]) -> None:
    screens = {CAMP: Screen(CAMP, frames=["https://challenges.cloudflare.com/x"])}
    decision, _ = run(on, db, screens, GOOD_RULES)
    assert decision == "halted"
    with session_scope(db) as s:
        assert s.scalars(select(CampaignRow)).all() == []
    decision, page = run(on, db, JOINED, GOOD_RULES)
    assert decision == "deferred"  # halted: no browser until resumed; the next discovery run tries again
    assert page.actions == []


def _deferred_pre_join(on: Settings) -> list[Any]:
    from clipforge.discover.service import judge_context
    from clipforge.discover.verdict import ExtractedRule, judge_all

    lst = parse_directory(directory(card("a")))[0]
    d = parse_detail(detail_page("a", description=GOOD + " Check Requirement Doc for more details."), lst)
    raw = [
        ExtractedRule("Check Requirement Doc for more details", "other", None, unclear=True, why="doc", after_join=True)
    ]
    rules = judge_all(raw, judge_context(on, d))
    assert rules[0].deferred
    return rules


def run_deferred(on: Settings, db: sessionmaker[Session], brief_rules: dict[str, Any]) -> str:
    page = FakePage(dict(JOINED))
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    fake = FakeAnthropic(default=lambda _body: json_text(brief_rules))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    lst = parse_directory(directory(card("a")))[0]
    detail = parse_detail(detail_page("a", description=GOOD), lst)
    ext = Extraction(kind="stream_clipping", channels=["streamer_a"], summary="")
    return join_campaign(on, db, detail, _deferred_pre_join(on), ext, browser=br, claude=claude, now=NOW)


def test_a_deferred_join_that_the_full_brief_resolves_is_active_and_logged(
    on: Settings, db: sessionmaker[Session]
) -> None:
    assert run_deferred(on, db, GOOD_RULES) == "joined"
    with session_scope(db) as s:
        assert s.scalars(select(CampaignRow)).one().status is CampaignStatus.ACTIVE
        outcome = s.scalars(select(RuleGapRow).where(RuleGapRow.stage == "join_outcome")).one()
        assert outcome.verdict == "resolved"
        assert "ACTIVE" in outcome.why


def test_a_deferred_join_still_unclear_after_joining_is_paused_and_logged(
    on: Settings, db: sessionmaker[Session]
) -> None:
    still = extraction(
        GOOD_RULES["rules"]
        + [
            {
                "text": "Check the requirement doc",
                "category": "other",
                "capability": "none",
                "unclear": True,
                "why": "the doc is a Notion page",
                "after_join": True,
            }
        ],
        channels=["streamer_a"],
    )
    assert run_deferred(on, db, still) == "paused"
    with session_scope(db) as s:
        assert s.scalars(select(CampaignRow)).one().status is CampaignStatus.PAUSED
        outcome = s.scalars(select(RuleGapRow).where(RuleGapRow.stage == "join_outcome")).one()
        assert outcome.verdict == "paused"
        assert "still blocked after joining" in outcome.why


def test_a_confirm_dialog_after_join_is_confirmed(on: Settings, db: sessionmaker[Session]) -> None:
    """Content Rewards may ask to confirm after "Join Campaign" (not seen yet): the confirm button is clicked only
    when that dialog shows up."""
    from dataclasses import replace

    import tests.crweb.fakes as fakes

    screens = {
        CAMP: Screen(CAMP, elements={"text=Join Campaign": ""}, clicks={"text=Join Campaign": "confirm"}),
        "confirm": Screen(CAMP, elements={"dialog-join": ""}, clicks={"dialog-join": "joined"}),
        "joined": Screen(CAMP, elements={"text=Submit": "", "main": GOOD}),
    }
    old = fakes.SEL
    try:
        globals()["SEL"] = replace(old, join_confirm="dialog-join")
        decision, page = run(on, db, screens, GOOD_RULES)
    finally:
        globals()["SEL"] = old
    assert decision == "joined"
    assert ("click", "dialog-join") in page.actions


def test_a_join_that_never_shows_the_joined_page_halts(on: Settings, db: sessionmaker[Session]) -> None:
    screens = {CAMP: Screen(CAMP, elements={"text=Join Campaign": ""}, clicks={"text=Join Campaign": "odd"}),
               "odd": Screen(CAMP, elements={"text=Something else": ""})}  # fmt: skip
    decision, _ = run(on, db, screens, GOOD_RULES)
    assert decision != "joined"
    with session_scope(db) as s:
        assert s.scalars(select(CampaignRow)).all() == []


def test_a_greyed_out_join_button_skips_that_campaign_without_a_halt(on: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-08: a closed or full campaign's Join button is disabled; that campaign is skipped (join_failed, never
    retried) and automation goes on - it used to halt everything for a day and a half."""
    from clipforge.crweb.browser import halted

    closed = {CAMP: Screen(CAMP, elements={"text=Join Campaign": "", "main": "This campaign is full."},
                           disabled={"text=Join Campaign"})}  # fmt: skip
    decision, page = run(on, db, closed, GOOD_RULES)
    assert decision == "join_failed"
    assert ("click", "text=Join Campaign") not in page.actions
    with session_scope(db) as s:
        assert halted(s) is None
        assert s.scalars(select(CampaignRow)).all() == []


@pytest.mark.parametrize(
    ("main", "reason"),
    [
        ("Apply to work on this campaign", "no Join Campaign button"),
        ("This campaign has ended and takes no new creators.", "This campaign has ended and takes no new creators"),
    ],
)
def test_a_signed_in_page_without_join_or_submit_skips_that_campaign_without_a_halt(
    on: Settings, db: sessionmaker[Session], main: str, reason: str
) -> None:
    """2026-12-12: a campaign page that shows neither Join Campaign nor Submit clip (application only, ended) halted
    every auto-submit for three days. Now only that campaign is skipped (join_failed, never retried): no click, no
    screenshot, no halt."""
    from clipforge.crweb.browser import halted
    from clipforge.db import CRActionRow

    screens = {CAMP: Screen(CAMP, elements={"text=Earnings": "", "main": main})}
    decision, page = run(on, db, screens, GOOD_RULES)
    assert decision == "join_failed"
    assert all(kind != "click" for kind, _ in page.actions)
    assert page.shots == []
    with session_scope(db) as s:
        assert halted(s) is None
        assert s.scalars(select(CampaignRow)).all() == []
        assert [e.to_state for e in s.scalars(select(EventRow).where(EventRow.entity == "alert"))] == []
        action = s.scalars(select(CRActionRow)).one()
        assert action.outcome == "failed"
        assert reason in action.detail


def test_a_signed_out_page_without_join_or_submit_still_halts(on: Settings, db: sessionmaker[Session]) -> None:
    """Invariant 14: without the signed-in sidebar the missing buttons may be a logged-out session: halt."""
    from clipforge.crweb.browser import halted

    screens = {CAMP: Screen(CAMP, elements={"main": "Apply to work on this campaign"})}
    decision, page = run(on, db, screens, GOOD_RULES)
    assert decision == "halted"
    assert page.shots
    with session_scope(db) as s:
        assert halted(s) is not None


def test_out_of_credit_after_joining_defers_instead_of_failing_for_good(
    on: Settings, db: sessionmaker[Session]
) -> None:
    """The brief could not be checked (Anthropic credit used up): the next run reads it again; `join_failed` would
    never retry it."""
    from tests.rank.anthropic_mock import error

    page = FakePage(dict(JOINED))
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    no_credit = "Your credit balance is too low to access the Anthropic API."
    fake = FakeAnthropic(default=lambda _body: error(400, "invalid_request_error", no_credit))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    lst = parse_directory(directory(card("a")))[0]
    detail = parse_detail(detail_page("a", description=GOOD), lst)
    ext = Extraction(kind="stream_clipping", channels=["streamer_a"], summary="")
    assert join_campaign(on, db, detail, [], ext, browser=br, claude=claude, now=NOW) == "deferred"
    with session_scope(db) as s:
        assert s.scalars(select(CampaignRow)).all() == []


class _SlowPage(FakePage):
    """Shows the loading state (2026-12-09 screenshot: "Checking status...", a Loading button) for a few seconds,
    then the rendered campaign page."""

    def __init__(self, screens: dict[str, Screen], ready_after: int) -> None:
        super().__init__(screens)
        self.waits = 0
        self.ready_after = ready_after

    def wait_for_timeout(self, timeout: float) -> None:
        self.waits += 1
        if self.waits == self.ready_after and self.screen is self.screens[CAMP]:
            self.screen = self.screens["ready"]


@pytest.mark.parametrize("ready_after", [3, 60, 100])  # 1.5 s, 30 s, 50 s: past the plain 20 s wait
def test_a_campaign_page_still_loading_is_waited_for_then_joined(
    on: Settings, db: sessionmaker[Session], ready_after: int
) -> None:
    """2026-12-09 incident: the join read the page before its Join button rendered and halted all automation."""
    from clipforge.crweb.browser import halted

    loading = SEL.loading_markers[0]
    screens = {
        CAMP: Screen(CAMP, elements={"text=Earnings": "", "main": "Checking status...", loading: ""}),
        "ready": Screen(
            CAMP, elements={"text=Join Campaign": "", "text=Earnings": ""}, clicks={"text=Join Campaign": "joined"}
        ),  # fmt: skip
        "joined": JOINED["joined"],
    }
    page = _SlowPage(screens, ready_after)
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    fake = FakeAnthropic(default=lambda _body: json_text(GOOD_RULES))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    lst = parse_directory(directory(card("a")))[0]
    detail = parse_detail(detail_page("a", description=GOOD), lst)
    ext = Extraction(kind="stream_clipping", channels=["streamer_a"], summary="")
    assert join_campaign(on, db, detail, [], ext, browser=br, claude=claude, now=NOW) == "joined"
    assert ("click", "text=Join Campaign") in page.actions
    with session_scope(db) as s:
        assert halted(s) is None
