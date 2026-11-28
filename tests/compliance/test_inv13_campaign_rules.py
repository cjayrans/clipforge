"""Invariant 13: before Telegram approval (QA) and again before publishing, every clip is checked against its
campaign's rules; nothing is clipped or published for a paused campaign."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from clipforge import compliance
from clipforge.qa.checks import campaign_rules_check
from clipforge.schemas import CampaignRule, CampaignStatus, Platform, RuleCategory, RuleVerdict
from tests.compliance._helpers import campaign, manifest

GOOD = {Platform.TIKTOK: "#ad wild moment #StreamerA", Platform.INSTAGRAM: "#ad wild moment #StreamerA"}


def problems(**kw: object) -> list[str]:
    camp = campaign(required_tags=["#StreamerA"], min_clip_s=15, max_clip_s=40, **kw.pop("camp", {}))  # type: ignore[arg-type]
    args: dict[str, object] = {"status": CampaignStatus.ACTIVE, "duration_s": 30.0, "captions": GOOD}
    args.update(kw)
    return compliance.campaign_rule_problems(camp, **args)  # type: ignore[arg-type]


def test_a_compliant_clip_passes() -> None:
    assert problems() == []


def test_paused_campaigns_never_get_clips() -> None:
    assert any("paused" in p for p in problems(status=CampaignStatus.PAUSED))


def test_length_tags_ad_and_platform() -> None:
    assert any("at least 15s" in p for p in problems(duration_s=12.0))
    assert any("at most 40s" in p for p in problems(duration_s=44.0))
    assert any("missing the required text" in p for p in problems(captions={Platform.TIKTOK: "#ad no tag"}))
    assert any("does not start with #ad" in p for p in problems(captions={Platform.TIKTOK: "#adventure #StreamerA"}))
    assert any("not a platform" in p for p in problems(captions={Platform.X: "#ad #StreamerA"}))


def test_overlay_must_be_on_the_clip_for_its_whole_length() -> None:
    overlay = {
        "path": "campaigns/assets/x/o.png",
        "position": {"x_pct": 50, "y_pct": 30},
        "scale": 0.5,
        "full_duration": True,
    }
    assert any("overlay is not on the clip" in p for p in problems(camp={"overlay": overlay}, manifest=manifest()))


def test_recency_window() -> None:
    now = datetime(2026, 11, 28, tzinfo=UTC)
    old = problems(
        camp={"recent_vod_days": 7, "allow_stream_download": True}, source_recorded_at=now - timedelta(days=9), now=now
    )
    assert any("9 days old" in p for p in old)


def test_an_unsupported_rule_blocks_every_clip() -> None:
    bad = CampaignRule(text="x", category=RuleCategory.OTHER, verdict=RuleVerdict.UNCLEAR)
    assert any("not supported" in p for p in problems(camp={"rules": [bad]}))


def test_qa_runs_it_before_approval() -> None:
    camp = campaign(min_clip_s=40)
    check = campaign_rules_check(camp, manifest(), 30.0, GOOD, [Platform.TIKTOK])
    assert check.name == "campaign_rules"
    assert not check.passed


def test_unknown_recording_time_blocks_a_discovered_recent_only_campaign() -> None:
    rule = CampaignRule(text="Only recent streams", category=RuleCategory.RECENCY_WINDOW, verdict=RuleVerdict.SUPPORTED)
    found = problems(camp={"recent_vod_days": 7, "allow_stream_download": True, "rules": [rule]})
    assert any("recording time is unknown" in p for p in found)
    # a hand-registered campaign (no rules read by discovery) keeps the operator's check at registration
    assert problems(camp={"recent_vod_days": 7, "allow_stream_download": True}) == []
