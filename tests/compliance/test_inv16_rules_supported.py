"""Invariant 16: automation makes a campaign ACTIVE only when every rule read from its brief is supported and quoted
from the page; anything else is PAUSED."""

from __future__ import annotations

import pytest

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.schemas import CampaignRule, RuleCategory, RuleVerdict

PAGE = "Clip the streamer's GTA 6 streams. Caption must include #Tag."


def rule(text: str, verdict: RuleVerdict = RuleVerdict.SUPPORTED) -> CampaignRule:
    return CampaignRule(text=text, category=RuleCategory.OTHER, verdict=verdict)


def test_all_supported_and_quoted_passes() -> None:
    compliance.assert_rules_all_supported([rule("Caption must include #Tag")], PAGE)


@pytest.mark.parametrize(
    "rules",
    [
        [],
        [rule("Caption must include #Tag"), rule("Use the sound", RuleVerdict.UNSUPPORTED)],
        [rule("Caption must include #Tag", RuleVerdict.UNCLEAR)],
        [rule("Caption must include #OtherTag")],  # not quoted from the page
    ],
)
def test_anything_else_is_refused(rules: list[CampaignRule]) -> None:
    with pytest.raises(ComplianceError, match="#16"):
        compliance.assert_rules_all_supported(rules, PAGE)
