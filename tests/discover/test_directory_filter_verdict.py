# ruff: noqa: E501  (rule fixtures read best one per line)
"""Directory and campaign page parsing (synthetic pages), the screen, and the code-side rule verdicts."""

from __future__ import annotations

from dataclasses import replace

import pytest

from clipforge.config import AccountFacts, DiscoveryConfig
from clipforge.discover.directory import DirectoryError, parse_detail, parse_directory
from clipforge.discover.filter import best_rate, screen_detail, screen_listing
from clipforge.discover.verdict import ExtractedRule, JudgeContext, judge, quote_found
from clipforge.schemas import Platform, RuleVerdict
from tests.discover.pages import card, detail_page, directory, url

OURS = [Platform.TIKTOK, Platform.INSTAGRAM, Platform.YOUTUBE]
CFG = DiscoveryConfig(enabled=True, niche_keywords=["gta 6", "gta vi"], min_rate_per_1k=0.75, min_budget_left_usd=500)
PAGE = (
    "Clip Streamer A's GTA 6 streams from twitch.tv/streamer_a. Only clips from the last 7 days. "
    "Every caption must include #StreamerA. Clips 15-60 seconds. No spoilers. Accounts need 40% US audience. "
    "Must use the official sound. Keep posts up for 30 days."
)


def test_directory_cards_parse_and_bad_pages_raise() -> None:
    listings = parse_directory(directory(card("a"), card("b", payoutSortRaw=0.5)))
    assert [lst.campaign_id for lst in listings] == ["a", "b"]
    a = listings[0]
    assert a.url == url("a")
    assert a.hosted_on == "contentrewards"
    assert a.budget_left_pct == pytest.approx(80.0)
    with pytest.raises(DirectoryError):
        parse_directory("<html>no data</html>")


def test_detail_page_merges_both_campaign_objects() -> None:
    lst = parse_directory(directory(card("a")))[0]
    d = parse_detail(detail_page("a", description=PAGE), lst)
    assert d.accepting
    assert d.content_types == ["clipping"]
    assert [(p.platform, p.rate_per_1k, p.max_payout_usd) for p in d.payouts][0] == ("tiktok", 1.0, 100.0)
    assert (d.hidden_requirements, d.hidden_references) == (1, 2)
    assert "twitch.tv/streamer_a" in d.page_text
    assert best_rate(d, OURS) == 1.0


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"title": "Cooking show clips", "description": "food", "category": "Food"}, "not the niche"),
        ({"payoutSortRaw": 0.5}, "rate"),
        ({"budgetSpentRaw": 4600.0}, "budget left $400 < $500"),
        ({"platforms": ["facebook"]}, "none of our platforms"),
        ({"requiresApplication": True}, "application"),
        ({"type": "bounty"}, "per-view"),
    ],
)
def test_screen_listing_thresholds(over: dict[str, object], reason: str) -> None:
    lst = parse_directory(directory(card("a", **over)))[0]
    s = screen_listing(lst, CFG, OURS)
    assert not s.ok
    assert any(reason in r for r in s.reasons)


def test_screen_detail_needs_stream_clipping_accepting_and_rate() -> None:
    lst = parse_directory(directory(card("a")))[0]
    good = parse_detail(detail_page("a", description=PAGE), lst)
    assert screen_detail(good, CFG, OURS, "stream_clipping").ok
    assert not screen_detail(good, CFG, OURS, "sound").ok
    closed = parse_detail(detail_page("a", description=PAGE, status="paused"), lst)
    assert "not accepting" in screen_detail(closed, CFG, OURS, "stream_clipping").reasons[0]
    cheap = parse_detail(detail_page("a", description=PAGE, payouts=[("tiktok", 50, 100, 1000)]), lst)
    assert not screen_detail(cheap, CFG, OURS, "stream_clipping").ok


CTX = JudgeContext(page_text=PAGE, our_platforms=OURS, facts=AccountFacts())


def rule(text: str, cap: str | None, category: str = "other", **params: object) -> ExtractedRule:
    return ExtractedRule(text=text, category=category, capability=cap, params=dict(params))


