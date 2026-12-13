# ruff: noqa: F811  (the `on` and `db` fixtures come from test_brief_v4)
"""Re-checking a joined campaign (`cf discover recheck`, and nightly after a capability release): a paced, read-only
look at the joined page (no join click), the full brief checked again, and PAUSED -> ACTIVE only when every rule now
holds (invariant 16)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.crweb.browser import Browser
from clipforge.db import CampaignRow, CRActionRow, session_scope
from clipforge.discover import recheck
from clipforge.discover.capabilities import CATALOGUE_VERSION
from clipforge.rank.claude_client import ClaudeClient
from clipforge.review.service import get_flag, set_flag
from clipforge.schemas import CampaignStatus
from tests.crweb.fakes import SEL, FakeContext, FakePage, Screen
from tests.crweb.test_brief_v4 import BRIEF, CAMP, LINKS, NOW, RULES, Fetcher, _join, db, doc_http, on  # noqa: F401
from tests.discover.pages import detail_page
from tests.discover.test_service import extraction
from tests.rank.anthropic_mock import FakeAnthropic, json_text


class Directory:
    def get(self, u: str) -> str:
        return detail_page("a", description="Clip Dana's GTA 6 streams.")


def _recheck(on: Settings, db: sessionmaker[Session], campaign_id: int, rules: dict) -> tuple[str, FakePage]:  # type: ignore[type-arg]
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Submit": "", "main": BRIEF}, links=LINKS)})
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    claude = ClaudeClient(
        "sk-test", ledger=db, app=on.app, http_client=FakeAnthropic(default=lambda _b: json_text(rules)).http_client(),
        backoff_s=0,
    )  # fmt: skip
    from clipforge.ingest import registry

    kw = {"doc_render": None, "http": doc_http(), "asset_fetcher": Fetcher(), "root": registry.project_root()}
    out = recheck.recheck_campaign(on, db, campaign_id, browser=br, claude=claude, brief_kw=kw, directory=Directory(),
                                   now=NOW.replace(hour=4))  # fmt: skip
    return out, page


def test_a_recheck_reads_without_joining_and_resumes_when_every_rule_holds(
    on: Settings, db: sessionmaker[Session], tmp_path: Path
) -> None:
    sound = {"text": "Clip Danas Content", "category": "audio_requirements", "capability": "required_sound"}
    _join(on, db, Fetcher(), extraction([*RULES["rules"], sound], channels=[]))
    with session_scope(db) as s:
        row = s.scalars(select(CampaignRow)).one()
        cid = row.id
        assert row.status is CampaignStatus.PAUSED
        set_flag(s, recheck.version_flag(cid), "1")  # checked with an older catalogue
        assert recheck.due(s) == [cid]
    # the sound rule is gone from the brief: everything now holds
    out, page = _recheck(on, db, cid, RULES)
    assert "ACTIVE" in out
    assert not any(a == ("click", "text=Join Campaign") for a in page.actions)
    assert all(kind != "click" for kind, _ in page.actions)
    with session_scope(db) as s:
        assert s.get(CampaignRow, cid).status is CampaignStatus.ACTIVE  # type: ignore[union-attr]
        kinds = [a.kind for a in s.scalars(select(CRActionRow).order_by(CRActionRow.id))]
        assert kinds == ["join", "read"]
        assert get_flag(s, recheck.version_flag(cid)) == str(CATALOGUE_VERSION)
        assert recheck.due(s) == []


def test_a_recheck_of_a_page_without_any_button_does_not_halt(on: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-12: an ended campaign's page shows neither button: the re-check reports it; no halt, nothing changed."""
    from clipforge.crweb.browser import halted

    sound = {"text": "Clip Danas Content", "category": "audio_requirements", "capability": "required_sound"}
    _join(on, db, Fetcher(), extraction([*RULES["rules"], sound], channels=[]))
    with session_scope(db) as s:
        cid = s.scalars(select(CampaignRow)).one().id
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Earnings": "", "main": "This campaign has ended."})})
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    fake = FakeAnthropic(default=lambda _b: json_text(RULES))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    out = recheck.recheck_campaign(on, db, cid, browser=br, claude=claude, directory=Directory(),
                                   now=NOW.replace(hour=4))  # fmt: skip
    assert "not re-checked" in out
    assert "This campaign has ended" in out
    assert fake.requests == []
    assert page.shots == []
    with session_scope(db) as s:
        assert halted(s) is None
        assert s.get(CampaignRow, cid).status is CampaignStatus.PAUSED  # type: ignore[union-attr]


def test_a_renamed_campaign_is_not_rechecked_every_run(on: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-12: the brand renamed a joined campaign; the re-check registered the new name as another row and marked
    only that one checked, so the original row was re-read with Sonnet every 2 hours."""
    sound = {"text": "Clip Danas Content", "category": "audio_requirements", "capability": "required_sound"}
    _join(on, db, Fetcher(), extraction([*RULES["rules"], sound], channels=[]))
    with session_scope(db) as s:
        cid = s.scalars(select(CampaignRow)).one().id
        set_flag(s, recheck.version_flag(cid), "1")
        assert recheck.due(s) == [cid]

    class Renamed:
        def get(self, u: str) -> str:
            html = detail_page("a", description="Clip Dana's GTA 6 streams.")
            return html.replace("Streamer a GTA 6 Clipping", "Streamer a Renamed Clipping")

    page = FakePage({CAMP: Screen(CAMP, elements={"text=Submit": "", "main": BRIEF}, links=LINKS)})
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)
    sounded = {"rules": [*RULES["rules"], sound], **{k: v for k, v in RULES.items() if k != "rules"}}
    fake = FakeAnthropic(default=lambda _b: json_text(sounded))
    claude = ClaudeClient("sk-test", ledger=db, app=on.app, http_client=fake.http_client(), backoff_s=0)
    from clipforge.ingest import registry

    kw = {"doc_render": None, "http": doc_http(), "asset_fetcher": Fetcher(), "root": registry.project_root()}
    recheck.recheck_campaign(on, db, cid, browser=br, claude=claude, brief_kw=kw, directory=Renamed(),
                             now=NOW.replace(hour=4))  # fmt: skip
    with session_scope(db) as s:
        assert len(s.scalars(select(CampaignRow)).all()) == 2  # the new name is its own row (as before)
        assert get_flag(s, recheck.version_flag(cid)) == str(CATALOGUE_VERSION)
        assert recheck.due(s) == []


def test_a_recheck_that_stays_paused_sends_no_new_paused_alert(on: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-13: every re-check of a long-joined campaign sent "Joined X but it is PAUSED" again; the re-check's
    result is in the discovery report instead."""
    from clipforge.db import EventRow
    from clipforge.review import alerts

    sound = {"text": "Clip Danas Content", "category": "audio_requirements", "capability": "required_sound"}
    _join(on, db, Fetcher(), extraction([*RULES["rules"], sound], channels=[]))

    def paused_alerts() -> int:
        with session_scope(db) as s:
            return len(s.scalars(select(EventRow).where(EventRow.to_state == alerts.CAMPAIGN_PAUSED)).all())

    assert paused_alerts() == 1  # the join itself still alerts
    with session_scope(db) as s:
        cid = s.scalars(select(CampaignRow)).one().id
    out, _page = _recheck(on, db, cid, {**RULES, "rules": [*RULES["rules"], sound]})
    assert "still PAUSED" in out
    assert paused_alerts() == 1
