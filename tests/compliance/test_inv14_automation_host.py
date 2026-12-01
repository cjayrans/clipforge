"""Invariant 14: browser automation runs only on contentrewards.com (Whop's terms ban automated access), never fills a
password, and stops for good on a CAPTCHA, a login prompt or an unexpected page (tests/crweb for the session)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from clipforge import compliance
from clipforge.compliance import ComplianceError

CRWEB = Path(__file__).resolve().parents[2] / "src" / "clipforge" / "crweb"


@pytest.mark.parametrize(
    "url",
    [
        "https://whop.com/experiences/exp_x/campaigns/y",
        "https://sub.whop.com/x",
        "https://contentrewards.com.evil.example/c/campaigns/x",
        "https://www.tiktok.com/@x",
    ],
)
def test_other_hosts_are_refused(url: str) -> None:
    with pytest.raises(ComplianceError, match="#14"):
        compliance.assert_automation_host(url)


def test_contentrewards_is_allowed() -> None:
    compliance.assert_automation_host("https://contentrewards.com/c/campaigns/abc")
    compliance.assert_automation_host("https://www.contentrewards.com/c/discover")


def test_no_code_fills_a_password_field() -> None:
    """Static: nothing in crweb fills a password selector (CRSession.fill also refuses one at runtime; that nothing is
    retried after a stop is tested in tests/crweb/test_browser.py)."""
    for path in CRWEB.rglob("*.py"):
        assert not re.search(r"\.fill\([^)]*password", path.read_text(), re.I), path.name