@pytest.mark.parametrize(
    ("r", "verdict"),
    [
        (rule("twitch.tv/streamer_a", "twitch_vods", "footage_source", channels=["streamer_a"]), RuleVerdict.SUPPORTED),
        (rule("Only clips from the last 7 days", "recency_days", "recency_window", days=7), RuleVerdict.SUPPORTED),
        (rule("Every caption must include #StreamerA", "caption_text", "caption_tags", texts=["#StreamerA"]), RuleVerdict.SUPPORTED),
        (rule("Clips 15-60 seconds", "clip_length", "clip_length", min_s=15, max_s=60), RuleVerdict.SUPPORTED),
        (rule("No spoilers", "banned_topics", "banned_content", topics=["spoilers"]), RuleVerdict.SUPPORTED),
        (rule("Keep posts up for 30 days", "never_delete_posts", "posting_limits", days=30), RuleVerdict.SUPPORTED),
        (rule("Must use the official sound", "required_sound", "audio_requirements"), RuleVerdict.UNSUPPORTED),
        (rule("Accounts need 40% US audience", "audience_tier1_min", "account_requirements", percent=40), RuleVerdict.SUPPORTED),
        (rule("Clips must be at least two minutes", "clip_length", "clip_length", min_s=120), RuleVerdict.UNCLEAR),
        (rule("twitch.tv/streamer_a", "twitch_vods", "footage_source", channels=["Not A Login!"]), RuleVerdict.UNCLEAR),
        (rule("No spoilers", "banned_topics", "banned_content", topics=["politics"]), RuleVerdict.UNSUPPORTED),
        (rule("No spoilers", None, "banned_content"), RuleVerdict.UNSUPPORTED),
    ],
)  # fmt: skip
def test_verdicts_are_decided_in_code(r: ExtractedRule, verdict: RuleVerdict) -> None:
    got = judge(r, CTX)
    assert got.verdict is verdict, got.why
    if verdict is not RuleVerdict.SUPPORTED:
        assert got.why
        assert got.enhancement


def test_invented_quote_is_unclear_and_model_unclear_is_unclear() -> None:
    made_up = judge(rule("You must post 5 clips a day", "max_posts_per_day", count=5), CTX)
    assert made_up.verdict is RuleVerdict.UNCLEAR
    assert "not on the campaign page" in made_up.why
    unsure = ExtractedRule(text="No spoilers", category="banned_content", capability="banned_topics",
                           params={"topics": ["spoilers"]}, unclear=True, why="refers to a doc")  # fmt: skip
    assert judge(unsure, CTX).verdict is RuleVerdict.UNCLEAR


def test_account_facts_decide_audience_rules() -> None:
    r = rule("Accounts need 40% US audience", "audience_tier1_min", "account_requirements", percent=40)
    ok = JudgeContext(page_text=PAGE, our_platforms=OURS, facts=AccountFacts(tier1_audience_pct=55))
    low = JudgeContext(page_text=PAGE, our_platforms=OURS, facts=AccountFacts(tier1_audience_pct=30))
    assert judge(r, ok).verdict is RuleVerdict.SUPPORTED
    assert judge(r, low).verdict is RuleVerdict.UNSUPPORTED


def test_quotes_match_ignoring_case_spacing_and_ellipsis() -> None:
    assert quote_found("CLIP streamer a's  gta 6 streams", PAGE)
    assert quote_found("Only clips ... last 7 days", PAGE)
    assert not quote_found("Only clips from the last 14 days", PAGE)


def test_verdicts_never_guess_and_policy_quotes_must_fit() -> None:
    """Review S1/S2: no invented recency or length; a policy capability needs a quote that reads like it."""
    page = PAGE + " Use the trending sound. Make it funny. Recent streams only. Keep it short."
    ctx = JudgeContext(page_text=page, our_platforms=OURS, facts=AccountFacts())
    assert judge(rule("Recent streams only", "recency_days", "recency_window"), ctx).verdict is RuleVerdict.UNCLEAR
    assert judge(rule("Keep it short", "clip_length", "clip_length"), ctx).verdict is RuleVerdict.UNCLEAR
    assert (
        judge(ExtractedRule("Use the trending sound", "other", "copy_style", {"text": "trending sound"}), ctx).verdict
        is RuleVerdict.UNCLEAR
    )
    assert (
        judge(ExtractedRule("Make it funny", "other", "copy_style", {"text": "funny"}), ctx).verdict
        is RuleVerdict.SUPPORTED
    )
    assert judge(rule("Make it funny", "never_delete_posts"), ctx).verdict is RuleVerdict.UNCLEAR


AFTER = (
    "Clip Streamer C's GTA 6 streams. Check the requirement doc for more details. Use the official sound. "
    "Accounts need 1000 followers."
)


