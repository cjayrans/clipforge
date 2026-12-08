# ruff: noqa: E501  (rule fixtures read best one per line)
"""Streamers by game (2026-12-08): discovery reads every directory page, and a streamer campaign that never names
the niche game counts when the streamer plays it on Twitch. Such campaigns are clipped only where the game was live."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import DiscoveredCampaignRow, make_session_factory, session_scope
from clipforge.discover import campaign_gen
from clipforge.discover.directory import next_page_url, parse_detail, parse_directory, twitch_logins
from clipforge.discover.service import NOT_PLAYING, run_discovery
from clipforge.discover.verdict import ExtractedRule, judge_all
from tests.discover.pages import _page, card, detail_page, url
from tests.discover.test_service import NOW, FakeDirectory, claude, extraction
from tests.rank.anthropic_mock import FakeAnthropic, json_text

CLIPPING = "https://contentrewards.com/c/discover/clipping"
GAME = "Grand Theft Auto VI"
RULES = extraction(
    [
        {"text": "twitch.tv/streamer_z", "category": "footage_source", "capability": "twitch_vods", "params": {"channels": ["streamer_z"]}},
        {"text": "No engagement bait", "category": "banned_content", "capability": "no_engagement_bait"},
    ],
    channels=["streamer_z"],
)  # fmt: skip
DESC = "Clip my streams! twitch.tv/streamer_z No engagement bait"


class FakeHelix:
    def __init__(self, shares: dict[str, tuple[float, int]]) -> None:
        self.shares = shares
        self.calls: list[str] = []

    def game_id(self, name: str) -> str | None:
        return "gta" if name == GAME else None

    def game_share(self, login: str, game_id: str, *, since: datetime, until: datetime) -> tuple[float, int] | None:
        self.calls.append(login)
        assert until - since == timedelta(days=7)
        return self.shares.get(login)


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def on(settings: Settings) -> Settings:
    d = settings.app.discovery.model_copy(update={"directory_urls": [CLIPPING], "twitch_game": GAME})
    app = settings.app.model_copy(
        update={"discovery": d, "crweb": settings.app.crweb.model_copy(update={"enabled": True})}
    )
    return Settings(app, settings.secrets, settings.env)


def pages(**over: Any) -> dict[str, str]:
    z = card("z", title="Streamer Z Clipping", category="Streamer", description=DESC, **over)
    other = card("o", title="Some podcast clipping", category="Podcasts", description="twitch.tv/podcaster")
    page1 = _page([card("y", title="Streamer Y Clipping", category="Streamer", description="twitch.tv/streamer_y"),
                   {"nextPageHref": "/c/discover/clipping?page=2"}])  # fmt: skip
    page2 = _page([z, other, {"nextPageHref": "$undefined"}])
    return {
        CLIPPING: page1,
        CLIPPING + "?page=2": page2,
        url("z"): detail_page("z", description=DESC),
        url("y"): detail_page("y", description="twitch.tv/streamer_y"),
    }


def test_directory_helpers() -> None:
    assert next_page_url(_page([card("a"), {"nextPageHref": "/c/discover/clipping?page=3"}])) == CLIPPING + "?page=3"
    assert next_page_url(_page([card("a"), {"nextPageHref": "$undefined"}])) is None
    assert next_page_url(_page([card("a"), {"nextPageHref": "https://whop.com/x"}])) is None
    assert twitch_logins("twitch.tv/A_b https://www.twitch.tv/videos/12 twitch.tv/a_b twitch.tv/ccc") == ["a_b", "ccc"]


def test_a_streamer_who_plays_the_game_is_checked_and_joined_only_the_game_parts(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    s = on(settings)
    helix = FakeHelix({"streamer_z": (0.38, 94), "streamer_y": (0.02, 90)})
    joined: list[str] = []

    def joiner(detail: Any, rules: Any, ext: Any) -> str:
        joined.append(detail.listing.url)
        return "joined"

    fake = FakeAnthropic(default=lambda _b: json_text(RULES))
    report = run_discovery(s, db, directory=FakeDirectory(pages()), claude=claude(fake, db, s), joiner=joiner,  # type: ignore[arg-type]
                           now=NOW, helix=helix)  # type: ignore[arg-type]  # fmt: skip
    assert report.listings == 3  # both pages read
    assert joined == [url("z")]
    assert "podcaster" not in helix.calls  # a podcast campaign is not a streamer category
    (z,) = [c for c in report.items if c.listing.url == url("z")]
    assert "streamer_z plays Grand Theft Auto VI (38% of 94 clips" in z.note
    with session_scope(db) as ss:
        y = ss.scalars(select(DiscoveredCampaignRow).where(DiscoveredCampaignRow.url == url("y"))).one()
        assert y.decision == "filtered"
        assert y.reason.startswith(NOT_PLAYING)
    # the next run within a day trusts the stored check; a day later it asks Twitch again
    helix.calls.clear()
    run_discovery(s, db, directory=FakeDirectory(pages()), claude=claude(fake, db, s), joiner=joiner,  # type: ignore[arg-type]
                  now=NOW + timedelta(hours=2), helix=helix, dry_run=True)  # type: ignore[arg-type]  # fmt: skip
    assert "streamer_y" not in helix.calls
    run_discovery(s, db, directory=FakeDirectory(pages()), claude=claude(fake, db, s), joiner=joiner,  # type: ignore[arg-type]
                  now=NOW + timedelta(hours=25), helix=helix, dry_run=True)  # type: ignore[arg-type]  # fmt: skip
    assert "streamer_y" in helix.calls


def test_without_twitch_credentials_nothing_is_guessed(settings: Settings, db: sessionmaker[Session]) -> None:
    s = on(settings)
    fake = FakeAnthropic(default=lambda _b: json_text(RULES))
    report = run_discovery(s, db, directory=FakeDirectory(pages()), claude=claude(fake, db, s), joiner=None, now=NOW,
                           helix=None, dry_run=True)  # fmt: skip
    assert report.by("would_join", "join_button") == []
    assert all("no Twitch credentials" in c.reasons[0] for c in report.by("filtered") if "Streamer" in c.listing.title)


def test_a_streamer_campaign_is_clipped_only_where_the_niche_game_was_live(settings: Settings) -> None:
    s = on(settings)
    lst = parse_directory(_page([card("z", title="Streamer Z Clipping", category="Streamer", description=DESC)]))[0]
    detail = parse_detail(detail_page("z", description=DESC), lst)
    raw = [ExtractedRule("twitch.tv/streamer_z", "footage_source", "twitch_vods", {"channels": ["streamer_z"]})]
    rules = judge_all(raw, _ctx(s, detail))
    camp = campaign_gen.build_campaign(detail, rules, settings=s)
    assert camp.twitch_game == GAME
    assert camp.stream_channels == ["streamer_z"]
    assert json.loads(camp.model_dump_json())["twitch_game"] == GAME


def _ctx(s: Settings, detail: Any) -> Any:
    from clipforge.discover.service import judge_context

    return judge_context(s, detail)


def test_names_in_titles() -> None:
    from clipforge.discover.directory import name_from_title

    assert name_from_title("$$2,500 Streamer Q Clipping Campaign") == "Streamer Q"
    assert name_from_title("Clip Some Name – $1.25 per 1K views") == "Some Name"
    assert name_from_title("Somename Twitch Clips") == "Somename"
    assert name_from_title("Brand x Somename | Clips") == "Brand"


class SearchHelix(FakeHelix):
    def __init__(self, shares: dict[str, tuple[float, int]], names: dict[str, str]) -> None:
        super().__init__(shares)
        self.names = names

    def search_login(self, name: str) -> str | None:
        return self.names.get(name)


def test_a_streamer_named_but_not_linked_is_found_by_exact_twitch_name(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    s = on(settings)
    desc = "Clip my Twitch streams. No engagement bait"
    p = {
        CLIPPING: _page([card("q", title="Streamer Q Clips", category="Streamer", description=desc)]),
        url("q"): detail_page("q", description=desc),
    }
    helix = SearchHelix({"streamer_q": (0.5, 40)}, {"Streamer Q": "streamer_q"})
    fake = FakeAnthropic(default=lambda _b: json_text(RULES))
    report = run_discovery(s, db, directory=FakeDirectory(p), claude=claude(fake, db, s), joiner=None, now=NOW,  # type: ignore[arg-type]
                           helix=helix, dry_run=True)  # type: ignore[arg-type]  # fmt: skip
    (q,) = report.items
    assert "streamer_q plays" in q.note
    helix.names = {}
    report = run_discovery(s, db, directory=FakeDirectory(p), claude=claude(fake, db, s), joiner=None, now=NOW,  # type: ignore[arg-type]
                           helix=helix, dry_run=True)  # type: ignore[arg-type]  # fmt: skip
    assert "no Twitch channel linked or named" in report.items[0].reasons[0]


def test_pools_are_checked_only_when_accepted(settings: Settings) -> None:
    from clipforge.discover.filter import screen_detail, screen_listing
    from clipforge.schemas import Platform

    ours = [Platform.TIKTOK, Platform.INSTAGRAM, Platform.YOUTUBE]
    pool = parse_directory(_page([card("p", type="pool", payoutSortRaw=0, budgetTotalRaw=None, budgetSpentRaw=None,
                                       availableBudgetRaw=7500.0)]))[0]  # fmt: skip
    assert pool.is_pool
    assert pool.budget_left_usd == 7500.0
    cfg = settings.app.discovery
    off = cfg.model_copy(update={"accept_pools": False})
    assert any("pool campaign" in r for r in screen_listing(pool, off, ours).reasons)
    on_ = cfg.model_copy(update={"accept_pools": True})
    assert screen_listing(pool, on_, ours).ok
    detail = parse_detail(detail_page("p", description="x", payouts=[("tiktok", 0, 0, 0)]), pool)
    assert screen_detail(detail, on_, ours, "stream_clipping").ok
    assert not screen_detail(detail, off, ours, "stream_clipping").ok
