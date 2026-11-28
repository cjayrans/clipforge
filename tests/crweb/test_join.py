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
BRIEF = GOOD + " Creator requirements: Accounts must be dedicated to this streamer only."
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
    assert decision == "join_button"  # halted: no browser until the operator resumes
    assert page.actions == []