def test_only_after_join_unclear_rules_are_deferred() -> None:
    ctx = JudgeContext(page_text=AFTER + " " + PAGE, our_platforms=OURS, facts=AccountFacts())
    no_login = judge(rule("Clip Streamer C's GTA 6 streams", "twitch_vods", "footage_source"), ctx)
    assert no_login.verdict is RuleVerdict.UNCLEAR
    assert no_login.deferred
    doc = ExtractedRule(
        "Check the requirement doc for more details", "other", None, unclear=True, why="a doc we cannot see"
    )
    assert judge(doc, ctx).deferred
    flagged = ExtractedRule("Clip Streamer C's GTA 6 streams", "other", None, unclear=True, why="?", after_join=True)
    assert judge(flagged, ctx).deferred
    # never deferred: unsupported, invented quotes, ambiguous rules
    assert not judge(rule("Use the official sound", "required_sound", "audio_requirements"), ctx).deferred
    assert not judge(rule("Check the requirement doc, then post daily", "twitch_vods", channels=[]), ctx).deferred
    # an unknown tier-1 share is assumed met (Carson, 2026-12-04): never asked
    tier1 = judge(rule("Accounts need 40% US audience", "audience_tier1_min", "account_requirements", percent=40), ctx)
    assert tier1.verdict is RuleVerdict.SUPPORTED
    assert "assumed met" in tier1.why
    facts = judge(rule("Accounts need 1000 followers", "followers_min", "account_requirements", count=1000), ctx)
    assert facts.verdict is RuleVerdict.SUPPORTED  # an unknown follower count is assumed met too (never asked)
    assert "assumed met" in facts.why
    vague = ExtractedRule("Use the official sound", "other", None, unclear=True, why="which sound?")
    assert not judge(vague, ctx).deferred


def test_quotes_match_through_html_entities() -> None:
    """2026-12-08: a page with "Streamer&#x27;s" and a quote with the double-escaped "&amp;#x27;" are the same text."""
    from clipforge.discover.verdict import quote_found

    page = "Get paid to clip content from Streamer&#x27;s social media platforms!"
    assert quote_found("Get paid to clip content from Streamer&amp;#x27;s social media platforms!", page)
    assert quote_found("Get paid to clip content from Streamer's social media platforms!", page)
    assert not quote_found("Get paid to clip content from Other's platforms", page)


def test_negative_portrayal_topics_are_covered_by_the_profile_skip_rule() -> None:
    """2026-12-08: "cannot portray the creator in a negative light", "no hate farming" are enforced by the
    `negative_portrayal` skip rule (Gemini rejects such moments) and the copy prompt."""
    from clipforge.config import AccountFacts
    from clipforge.discover.verdict import ExtractedRule, JudgeContext, judge_all

    page = "Videos cannot portray the creator in a negative light. No hate farming. No spoilers about aliens."
    raw = [
        ExtractedRule("Videos cannot portray the creator in a negative light.", "banned_content", "banned_topics",
                      {"topics": ["negative portrayal of the creator"]}),
        ExtractedRule("No hate farming.", "banned_content", "banned_topics", {"topics": ["hate farming"]}),
        ExtractedRule("No spoilers about aliens.", "banned_content", "banned_topics", {"topics": ["aliens"]}),
    ]  # fmt: skip
    base = JudgeContext(page_text=page, our_platforms=[], facts=AccountFacts())
    with_rule = JudgeContext(page_text=page, our_platforms=[], facts=AccountFacts(),
                             skip_rules=frozenset({"negative_portrayal"}))  # fmt: skip
    assert [r.verdict.value for r in judge_all(raw, base)] == ["unsupported", "unsupported", "unsupported"]
    assert [r.verdict.value for r in judge_all(raw, with_rule)] == ["supported", "supported", "unsupported"]


def test_the_discovery_profile_has_the_negative_portrayal_skip_rule() -> None:
    from clipforge.rank.profile import load_profile

    assert "negative_portrayal" in {r.id for r in load_profile("gta6-streamer").skip_rules}


def test_focus_niche_and_never_produced_topics_are_supported() -> None:
    """2026-12-08 (catalogue v5): "must feature the creator as the primary focus" (stacked layout), "audience may not
    be in a vastly different niche" (one-niche account), and banned thumbnails / non-English captions (never made)."""
    from clipforge.config import AccountFacts
    from clipforge.discover import campaign_gen
    from clipforge.discover.verdict import ExtractedRule, JudgeContext, judge_all

    page = ("Submitted videos must feature the creator as the primary focus of the video. Accounts usual audience may "
            "not be in a vastly different niche. No Japanese captions, repetitive thumbnails.")  # fmt: skip
    raw = [
        ExtractedRule("Submitted videos must feature the creator as the primary focus of the video.", "other",
                      "streamer_focus", {}),
        ExtractedRule("Accounts usual audience may not be in a vastly different niche.", "account_requirements",
                      "same_niche_audience", {}),
        ExtractedRule("No Japanese captions, repetitive thumbnails.", "banned_content", "banned_topics",
                      {"topics": ["japanese captions", "repetitive thumbnails"]}),
    ]  # fmt: skip
    rules = judge_all(raw, JudgeContext(page_text=page, our_platforms=[], facts=AccountFacts()))
    assert [r.verdict.value for r in rules] == ["supported", "supported", "supported"]
    assert campaign_gen.layout_for(rules) == "stacked"


