"""Invariant 14, documentation pages (operator approval 2026-12-04): the requirement-doc reader is read-only and signed
out, and never opens whop.com, platforms, Vyro, chat invites or Content Rewards."""

from __future__ import annotations

import inspect

import pytest

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.discover import docs


@pytest.mark.parametrize(
    "url",
    [
        "https://whop.com/x", "https://sub.whop.com/x", "https://www.tiktok.com/@a", "https://instagram.com/a",
        "https://youtube.com/watch?v=1", "https://kick.com/a", "https://twitch.tv/a", "https://contentrewards.com/c/x",
        "https://vyro.app/x", "https://discord.gg/x", "ftp://example.org/x", "file:///etc/passwd",
    ],
)  # fmt: skip
def test_refused_hosts(url: str) -> None:
    assert not compliance.is_readable_doc_url(url)
    with pytest.raises(ComplianceError):
        compliance.assert_doc_url(url)


def test_documentation_hosts_are_allowed() -> None:
    for url in ("https://docs.google.com/document/d/x/edit", "https://a.notion.site/p", "https://example.org/rules"):
        compliance.assert_doc_url(url)


def test_the_doc_reader_never_clicks_types_or_uses_the_content_rewards_profile() -> None:
    src = inspect.getsource(docs)
    for banned in (".click(", ".fill(", ".type(", ".press(", "launch_persistent_context", "cr-profile", "add_cookies",
                   "storage_state"):  # fmt: skip
        assert banned not in src, banned
