"""The rule-gap report and the weekly digest: grouped by category, campaigns blocked, money left on the table, average
rate, examples and the suggested enhancement, sorted by money; re-sightings never double count."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.discover import gaps
from clipforge.schemas import CampaignRule, RuleCategory, RuleVerdict
from clipforge.track.gaps_report import gap_groups, parse_since, render_digest, render_markdown, weekly_gap_report

NOW = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)  # Sunday 09:00 ET


def r(text: str, cat: RuleCategory, verdict: RuleVerdict = RuleVerdict.UNSUPPORTED, enh: str = "") -> CampaignRule:
    return CampaignRule(text=text, category=cat, verdict=verdict, why="x", enhancement=enh or f"support {cat.value}")


def seed(session: Session) -> None:
    sound = r("Use the official sound", RuleCategory.AUDIO_REQUIREMENTS, enh="Mix a supplied sound under the clip")
    dedicated = r("Dedicated GTA account only", RuleCategory.ACCOUNT_REQUIREMENTS, enh="Second account set per niche")
    gaps.log_gaps(session, [sound], stage="pre_join", campaign_name="A", campaign_url="u/a", rate_usd=1.5,
                  budget_remaining_usd=4000, now=NOW - timedelta(days=1))  # fmt: skip
    gaps.log_gaps(session, [sound, dedicated], stage="pre_join", campaign_name="B", campaign_url="u/b", rate_usd=0.5,
                  budget_remaining_usd=1000, now=NOW - timedelta(days=2))  # fmt: skip
    gaps.log_gaps(session, [dedicated], stage="post_join", campaign_name="C", campaign_url="u/c", rate_usd=2.0,
                  budget_remaining_usd=500, now=NOW - timedelta(days=3))  # fmt: skip
    old = r("Old rule", RuleCategory.OTHER)
    gaps.log_gaps(session, [old], stage="pre_join", campaign_name="Old", campaign_url="u/old", rate_usd=9,
                  budget_remaining_usd=99999, now=NOW - timedelta(days=30))  # fmt: skip
    gaps.log_rejection(session, campaign_name="A", campaign_url="u/a", campaign_id=None, reason="Clip too short",
                       rate_usd=1.5, budget_remaining_usd=4000, now=NOW - timedelta(days=1))  # fmt: skip


def test_groups_sorted_by_money_blocked(session: Session) -> None:
    seed(session)
    groups = gap_groups(session, since=timedelta(days=7), now=NOW)
    assert [g.category for g in groups] == ["audio_requirements", "other", "account_requirements"]
    audio = groups[0]
    assert len(audio.campaigns) == 2
    assert audio.budget_blocked == 5000
    assert audio.avg_rate == pytest.approx(1.0)
    assert audio.enhancement == "Mix a supplied sound under the clip"
    assert audio.examples == ["Use the official sound"]
    other = groups[1]
    assert other.verdicts["rejected"] == 1  # the CR rejection reason, not the 30-day-old rule
    assert dict(groups[2].stages) == {"pre_join": 1, "post_join": 1}


def test_seeing_a_rule_again_never_double_counts(session: Session) -> None:
    seed(session)
    sound = r("Use the official sound", RuleCategory.AUDIO_REQUIREMENTS)
    new = gaps.log_gaps(session, [sound], stage="pre_join", campaign_name="A", campaign_url="u/a", rate_usd=1.5,
                        budget_remaining_usd=3500, now=NOW)  # fmt: skip
    assert new == 0
    audio = gap_groups(session, since=timedelta(days=7), now=NOW)[0]
    assert audio.rules == 2
    assert audio.budget_blocked == 4500  # refreshed money, same campaign


def test_markdown_and_digest(session: Session) -> None:
    seed(session)
    groups = gap_groups(session, since=timedelta(days=7), now=NOW)
    md = render_markdown(groups, since=timedelta(days=7), now=NOW)
    assert "| 1 | audio_requirements | 2 | $5,000 | $1.00/1K | 2 |" in md
    assert 'Example: "Dedicated GTA account only"' in md
    digest = render_digest(groups, since=timedelta(days=7))
    assert digest.splitlines()[0] == "Rule gaps, last 7 days: top 3 by money blocked"
    assert "1. audio_requirements: 2 campaign(s), $5,000 left, avg $1.00/1K" in digest
    assert "-> Mix a supplied sound under the clip" in digest
    assert render_digest([], since=timedelta(days=7)) == "Rule gaps (last 7 days): none."


def test_weekly_file_is_dated_in_the_operator_timezone(session: Session, settings: Settings, tmp_path: Path) -> None:
    seed(session)
    path, digest = weekly_gap_report(session, settings, now=NOW, out_dir=tmp_path)
    assert path.name == "rule-gaps-2026-11-29.md"
    assert path.read_text().startswith("# Rule gaps, last 7 days (2026-11-29)")
    assert digest.startswith("Rule gaps, last 7 days")


def test_since_parsing() -> None:
    assert parse_since("7d") == timedelta(days=7)
    assert parse_since("48h") == timedelta(hours=48)
    assert parse_since("2w") == timedelta(weeks=2)
    with pytest.raises(ValueError, match="--since must look like"):
        parse_since("a week")


def test_deferred_joins_are_not_money_blocked_and_are_listed(session: Session) -> None:
    from clipforge.track.gaps_report import deferred_joins

    doc = r("Check the requirement doc", RuleCategory.OTHER, RuleVerdict.UNCLEAR)
    gaps.log_gaps(session, [doc], stage="deferred", campaign_name="D", campaign_url="u/d", rate_usd=2.0,
                  budget_remaining_usd=800, now=NOW - timedelta(days=1))  # fmt: skip
    gaps.log_join_outcome(session, [doc], campaign_name="D", campaign_url="u/d", campaign_id=None, active=True,
                          rate_usd=2.0, budget_remaining_usd=800, now=NOW)  # fmt: skip
    assert gap_groups(session, since=timedelta(days=7), now=NOW) == []
    joins = deferred_joins(session, since=timedelta(days=7), now=NOW)
    assert joins == [("D", "resolved", "Check the requirement doc")]
    md = render_markdown([], since=timedelta(days=7), now=NOW, joins=joins)
    assert "| D | resolved | Check the requirement doc |" in md