def test_connected_socials_is_a_one_time_account_fact() -> None:
    from clipforge.config import AccountFacts
    from clipforge.discover.verdict import ExtractedRule, JudgeContext, judge_all

    page = "Before you can be paid, you need to verify your account by connecting your socials."
    raw = [ExtractedRule(page, "account_requirements", "connected_socials", {})]

    def verdict(v: bool | None) -> str:
        facts = AccountFacts(socials_connected=v)
        return judge_all(raw, JudgeContext(page_text=page, our_platforms=[], facts=facts))[0].verdict.value

    assert (verdict(True), verdict(False), verdict(None)) == ("supported", "unsupported", "supported")


def test_never_produced_wording_is_supported_however_it_was_mapped() -> None:
    from clipforge.config import AccountFacts
    from clipforge.discover.verdict import ExtractedRule, JudgeContext, judge_all

    page = "Repetitive/Non Content Matching Thumbnails. You must use a custom thumbnail."
    raw = [
        ExtractedRule("Repetitive/Non Content Matching Thumbnails", "banned_content", None, {}),
        ExtractedRule("You must use a custom thumbnail.", "other", None, {}),
    ]
    rules = judge_all(raw, JudgeContext(page_text=page, our_platforms=[], facts=AccountFacts()))
    assert [r.verdict.value for r in rules] == ["supported", "unsupported"]


def test_a_shortened_doc_link_counts_as_read_when_the_full_one_was() -> None:
    from clipforge.discover.docs import doc_links
    from clipforge.discover.verdict import _doc_was_read, doc_key

    full = "https://docs.google.com/document/d/1E6aKQtlztz8aHXfP8B0ohk91ZBcok0DsQz5GLCE9mwM/edit?tab=t.0"
    short = "https://docs.google.com/document/d/1E6aKQtlztz8aHXfP8B0ohk9…"
    assert doc_links(f"see {short} and {full}") == [full]
    read = frozenset({doc_key(full)})
    assert _doc_was_read(short, read)
    assert _doc_was_read(full, read)
    assert not _doc_was_read("https://docs.google.com/document/d/zzzzzzzzzzzz/edit", read)


NICHE = ("Grand Theft Auto VI", "gta 6", "gta vi", "gtavi", "gta6", "grand theft auto")
GAME_PAGE = (
    "Content must be sourced from Streamer A or Streamer B's new Fortnite Chapter co-stream on Dec 7th. "
    "Clip his GTA 6 playthrough on twitch.tv/streamer_a. We're following Streamer C's first GTA VI playthrough live "
    "on Kick. Clip his streams from youtube.com/@streamer_c. Clip the streams on Twitch and YouTube."
)
GAME_CTX = JudgeContext(page_text=GAME_PAGE, our_platforms=OURS, facts=AccountFacts(), niche_games=NICHE)


