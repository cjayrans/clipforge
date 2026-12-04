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
        from clipforge.discover import confirm

        for r in confirm.pending(row):  # the operator already confirmed the one-time actions
            from clipforge.discover.verdict import rule_key

            set_flag(s, confirm.flag_key(cid, rule_key(r.text)), "confirmed")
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


def test_without_confirmations_a_recheck_waits_for_the_operator(on: Settings, db: sessionmaker[Session]) -> None:
    _join(on, db, Fetcher())
    with session_scope(db) as s:
        cid = s.scalars(select(CampaignRow)).one().id
    out, _ = _recheck(on, db, cid, RULES)
    assert "until you confirm 1 rule(s)" in out
    with session_scope(db) as s:
        assert s.get(CampaignRow, cid).status is CampaignStatus.PAUSED  # type: ignore[union-attr]
