"""Compliance review of 4 Dec 2026: the asset fetcher never reaches refused or local hosts and downloads only images;
policy keywords match whole words; a footage start date never widens the window; more linked docs than the reader
takes leave a doc pointer unclear; a campaign the operator paused is never resumed by a re-check."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import AccountFacts, Settings
from clipforge.discover import recheck
from clipforge.discover.assets import AssetError, RemoteFile, asset_links, candidates, download_image
from clipforge.discover.docs import read_docs
from clipforge.discover.verdict import ExtractedRule, JudgeContext, judge
from clipforge.ingest import registry
from clipforge.schemas import CampaignStatus, Platform, RuleVerdict, SourceHost
from tests.support.factories import campaign_in

OURS = [Platform.TIKTOK, Platform.INSTAGRAM, Platform.YOUTUBE]


def test_asset_links_refuse_whop_platforms_local_hosts_and_non_images() -> None:
    text = (
        "https://x.whop.com/b/banner.png https://i.ytimg.com/vi/a/banner.png https://static-cdn.jtvnw.net/x.png "
        "https://twitch.tv/a/banner.png http://127.0.0.1/banner.png http://169.254.169.254/latest.png "
        "https://localhost/banner.png https://www.dropbox.com/s/abc/vod.mp4 https://drive.google.com/file/d/F1/view "
        "https://cdn.example.org/assets/banner.png https://drive.google.com/drive/folders/FOLDER1 "
        "https://www.dropbox.com/s/abc/banner.png?dl=0"
    )
    assert asset_links(text) == [
        "https://cdn.example.org/assets/banner.png",
        "https://drive.google.com/drive/folders/FOLDER1",
        "https://www.dropbox.com/s/abc/banner.png?dl=0",
    ]


def test_candidates_never_take_a_nameless_drive_file_or_a_video() -> None:
    class F:
        def list_drive_folder(self, url: str) -> list[RemoteFile]:
            return [RemoteFile("vod.mp4", "u1", SourceHost.GDRIVE), RemoteFile("logo.webp", "u2", SourceHost.GDRIVE)]

        def download(self, f: RemoteFile, dest: Path) -> Path:
            raise AssertionError

    links = ["https://drive.google.com/file/d/F1/view", "https://drive.google.com/drive/folders/X",
             "https://x.whop.com/banner.png"]  # fmt: skip
    assert [f.name for f in candidates(links, F(), [])] == ["logo.webp"]


def test_download_image_checks_redirects_type_and_size(tmp_path: Path) -> None:
    from clipforge.discover.assets import _check_hop

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "https://whop.com/banner.png"})
        if request.url.path == "/page.png":
            return httpx.Response(200, text="<html>", headers={"content-type": "text/html"})
        if request.url.path == "/huge.png":
            return httpx.Response(200, content=b"\0" * (21 * 1024 * 1024), headers={"content-type": "image/png"})
        if request.url.host == "whop.com":
            pytest.fail("whop.com was fetched")
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

    http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True,
                        event_hooks={"response": [_check_hop]})  # fmt: skip
    with pytest.raises(ComplianceError):
        download_image("https://cdn.example.org/redirect", tmp_path / "a", http=http)
    with pytest.raises(AssetError, match="not an image"):
        download_image("https://cdn.example.org/page.png", tmp_path / "b", http=http)
    with pytest.raises(AssetError, match="20 MB"):
        download_image("https://cdn.example.org/huge.png", tmp_path / "c", http=http)
    assert not (tmp_path / "c").exists()
    assert download_image("https://cdn.example.org/ok.png", tmp_path / "d", http=http).read_bytes() == b"png"
    with pytest.raises(ComplianceError):
        download_image("https://x.whop.com/banner.png", tmp_path / "e", http=http)


def _ctx(text: str, **kw: object) -> JudgeContext:
    return JudgeContext(page_text=text, our_platforms=OURS, facts=AccountFacts(), **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "capability", "verdict"),
    [
        ("Use the required sound in every clip", "no_platform_branding", RuleVerdict.UNCLEAR),  # "ui" in "required"
        ("Tag the campaign account", "show_streamer_face", RuleVerdict.UNCLEAR),  # "cam" in "campaign"
        ("As shown in the guide", "original_clips", RuleVerdict.UNCLEAR),  # "own" in "shown"
        ("No TikTok logos or UI elements", "no_platform_branding", RuleVerdict.SUPPORTED),
        ("Show the streamer's face", "show_streamer_face", RuleVerdict.SUPPORTED),
        ("Be creative and make your own edits", "original_clips", RuleVerdict.SUPPORTED),
    ],
)
def test_policy_words_match_whole_words(text: str, capability: str, verdict: RuleVerdict) -> None:
    assert judge(ExtractedRule(text, "other", capability), _ctx(text)).verdict is verdict


def test_a_footage_start_date_limits_the_window_and_never_widens_it() -> None:
    text = "Only clip streams from 10/20/26 to campaign end"
    rule = ExtractedRule(text, "recency_window", "recency_days", params={"text": "2026-10-20"})
    old = judge(rule, _ctx(text, today=date(2026, 12, 4)))
    assert old.verdict is RuleVerdict.SUPPORTED
    assert old.params["days"] == 7
    recent = judge(rule, _ctx(text, today=date(2026, 10, 23)))
    assert recent.params["days"] == 3  # never before the date
    today = judge(rule, _ctx(text, today=date(2026, 10, 20)))
    assert today.verdict is RuleVerdict.UNCLEAR


def test_more_doc_links_than_the_reader_takes_leave_the_pointer_unclear() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Rules. " * 100, headers={"content-type": "text/plain"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    docs = read_docs([f"https://example.org/d{i}" for i in range(6)], http=http, render=None, limit=4)
    assert [d.ok for d in docs] == [True] * 4 + [False, False]
    text = "Check the requirement doc"
    ctx = _ctx(text, docs_read=frozenset(d.key for d in docs if d.ok),
               docs_failed=tuple(f"{d.url}: {d.error}" for d in docs if not d.ok))  # fmt: skip
    assert judge(ExtractedRule(text, "other", "requirements_doc"), ctx).verdict is RuleVerdict.UNCLEAR


def test_a_campaign_the_operator_paused_is_never_rechecked(session: Session, settings: Settings) -> None:
    camp = campaign_in().model_copy(update={"url": "https://contentrewards.com/c/campaigns/abc"})
    row, _ = registry.upsert_campaign(session, camp, status=CampaignStatus.PAUSED, actor="system")
    assert recheck.due(session) == [row.id]
    registry.set_campaign_status(session, settings, row.id, CampaignStatus.ACTIVE, actor="operator")
    registry.set_campaign_status(session, settings, row.id, CampaignStatus.PAUSED, actor="operator")
    assert recheck.paused_by_operator(session, row.id)
    assert recheck.due(session) == []


def test_local_addresses_are_never_read() -> None:
    for url in ("http://127.0.0.1/x", "http://10.0.0.5/doc", "http://[::1]/x", "http://169.254.169.254/x",
                "http://printer.local/x"):  # fmt: skip
        assert not compliance.is_readable_doc_url(url)