@pytest.mark.parametrize(
    ("r", "verdict"),
    [
        # 2026-12-12: a Fortnite co-stream campaign of streamers who also play GTA 6 was queued to join
        (rule("Content must be sourced from Streamer A or Streamer B's new Fortnite Chapter co-stream on Dec 7th.",
              "twitch_vods", "footage_source", channels=["streamer_a"], game="Fortnite"), RuleVerdict.UNSUPPORTED),
        (rule("Clip his GTA 6 playthrough on twitch.tv/streamer_a.", "twitch_vods", "footage_source",
              channels=["streamer_a"], game="GTA 6"), RuleVerdict.SUPPORTED),
        (rule("Clip his GTA 6 playthrough on twitch.tv/streamer_a.", "twitch_vods", "footage_source",
              channels=["streamer_a"], game="Grand Theft Auto V"), RuleVerdict.UNSUPPORTED),
        (rule("Clip his GTA 6 playthrough on twitch.tv/streamer_a.", "twitch_vods", "footage_source",
              channels=["streamer_a"]), RuleVerdict.SUPPORTED),  # no game named: as before
        # 2026-12-12: "live on Kick" came back unclear (details after joining) and the campaign was queued to join
        (replace(rule("We're following Streamer C's first GTA VI playthrough live on Kick.", "other_platform_footage",
                      "footage_source"), unclear=True, after_join=True), RuleVerdict.UNSUPPORTED),
        (replace(rule("We're following Streamer C's first GTA VI playthrough live on Kick.", None, "footage_source"),
                 unclear=True, after_join=True), RuleVerdict.UNSUPPORTED),
        (rule("Clip his streams from youtube.com/@streamer_c.", "twitch_vods", "footage_source",
              channels=["streamer_c"]), RuleVerdict.UNSUPPORTED),
        (rule("Clip the streams on Twitch and YouTube.", "twitch_vods", "footage_source", channels=["streamer_c"]),
         RuleVerdict.SUPPORTED),  # Twitch named too: we use the Twitch part
    ],
)  # fmt: skip
def test_footage_of_another_game_or_platform_is_never_supported(r: ExtractedRule, verdict: RuleVerdict) -> None:
    out = judge(r, GAME_CTX)
    assert out.verdict is verdict, out.why
    assert not (verdict is RuleVerdict.UNSUPPORTED and out.deferred)  # blocks before joining, never after


@pytest.mark.parametrize(
    ("over", "blocked"),
    [
        ({"title": "Streamer C × GTA VI × 1WIN"}, True),  # sponsor from config
        ({"description": "Clip his GTA 6 streams. Sponsored by an online casino."}, True),
        ({"description": "Clip his GTA 6 sports betting streams."}, True),
        ({"description": "Clip his GTA 6 casino heist streams."}, False),  # a GTA mission, not a sponsor
        ({"title": "Streamer C GTA 6 1winning moments"}, False),  # whole words only
    ],
)
def test_gambling_sponsored_campaigns_are_screened_out(over: dict[str, object], blocked: bool) -> None:
    """docs/CAMPAIGNS.md screening rule 9: never gambling-sponsored (2026-12-12: a 1WIN campaign was queued)."""
    cfg = CFG.model_copy(update={"gambling_keywords": ["1win"]})
    lst = parse_directory(directory(card("a", **over)))[0]
    reasons = screen_listing(lst, cfg, OURS).reasons
    assert any("gambling" in x for x in reasons) is blocked, reasons
    detail = parse_detail(detail_page("a", description=str(over.get("description", PAGE))), lst)
    assert any("gambling" in x for x in screen_detail(detail, cfg, OURS, "stream_clipping").reasons) is blocked


DATED_PAGE = (
    "Content must be sourced from Streamer A or Streamer B's streams on November 29th. "
    "Only footage from 10/20/26 to campaign end. Content must only be sourced from twitch.tv/streamer_a."
)
DATED_CTX = JudgeContext(page_text=DATED_PAGE, our_platforms=OURS, facts=AccountFacts(), niche_games=NICHE)


@pytest.mark.parametrize(
    ("r", "verdict"),
    [
        # 2026-12-12: an active campaign wanted only one past stream; the pipeline clipped later streams for it
        (rule("Content must be sourced from Streamer A or Streamer B's streams on November 29th.", "twitch_vods",
              "footage_source", channels=["streamer_a"]), RuleVerdict.UNSUPPORTED),
        (ExtractedRule("Content must be sourced from Streamer A or Streamer B's streams on November 29th.",
                       "recency_window", "recency_days", {"text": "2026-11-29"}), RuleVerdict.UNSUPPORTED),
        (replace(rule("Content must be sourced from Streamer A or Streamer B's streams on November 29th.",
                      "twitch_vods", "footage_source"), unclear=True, after_join=True), RuleVerdict.UNSUPPORTED),
        (ExtractedRule("Only footage from 10/20/26 to campaign end", "recency_window", "recency_days",
                       {"text": "2026-10-20"}), RuleVerdict.SUPPORTED),  # a start date, not one stream
        (rule("Content must only be sourced from twitch.tv/streamer_a.", "twitch_vods", "footage_source",
              channels=["streamer_a"]), RuleVerdict.SUPPORTED),
    ],
)  # fmt: skip
def test_footage_from_one_dated_stream_is_not_supported(r: ExtractedRule, verdict: RuleVerdict) -> None:
    out = judge(r, DATED_CTX)
    assert out.verdict is verdict, out.why
    assert not (verdict is RuleVerdict.UNSUPPORTED and out.deferred)
