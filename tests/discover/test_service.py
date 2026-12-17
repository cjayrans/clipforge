# ruff: noqa: E501  (rule fixtures read best one per line)
"""Discovery end to end (fake directory pages, fake Sonnet): dry run, live run with gaps and join buttons, the join
hook for contentrewards.com, re-checks, campaign JSON generation and registration (invariant 16)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import (
    CampaignRow,
    CostRow,
    DiscoveredCampaignRow,
    EventRow,
    RuleGapRow,
    make_session_factory,
    session_scope,
)
from clipforge.discover import campaign_gen
from clipforge.discover.directory import parse_detail, parse_directory
from clipforge.discover.service import judge_context, run_discovery
from clipforge.discover.verdict import ExtractedRule, judge_all
from clipforge.rank.claude_client import ClaudeClient
from clipforge.schemas import CampaignStatus, RuleVerdict
from tests.discover.pages import card, detail_page, directory, url
from tests.rank.anthropic_mock import FakeAnthropic, json_text

NOW = datetime(2026, 11, 28, 3, 40, tzinfo=UTC)
GOOD = (
    "Clip Streamer A's GTA 6 streams from twitch.tv/streamer_a. Only clips from the last 7 days. "
    "Every caption must include #StreamerA. No engagement bait."
)
BAD = "Clip Streamer B's GTA 6 streams from twitch.tv/streamer_b. Must use the official sound in every clip."


def extraction(
    rules: list[dict[str, Any]], kind: str = "stream_clipping", channels: list[str] | None = None
) -> dict[str, Any]:
    nulls = dict.fromkeys(
        (
            "texts",
            "platforms",
            "channels",
            "urls",
            "topics",
            "days",
            "min_s",
            "max_s",
            "minutes",
            "count",
            "percent",
            "text",
            "game",
        )
    )
    return {
        "campaign_kind": kind,
        "streamer_channels": channels or [],
        "summary": "Clip the streamer's GTA 6 streams.",
        "rules": [
            {"category": "other", "unclear": False, "why": "", "enhancement": "", **r, "params": {**nulls, **r.get("params", {})}}
            for r in rules
        ],
    }  # fmt: skip


GOOD_RULES = extraction(
    [
        {"text": "twitch.tv/streamer_a", "category": "footage_source", "capability": "twitch_vods", "params": {"channels": ["streamer_a"]}},
        {"text": "Only clips from the last 7 days", "category": "recency_window", "capability": "recency_days", "params": {"days": 7}},
        {"text": "Every caption must include #StreamerA", "category": "caption_tags", "capability": "caption_text", "params": {"texts": ["#StreamerA"]}},
        {"text": "No engagement bait", "category": "banned_content", "capability": "no_engagement_bait"},
    ],
    channels=["streamer_a"],
)  # fmt: skip
BAD_RULES = extraction(
    [
        {"text": "twitch.tv/streamer_b", "category": "footage_source", "capability": "twitch_vods", "params": {"channels": ["streamer_b"]}},
        {"text": "Must use the official sound in every clip", "category": "audio_requirements", "capability": "required_sound", "enhancement": "Mix a supplied sound under the clip audio"},
    ]
)  # fmt: skip


class FakeDirectory:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.fetched: list[str] = []

    def get(self, u: str) -> str:
        self.fetched.append(u)
        return self.pages[u]


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def pages() -> dict[str, str]:
    return {
        "https://contentrewards.com/c/discover/gtavi": directory(
            card("a", title="Streamer A GTA 6 Clipping"),
            card("b", title="Streamer B GTA 6 Clipping"),
            card("c", title="Some GTA 6 sound", payoutSortRaw=0.3),
        ),
        url("a"): detail_page("a", description=GOOD),
        url("b"): detail_page("b", description=BAD),
    }


def claude(fake: FakeAnthropic, db: sessionmaker[Session], settings: Settings) -> ClaudeClient:
    return ClaudeClient("sk-test", ledger=db, app=settings.app, http_client=fake.http_client(), backoff_s=0)


def answer_by_page(body: dict[str, Any]) -> Any:
    page = body["messages"][0]["content"]
    return json_text(GOOD_RULES if "streamer_a" in page else BAD_RULES)


def test_dry_run_checks_rules_and_writes_nothing(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    fake = FakeAnthropic(default=answer_by_page)
    report = run_discovery(
        settings, db, dry_run=True, directory=FakeDirectory(pages), claude=claude(fake, db, settings), now=NOW
    )  # type: ignore[arg-type]
    by = {c.listing.campaign_id: c for c in report.items}
    assert by["a"].decision == "would_join"
    assert all(r.verdict is RuleVerdict.SUPPORTED for r in by["a"].rules)
    assert by["b"].decision == "skipped"
    assert any("official sound" in r for r in by["b"].reasons)
    assert by["c"].decision == "filtered"
    md = report.markdown()
    assert "would join" in md
    assert "| unsupported | audio_requirements | required_sound |" in md
    with session_scope(db) as s:
        assert s.scalar(select(func.count()).select_from(DiscoveredCampaignRow)) == 0
        assert s.scalar(select(func.count()).select_from(RuleGapRow)) == 0
        assert s.scalar(select(func.count()).select_from(CampaignRow)) == 0
        # Sonnet spend is real and recorded: two extractions, an input and an output row each
        assert s.scalar(select(func.count()).select_from(CostRow)) == 4


def test_live_run_logs_gaps_and_defers_a_join_it_cannot_make_now(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    fake = FakeAnthropic(default=answer_by_page)
    run_discovery(settings, db, directory=FakeDirectory(pages), claude=claude(fake, db, settings), now=NOW)  # type: ignore[arg-type]
    with session_scope(db) as s:
        rows = {r.url: r for r in s.scalars(select(DiscoveredCampaignRow))}
        assert rows[url("a")].decision == "deferred"  # crweb is off in the example config: tried again next run
        assert rows[url("b")].decision == "skipped"
        gap = s.scalars(select(RuleGapRow)).one()
        assert (gap.stage, gap.category, gap.verdict) == ("pre_join", "audio_requirements", "unsupported")
        assert gap.enhancement == "Mix a supplied sound under the clip audio"
        assert gap.budget_remaining_usd == pytest.approx(4000.0)
        assert not s.scalars(select(EventRow).where(EventRow.to_state == "discovery")).all()  # nothing joined: no alert


def test_contentrewards_campaign_goes_to_the_joiner_when_automation_is_on(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    app = settings.app.model_copy(update={"crweb": settings.app.crweb.model_copy(update={"enabled": True})})
    on = Settings(app, settings.secrets, settings.env)
    joined: list[str] = []

    def joiner(detail: Any, rules: Any, ext: Any) -> str:
        joined.append(detail.listing.url)
        return "joined"

    fake = FakeAnthropic(default=answer_by_page)
    run_discovery(on, db, directory=FakeDirectory(pages), claude=claude(fake, db, on), joiner=joiner, now=NOW)  # type: ignore[arg-type]
    assert joined == [url("a")]


def test_joins_in_one_run_wait_a_random_few_minutes_between_them(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    """Invariant 15 (2026-12-06): no join count limit; a random gap from crweb.join_spacing_s between two joins."""
    app = settings.app.model_copy(update={"crweb": settings.app.crweb.model_copy(update={"enabled": True})})
    on = Settings(app, settings.secrets, settings.env)
    pages = dict(pages)
    pages["https://contentrewards.com/c/discover/gtavi"] = directory(
        card("a", title="Streamer A GTA 6 Clipping"), card("d", title="Streamer A GTA 6 Clipping, part 2")
    )
    pages[url("d")] = detail_page("d", description=GOOD)
    joined: list[str] = []
    slept: list[float] = []

    def joiner(detail: Any, rules: Any, ext: Any) -> str:
        joined.append(detail.listing.url)
        return "joined"

    fake = FakeAnthropic(default=answer_by_page)
    run_discovery(
        on, db, directory=FakeDirectory(pages), claude=claude(fake, db, on), joiner=joiner, now=NOW,  # type: ignore[arg-type]
        sleep=slept.append,
    )  # fmt: skip
    assert sorted(joined) == sorted([url("a"), url("d")])
    assert len(slept) == 1
    low, high = on.app.crweb.join_spacing_s
    assert low <= slept[0] <= high


def test_rule_checks_have_no_count_limit_but_stop_at_the_daily_spend_cap(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    d = settings.app.discovery.model_copy(update={"rules_cap_usd_per_day": 0.000001})
    on = Settings(settings.app.model_copy(update={"discovery": d}), settings.secrets, settings.env)
    fake = FakeAnthropic(default=answer_by_page)
    report = run_discovery(on, db, directory=FakeDirectory(pages), claude=claude(fake, db, on), now=NOW)  # type: ignore[arg-type]
    capped = [c for c in report.items if any("rule-check spend cap" in r for r in c.reasons)]
    assert len(capped) == 1  # the first check spent past the tiny cap; the second waits for tomorrow
    with session_scope(db) as s:
        assert s.scalar(select(func.count()).select_from(CostRow).where(CostRow.stage == "discovery_rules")) >= 1


def test_an_unchanged_skipped_page_is_not_extracted_again(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    fake = FakeAnthropic(default=answer_by_page)
    client = claude(fake, db, settings)
    run_discovery(settings, db, directory=FakeDirectory(pages), claude=client, now=NOW)  # type: ignore[arg-type]
    calls = len(fake.requests) if hasattr(fake, "requests") else None
    report = run_discovery(settings, db, directory=FakeDirectory(pages), claude=client, now=NOW)  # type: ignore[arg-type]
    b = next(c for c in report.items if c.listing.campaign_id == "b")
    assert "unchanged since the last check" in b.reasons[0]
    with session_scope(db) as s:
        assert s.scalar(select(func.count()).select_from(RuleGapRow)) == 1  # never double-counted
    del calls


def test_campaign_json_and_registration(settings: Settings, db: sessionmaker[Session], tmp_path: Any) -> None:
    lst = parse_directory(directory(card("a")))[0]
    d = parse_detail(detail_page("a", description=GOOD), lst)
    raw = [
        ExtractedRule("twitch.tv/streamer_a", "footage_source", "twitch_vods", {"channels": ["streamer_a"]}),
        ExtractedRule("Only clips from the last 7 days", "recency_window", "recency_days", {"days": 7}),
        ExtractedRule(
            "Every caption must include #StreamerA", "caption_tags", "caption_text", {"texts": ["#StreamerA"]}
        ),
    ]
    rules = judge_all(raw, judge_context(settings, d))
    camp = campaign_gen.build_campaign(d, rules, settings=settings)
    assert camp.allow_stream_download
    assert camp.auto_register_vods
    assert camp.stream_channels == ["streamer_a"]
    assert camp.recent_vod_days == 7
    assert camp.required_tags == ["#StreamerA"]
    assert camp.moment_profile == "gta6-streamer"
    assert camp.cpm_by_platform
    assert max(camp.cpm_by_platform.values()) == 1.0
    path = campaign_gen.write_campaign_json(camp, tmp_path)
    assert json.loads(path.read_text())["name"] == camp.name
    with session_scope(db) as s:
        row, status, _ = campaign_gen.register(s, settings, camp, page_text=d.page_text)
        assert status is CampaignStatus.ACTIVE
    # one rule we cannot support: registered PAUSED, never active
    lst_b = parse_directory(directory(card("b")))[0]
    sound = judge_all([ExtractedRule("Must use the official sound in every clip", "audio_requirements", "required_sound")],
                      judge_context(settings, parse_detail(detail_page("b", description=BAD), lst_b)))  # fmt: skip
    paused = campaign_gen.build_campaign(d, rules + sound, settings=settings).model_copy(update={"name": "Other"})
    with session_scope(db) as s:
        _, status, why = campaign_gen.register(s, settings, paused, page_text=d.page_text)
        assert status is CampaignStatus.PAUSED
        assert "compliance #16" in why


def test_a_campaign_registered_from_its_whop_link_is_known(settings: Settings, db: sessionmaker[Session]) -> None:
    """The directory lists a campaign under contentrewards.com; the operator registered it earlier from the Whop
    experience link with the same campaign UUID. It is never checked or joined again."""
    from tests.support.factories import Factory

    uuid = "5c01ecdb-a148-4489-ba26-5aadbbb5bf69"
    pages = {
        "https://contentrewards.com/c/discover/gtavi": directory(card(uuid, title="Streamer A GTA 6 Clipping")),
        url(uuid): detail_page(uuid, description=GOOD),
    }
    whop = f"https://whop.com/experiences/exp_x/campaigns/{uuid}"
    with session_scope(db) as s:
        Factory(s).campaign(name="Hand registered", url=whop, submission_url=whop)
    fake = FakeAnthropic(default=answer_by_page)
    report = run_discovery(
        settings, db, dry_run=True, directory=FakeDirectory(pages), claude=claude(fake, db, settings), now=NOW
    )  # type: ignore[arg-type]
    assert [c.decision for c in report.items] == ["known"]
    assert fake.requests == []


def test_first_real_run_regressions(settings: Settings, db: sessionmaker[Session]) -> None:
    """From the 2026-11-28 dry run: (1) a rule quoted from the page header the model reads (Platforms: ...) is on the
    page; (2) 'visible once you join' notices are not rules (checked after joining); (3) excluded campaign types are
    filtered by title before any Sonnet call."""
    pages = {
        "https://contentrewards.com/c/discover/gtavi": directory(
            card("a", title="Streamer A GTA 6 Clipping"), card("s", title="GTA 6 Sound Campaign")
        ),
        url("a"): detail_page(
            "a", description=GOOD, visible="<p>Creator requirements 1 requirement Visible once you join</p>"
        ),
    }
    rules = extraction(
        GOOD_RULES["rules"]
        + [
            {
                "text": "Platforms: instagram, tiktok, youtube",
                "category": "platforms",
                "capability": "platforms",
                "params": {"platforms": ["instagram", "tiktok", "youtube"]},
            },
            {
                "text": "1 requirement Visible once you join",
                "category": "account_requirements",
                "capability": "none",
                "unclear": True,
            },
        ],
        channels=["streamer_a"],
    )
    app = settings.app.model_copy(
        update={"discovery": settings.app.discovery.model_copy(update={"exclude_title_keywords": ["sound campaign"]})}
    )
    s2 = Settings(app, settings.secrets, settings.env)
    fake = FakeAnthropic(default=lambda _b: json_text(rules))
    report = run_discovery(s2, db, dry_run=True, directory=FakeDirectory(pages), claude=claude(fake, db, s2), now=NOW)  # type: ignore[arg-type]
    by = {c.listing.campaign_id: c for c in report.items}
    assert by["a"].decision == "would_join", by["a"].reasons
    assert all("Visible once you join" not in r.text for r in by["a"].rules)
    assert by["s"].decision == "filtered"
    assert len(fake.requests) == 1


def test_a_failed_join_is_recorded_and_never_retried(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    """Review B2: an exception from the joiner marks the campaign join_failed; the next night it is not joined again."""
    app = settings.app.model_copy(update={"crweb": settings.app.crweb.model_copy(update={"enabled": True})})
    on = Settings(app, settings.secrets, settings.env)
    calls: list[str] = []

    def joiner(detail: Any, rules: Any, ext: Any) -> str:
        calls.append(detail.listing.url)
        raise RuntimeError("Timeout 30000ms exceeded")

    fake = FakeAnthropic(default=answer_by_page)
    report = run_discovery(on, db, directory=FakeDirectory(pages), claude=claude(fake, db, on), joiner=joiner, now=NOW)  # type: ignore[arg-type]
    assert next(c for c in report.items if c.listing.campaign_id == "a").decision == "join_failed"
    run_discovery(on, db, directory=FakeDirectory(pages), claude=claude(fake, db, on), joiner=joiner, now=NOW)  # type: ignore[arg-type]
    assert calls == [url("a")]


def test_a_discovered_campaign_never_overwrites_another_with_the_same_title(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    """Review B5: same title, different campaign: it gets its own slug; the existing campaign is untouched."""
    from tests.support.factories import Factory

    lst = parse_directory(directory(card("a", title="Streamer A GTA 6 Clipping")))[0]
    d = parse_detail(detail_page("a", description=GOOD), lst)
    rules = judge_all([ExtractedRule("twitch.tv/streamer_a", "footage_source", "twitch_vods", {"channels": ["streamer_a"]})],
                      judge_context(settings, d))  # fmt: skip
    camp = campaign_gen.build_campaign(d, rules, settings=settings)
    with session_scope(db) as s:
        old = Factory(s).campaign(
            name=camp.name,
            url="https://whop.com/experiences/x/campaigns/other",
            stream_channels=["someone"],
            allow_stream_download=True,
        )
        old_id = old.id
    with session_scope(db) as s:
        row, _, _ = campaign_gen.register(s, settings, camp, page_text=d.page_text)
        assert row.id != old_id
        assert row.name.endswith("(a)")
        kept = s.get(CampaignRow, old_id)
        assert kept is not None
        assert kept.stream_channels == ["someone"]
        assert kept.url == "https://whop.com/experiences/x/campaigns/other"


DEFER = "Clip Streamer C's GTA 6 streams. Check Requirement Doc for more details. No engagement bait."
DEFER_RULES = extraction(
    [
        {
            "text": "Clip Streamer C's GTA 6 streams",
            "category": "footage_source",
            "capability": "twitch_vods",
            "unclear": True,
            "why": "no Twitch login on the page",
            "after_join": True,
        },
        {
            "text": "Check Requirement Doc for more details",
            "category": "other",
            "capability": "none",
            "unclear": True,
            "why": "points to a doc shown after joining",
            "after_join": True,
        },
        {"text": "No engagement bait", "category": "banned_content", "capability": "no_engagement_bait"},
    ]
)


def _defer_pages() -> dict[str, str]:
    return {
        "https://contentrewards.com/c/discover/gtavi": directory(card("c", title="Streamer C GTA 6 Clipping")),
        url("c"): detail_page("c", description=DEFER),
    }


def test_rules_shown_only_after_joining_do_not_block_the_join(settings: Settings, db: sessionmaker[Session]) -> None:
    fake = FakeAnthropic(default=lambda _b: json_text(DEFER_RULES))
    report = run_discovery(
        settings, db, directory=FakeDirectory(_defer_pages()), claude=claude(fake, db, settings), now=NOW
    )  # type: ignore[arg-type]
    c = report.items[0]
    assert c.decision == "deferred"
    assert c.reasons == []
    assert len(c.deferred) == 2
    assert "checked after joining" in report.markdown()
    with session_scope(db) as s:
        rows = s.scalars(select(RuleGapRow)).all()
        assert {(r.stage, r.verdict) for r in rows} == {("deferred", "unclear")}
        assert len(rows) == 2


def test_an_unsupported_rule_still_blocks_even_with_deferred_ones(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    rules = extraction(
        DEFER_RULES["rules"]
        + [{"text": "No engagement bait", "category": "audio_requirements", "capability": "required_sound"}]
    )
    fake = FakeAnthropic(default=lambda _b: json_text(rules))
    report = run_discovery(
        settings, db, directory=FakeDirectory(_defer_pages()), claude=claude(fake, db, settings), now=NOW
    )  # type: ignore[arg-type]
    c = report.items[0]
    assert c.decision == "skipped"
    assert c.deferred == []
    with session_scope(db) as s:
        assert {r.stage for r in s.scalars(select(RuleGapRow))} == {"pre_join"}


def _b_page(visible: str, description: str = BAD, rate: int = 100) -> str:
    payouts = [("tiktok", rate, 100, 10000), ("instagram", 100, 100, 10000), ("youtube", 50, 100, 10000)]
    return detail_page("b", description=description, visible=visible, payouts=payouts)


def test_rules_hash_ignores_live_counters_but_not_rules_or_rates() -> None:
    """2026-12-12: live counters on the page (paid, creators, views) changed every run, so every campaign's rules were
    read again every 2 hours and the Anthropic credit ran out."""
    lst = parse_directory(directory(card("b")))[0]

    def rules_hash(page: str) -> str:
        return parse_detail(page, lst).rules_hash

    before = _b_page("<span>20 creators</span><span>$1,000.50 paid</span><span>3h ago</span>")
    after = _b_page("<span>1,234 creators</span><span>$3,210 paid</span><span>12m ago</span>")
    assert parse_detail(before, lst).page_hash != parse_detail(after, lst).page_hash
    assert rules_hash(before) == rules_hash(after)
    assert rules_hash(_b_page("", description=BAD + " No reuploads.")) != rules_hash(_b_page(""))
    assert rules_hash(_b_page("", rate=200)) != rules_hash(_b_page(""))  # a pay change is read again
    # 2026-12-17: time phrases without a digit changed between runs too
    for a, b in (("an hour ago", "2 hours ago"), ("a day ago", "yesterday"), ("just now", "5 minutes ago")):
        assert rules_hash(_b_page(f"<span>Launched {a}</span>")) == rules_hash(_b_page(f"<span>Launched {b}</span>"))


def test_music_and_sound_categories_are_screened_for_free() -> None:
    """2026-12-17: 15 of the 19 campaigns read with Sonnet every 2 hours (~$2 a day) were song or sound promotions in
    the directory's Music / Sound Campaign categories, which are never stream clipping."""
    from dataclasses import replace

    from clipforge.config import DiscoveryConfig
    from clipforge.discover.filter import screen_listing
    from clipforge.schemas import Platform

    lst = parse_directory(directory(card("b")))[0]
    cfg = DiscoveryConfig()
    assert not any("never stream clipping" in r for r in screen_listing(lst, cfg, [Platform.TIKTOK]).reasons)
    for category in ("Music", "sound campaign"):
        screen = screen_listing(replace(lst, category=category), cfg, [Platform.TIKTOK])
        assert not screen.ok
        assert any("never stream clipping" in r for r in screen.reasons)


