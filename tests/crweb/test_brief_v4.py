# ruff: noqa: E501  (rule fixtures read best one per line)
"""The post-join check after the 4 Dec 2026 review (generic streamer "Dana"). The brief's links are read; its linked
requirement doc is part of the checked text; quality, face, supplied banner, doc pointer and caption tag rules are
supported in code; one-time owner actions pause the campaign until the operator confirms them in Telegram; the
confirmation makes it ACTIVE only when every rule then holds. The overlay is downloaded from the assets folder and
placed clear of the facecam panel."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cv2
import httpx
import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.crweb.browser import Browser
from clipforge.crweb.join import join_campaign
from clipforge.db import CampaignRow, EventRow, RuleGapRow, make_session_factory, session_scope
from clipforge.discover import confirm
from clipforge.discover.assets import RemoteFile
from clipforge.discover.directory import parse_detail, parse_directory
from clipforge.discover.rules import Extraction
from clipforge.discover.verdict import needs_operator
from clipforge.rank.claude_client import ClaudeClient
from clipforge.render import layout as layouts
from clipforge.review.discovery import send_pending_confirmations
from clipforge.schemas import CampaignIn, CampaignStatus, RuleVerdict, SourceHost
from tests.crweb.fakes import SEL, FakeContext, FakePage, Screen
from tests.discover.pages import card, detail_page, directory, url
from tests.discover.test_service import extraction
from tests.rank.anthropic_mock import FakeAnthropic, json_text
from tests.review.fakes import FakeNotifier

NOW = datetime(2026, 12, 4, 3, 40, tzinfo=UTC)
CAMP = url("a")
DOC = "https://docs.google.com/document/d/DOCabcdefghij1234/edit?tab=t.0"
FOLDER = "https://drive.google.com/drive/folders/FOLDERabcdef123456"
BRIEF = (
    "1. Turn Dana's stream into viral short-form edits. We want creative viral content, not basic clips\n"
    "2. Show Dana's face and use the provided banner in every video.\n"
    "3. Clip Danas Content from recent streams only!\n"
    "Check Requirement Doc for all details!"
)
LINKS = [
    ("Requirements", DOC),
    ("Twitch", "https://m.twitch.tv/danaplays/home"),
    ("Youtube", "https://www.youtube.com/@DanaPlays"),
    ("Assets", FOLDER),
]
DOC_TEXT = (
    "Campaign Rules\nMust be in here to be approved https://whop.com/some-community\n"
    "You must tag @DanaPlays in all clips posted in order for them to be approved.\n"
    "Do not use AI clipping platforms such as Opus or Vizard.\n"
    "Twitch Banner should be visible in the video or caption.\n"
    "Videos must be original and not stolen from other clippers.\n"
)
SCREENS = {
    CAMP: Screen(CAMP, elements={"text=Join Campaign": ""}, clicks={"text=Join Campaign": "joined"}),
    "joined": Screen(CAMP, elements={"text=Submit": "", "main": BRIEF}, links=LINKS),
}
RULES = extraction(
    [
        {"text": "Clip Danas Content from recent streams only!", "category": "footage_source", "capability": "twitch_vods"},
        {"text": "from recent streams only", "category": "recency_window", "capability": "recency_days", "params": {"days": 7}},
        {"text": "We want creative viral content, not basic clips", "category": "other", "capability": "creative_quality"},
        {"text": "Show Dana's face", "category": "required_overlay", "capability": "show_streamer_face"},
        {"text": "use the provided banner in every video", "category": "required_overlay", "capability": "overlay_image", "params": {"urls": [FOLDER]}},
        {"text": "Check Requirement Doc for all details!", "category": "other", "capability": "requirements_doc", "params": {"urls": [DOC]}},
        {"text": "You must tag @DanaPlays in all clips", "category": "caption_tags", "capability": "caption_text", "params": {"texts": ["@DanaPlays"]}},
        {"text": "Must be in here to be approved", "category": "account_requirements", "capability": "operator_action"},
        {"text": "Do not use AI clipping platforms such as Opus or Vizard.", "category": "other", "capability": "no_ai_editing"},
        {"text": "Videos must be original and not stolen from other clippers", "category": "banned_content", "capability": "original_clips"},
    ],
    channels=[],
)  # fmt: skip


class Fetcher:
    def __init__(self) -> None:
        self.listed: list[str] = []

    def list_drive_folder(self, link: str) -> list[RemoteFile]:
        self.listed.append(link)
        return [
            RemoteFile("readme.txt", "https://drive.google.com/uc?id=t", SourceHost.GDRIVE),
            RemoteFile("Twitch Stream Banner.png", "https://drive.google.com/uc?id=b", SourceHost.GDRIVE),
        ]

    def download(self, f: RemoteFile, dest: Path) -> Path:
        img = np.zeros((200, 600, 4), dtype=np.uint8)
        img[20:180, 20:580] = (40, 200, 255, 255)
        dest.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(dest.with_suffix(".png")), img)
        dest.with_suffix(".png").replace(dest)
        return dest


def doc_http() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://docs.google.com/document/d/DOCabcdefghij1234/export?format=txt"
        return httpx.Response(200, text=DOC_TEXT + "x" * 300, headers={"content-type": "text/plain"})

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def on(settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    app = settings.app.model_copy(update={"crweb": settings.app.crweb.model_copy(update={"enabled": True})})
    s = Settings(app, settings.secrets, settings.env)
    (s.data_dir / app.crweb.profile_dir).mkdir(parents=True, exist_ok=True)
    root = tmp_path / "repo"
    (root / "campaigns" / "assets").mkdir(parents=True)
    monkeypatch.setattr("clipforge.ingest.registry.project_root", lambda: root)
    return s


def _join(
    on: Settings, db: sessionmaker[Session], fetcher: Fetcher, rules: dict[str, Any] = RULES
) -> tuple[str, FakePage]:
    page = FakePage(dict(SCREENS))
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    fake = FakeAnthropic(default=lambda _body: json_text(rules))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    lst = parse_directory(directory(card("a")))[0]
    detail = parse_detail(detail_page("a", description="Clip Dana's GTA 6 streams."), lst)
    ext = Extraction(kind="stream_clipping", channels=[], summary="")
    from clipforge.ingest import registry

    kw = {"doc_render": None, "http": doc_http(), "asset_fetcher": fetcher, "root": registry.project_root()}
    decision = join_campaign(on, db, detail, [], ext, browser=br, claude=claude, now=NOW, brief_kw=kw)
    return decision, page


def test_the_full_brief_with_its_doc_and_assets_leaves_only_the_operator_rules(
    on: Settings, db: sessionmaker[Session]
) -> None:
    fetcher = Fetcher()
    decision, page = _join(on, db, fetcher)
    assert decision == "paused"
    assert ("read_links", "main a[href]") in page.actions
    assert fetcher.listed == [FOLDER]
    with session_scope(db) as s:
        row = s.scalars(select(CampaignRow)).one()
        rules = confirm.campaign_rules(row)
        by_cap = {r.capability: r for r in rules}
        assert {r.capability for r in rules if r.verdict is not RuleVerdict.SUPPORTED} == {
            "operator_action",
            "no_ai_editing",
        }
        assert all(needs_operator(r) for r in rules if r.verdict is not RuleVerdict.SUPPORTED)
        assert by_cap["twitch_vods"].params["channels"] == ["danaplays"]
        assert by_cap["requirements_doc"].verdict is RuleVerdict.SUPPORTED
        assert "AI" in by_cap["no_ai_editing"].why
        assert row.status is CampaignStatus.PAUSED
        assert confirm.only_operator_left(row)
        assert row.layout == "stacked"
        assert row.stream_channels == ["danaplays"]
        assert "@DanaPlays" in row.required_tags
        assert "creative viral content" in row.copy_style_notes
        # no "PAUSED" alert and no gap for rules the operator confirms
        assert s.scalars(select(EventRow).where(EventRow.to_state == "campaign_paused")).all() == []
        assert s.scalars(select(RuleGapRow)).all() == []
        slug = row.slug
    saved = json.loads((on.data_dir / "campaigns" / f"{slug}.json").read_text())
    overlay = CampaignIn.model_validate(saved).overlay
    assert overlay is not None
    assert overlay.path == f"campaigns/assets/{CampaignIn.model_validate(saved).slug}/overlay.png"
    assert (on.data_dir / "campaigns" / f"{slug}.page.txt").read_text().count("Linked document") == 1
    from clipforge.ingest import registry
    from clipforge.render import campaign_overlay

    placed = campaign_overlay.load_placement(overlay, registry.project_root(), "stacked")
    assert not placed.opaque_rect.intersects(layouts.facecam_panel())


def test_two_messages_the_ai_rule_alone_and_each_button_confirms_only_its_own_rules(
    on: Settings, db: sessionmaker[Session]
) -> None:
    _join(on, db, Fetcher())
    notifier = FakeNotifier()
    assert asyncio.run(send_pending_confirmations(db, notifier)) == 2
    assert asyncio.run(send_pending_confirmations(db, notifier)) == 0  # once per group of pending rules
    tasks, ai = notifier.sent
    assert "Must be in here to be approved" in tasks.text
    assert "AI" not in tasks.text
    assert ai.text.startswith("DECISION NEEDED")
    labels = [[b.text for b in row] for row in ai.keyboard.inline_keyboard]  # type: ignore[union-attr]
    assert labels[0][0] == "I accept this risk"
    with session_scope(db) as s:
        row = s.scalars(select(CampaignRow)).one()
        groups = confirm.groups(row)
        assert [len(g) for g in groups] == [1, 1]
        task_gid, ai_gid = (confirm.group_id(g) for g in groups)
        assert "still PAUSED" in confirm.confirm_group(s, on, row.id, task_gid)  # the AI decision is still open
        assert "outdated" in confirm.confirm_group(s, on, row.id, task_gid)  # that button's rules are done
        assert "outdated" in confirm.confirm_group(s, on, row.id, "deadbeef")
        assert "ACTIVE" in confirm.confirm_group(s, on, row.id, ai_gid)
    with session_scope(db) as s:
        row = s.scalars(select(CampaignRow)).one()
        assert row.status is CampaignStatus.ACTIVE
        assert all(r.verdict is RuleVerdict.SUPPORTED for r in confirm.campaign_rules(row))
        actors = [
            e.actor
            for e in s.scalars(select(EventRow).where(EventRow.entity == "campaign", EventRow.entity_id == row.id))
        ]
        assert actors.count("operator") == 2


def test_a_rule_code_cannot_support_keeps_it_paused_even_after_confirming(
    on: Settings, db: sessionmaker[Session]
) -> None:
    sound = {"text": "Clip Danas Content", "category": "audio_requirements", "capability": "required_sound"}
    rules = extraction([*RULES["rules"], sound], channels=[])
    decision, _ = _join(on, db, Fetcher(), rules)
    assert decision == "paused"
    with session_scope(db) as s:
        row = s.scalars(select(CampaignRow)).one()
        assert not confirm.only_operator_left(row)
        results = [confirm.confirm_group(s, on, row.id, confirm.group_id(g)) for g in confirm.groups(row)]
        assert "still PAUSED" in results[-1]
        assert s.get(CampaignRow, row.id).status is CampaignStatus.PAUSED  # type: ignore[union-attr]


def test_no_image_in_the_assets_makes_the_banner_rule_unsupported(on: Settings, db: sessionmaker[Session]) -> None:
    class Empty(Fetcher):
        def list_drive_folder(self, link: str) -> list[RemoteFile]:
            return [RemoteFile("readme.txt", "https://drive.google.com/uc?id=t", SourceHost.GDRIVE)]

    _join(on, db, Empty())
    with session_scope(db) as s:
        row = s.scalars(select(CampaignRow)).one()
        banner = next(r for r in confirm.campaign_rules(row) if r.capability == "overlay_image")
        assert banner.verdict is RuleVerdict.UNSUPPORTED
        assert "no image file found" in banner.why
        assert s.scalars(select(RuleGapRow)).one().category == "required_overlay"