def test_a_page_whose_live_counters_changed_is_not_extracted_again(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    fake = FakeAnthropic(default=answer_by_page)
    client = claude(fake, db, settings)
    pages = dict(pages)
    pages[url("b")] = _b_page("<span>20 creators</span><span>$1,000 paid</span>")
    run_discovery(settings, db, directory=FakeDirectory(pages), claude=client, now=NOW)  # type: ignore[arg-type]
    pages[url("b")] = _b_page("<span>31 creators</span><span>$1,480 paid</span>")
    before = len(fake.requests)
    report = run_discovery(settings, db, directory=FakeDirectory(pages), claude=client, now=NOW)  # type: ignore[arg-type]
    b = next(c for c in report.items if c.listing.campaign_id == "b")
    assert "unchanged since the last check" in b.reasons[0]
    asked = [r["messages"][0]["content"] for r in fake.requests[before:]]
    assert not any("streamer_b" in page or "official sound" in page for page in asked)


def test_out_of_credit_stops_discovery_with_one_alert_and_no_job_failure(
    settings: Settings, db: sessionmaker[Session], pages: dict[str, str]
) -> None:
    from tests.rank.anthropic_mock import error

    no_credit = "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing."
    fake = FakeAnthropic(default=lambda _body: error(400, "invalid_request_error", no_credit))
    report = run_discovery(settings, db, directory=FakeDirectory(pages), claude=claude(fake, db, settings), now=NOW)  # type: ignore[arg-type]
    assert len(fake.requests) == 1  # the rest of the campaigns wait for tomorrow
    assert any("out of credit" in e for e in report.errors)
    with session_scope(db) as s:
        kinds = [e.to_state for e in s.scalars(select(EventRow).where(EventRow.entity == "alert"))]
        assert kinds == ["anthropic_no_credit"]


def test_another_game_or_kick_footage_is_skipped_and_never_joined(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    """2026-12-12: a Fortnite co-stream campaign (its streamers also play GTA 6) reached the joiner, and a campaign
    whose footage is live on Kick was queued to join because the model marked that rule unclear (after joining)."""
    app = settings.app.model_copy(update={"crweb": settings.app.crweb.model_copy(update={"enabled": True})})
    on = Settings(app, settings.secrets, settings.env)
    fortnite = "Content must be sourced from Streamer A or Streamer B's new Fortnite Chapter co-stream on Dec 7th."
    kick = "We're following Streamer C's first GTA VI playthrough live on Kick."
    pages = {
        "https://contentrewards.com/c/discover/gtavi": directory(card("x"), card("y")),
        url("x"): detail_page("x", description=fortnite),
        url("y"): detail_page("y", description=kick),
    }
    answers = {
        "Fortnite": extraction([{"text": fortnite, "category": "footage_source", "capability": "twitch_vods",
                                 "params": {"channels": ["streamer_a"], "game": "Fortnite"}}]),
        "Kick": extraction([{"text": kick, "category": "footage_source", "capability": "other_platform_footage",
                             "unclear": True, "after_join": True, "why": "details hidden until joining"}]),
    }  # fmt: skip

    def answer(body: dict[str, Any]) -> Any:
        page = body["messages"][0]["content"]
        return json_text(answers["Fortnite" if "Fortnite" in page else "Kick"])

    joined: list[str] = []
    fake = FakeAnthropic(default=answer)
    report = run_discovery(on, db, directory=FakeDirectory(pages), claude=claude(fake, db, on),  # type: ignore[arg-type]
                           joiner=lambda d, r, e: joined.append(d.listing.url) or "joined", now=NOW,
                           sleep=lambda _s: None)  # fmt: skip
    assert joined == []
    by = {c.listing.campaign_id: c for c in report.items}
    assert by["x"].decision == "skipped"
    assert any("must show Fortnite" in x or "one dated stream" in x for x in by["x"].reasons)  # either rule blocks
    assert by["y"].decision == "skipped"
    assert any("never download from" in reason for reason in by["y"].reasons)
