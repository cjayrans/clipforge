"""Re-check a joined campaign (finder-v3, 2026-12-04): read its page again with the paced browser (pace kind `read`, no
join click), check the full brief again (`crweb.join.apply_brief`) and resume it when every rule is now supported.

Runs for `cf discover recheck <campaign id>`, and every night for PAUSED contentrewards.com campaigns last checked
with an older capability catalogue (`capabilities.CATALOGUE_VERSION`): a release that adds a capability re-checks the
campaigns it can now support, at most `MAX_PER_NIGHT` a night.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.costs import AnthropicOutOfCredit
from clipforge.db import CampaignRow, EventRow, session_scope, utcnow
from clipforge.discover.capabilities import CATALOGUE_VERSION
from clipforge.review.service import get_flag, set_flag
from clipforge.schemas import CampaignStatus

log = logging.getLogger(__name__)

MAX_PER_NIGHT = 2
Rechecker = Callable[[int], str]


def version_flag(campaign_id: int) -> str:
    return f"rules_v:{campaign_id}"


def paused_by_operator(session: Session, campaign_id: int) -> bool:
    """The campaign's last move to PAUSED was the operator's (`cf campaign pause`): never resumed by automation."""
    actor = session.scalars(
        select(EventRow.actor)
        .where(EventRow.entity == "campaign", EventRow.entity_id == campaign_id, EventRow.to_state == "paused")
        .order_by(EventRow.id.desc())
    ).first()
    return actor == "operator"


def due(session: Session) -> list[int]:
    """PAUSED contentrewards.com campaigns whose rules were checked with an older catalogue (or never by code), not
    paused by the operator."""
    rows = session.scalars(
        select(CampaignRow).where(CampaignRow.status == CampaignStatus.PAUSED).order_by(CampaignRow.id)
    ).all()
    out = []
    for row in rows:
        url = row.source_page_url or row.url
        if compliance.hosted_on(url) != "contentrewards" or "/c/campaigns/" not in url:
            continue
        if paused_by_operator(session, row.id):
            continue
        if get_flag(session, version_flag(row.id)) != str(CATALOGUE_VERSION):
            out.append(row.id)
    return out


def recheck_campaign(settings: Settings, factory: sessionmaker[Session], campaign_id: int, *, browser: object,
                     claude: object, now: datetime | None = None, brief_kw: dict[str, Any] | None = None,
                     directory: object | None = None) -> str:  # fmt: skip
    """Read the joined campaign page (paced, read only) and check it again. Returns a one-line result."""
    from clipforge.crweb import pace
    from clipforge.crweb.browser import NO_JOIN_BUTTON, Browser, StopAutomation
    from clipforge.crweb.join import apply_brief, listing_from_page, read_joined_brief
    from clipforge.discover.directory import DirectoryClient, parse_detail
    from clipforge.rank.claude_client import ClaudeClient

    assert isinstance(browser, Browser)
    assert isinstance(claude, ClaudeClient)
    now = now or utcnow()
    with session_scope(factory) as s:
        row = s.get(CampaignRow, campaign_id)
        if row is None:
            return f"No campaign {campaign_id}."
        url, name = row.source_page_url or row.url, row.name
        if row.status is CampaignStatus.PAUSED and paused_by_operator(s, campaign_id):
            return f"{name}: you paused it yourself; resume it with `cf campaign resume {campaign_id}` first."
    compliance.assert_automation_host(url)
    from clipforge import costs

    with session_scope(factory) as s:
        if costs.anthropic_no_credit_today(s, settings.app, now=now):  # its brief could not be checked: no page read
            return f"{name}: not re-checked today: the Anthropic account is out of credit."
    reason = browser.usable()
    if reason is not None:
        return f"{name}: not re-checked, the browser is not usable ({reason})."
    reader: Any = directory or DirectoryClient(delay_s=settings.app.discovery.page_delay_s)
    html = reader.get(url)
    listing = listing_from_page(html, url)
    if listing is None:
        return f"{name}: its public page could not be read again."
    detail = parse_detail(html, listing)
    with session_scope(factory) as s:
        try:
            pace.check(s, settings, "read", now=now)
        except ComplianceError as exc:
            return f"{name}: not re-checked now ({exc})."
        action_id = pace.record(s, "read", url, "started", now=now).id
    sel = browser.sel
    try:
        with browser.open() as cr:
            cr.goto(url)
            # the page renders after load: wait for either button before deciding (2026-12-08: an instant check
            # found nothing on a joined campaign)
            seen = cr.first_present([sel.joined_marker, sel.join_button])
            if seen is None:  # neither button on the page (ended or closed, 2026-12-12): no halt
                why = cr.no_button_reason(NO_JOIN_BUTTON)
                with session_scope(factory) as s:
                    pace.finish(s, action_id, "blocked", why[:500])
                    set_flag(s, version_flag(campaign_id), str(CATALOGUE_VERSION))  # not read again every run
                return f"{name}: not re-checked: {why}."
            if seen != sel.joined_marker:
                with session_scope(factory) as s:
                    pace.finish(s, action_id, "not_joined")
                return f"{name}: the page does not show it as joined; nothing changed."
            brief = read_joined_brief(cr, sel)
    except StopAutomation as exc:
        with session_scope(factory) as s:
            pace.finish(s, action_id, "halted", str(exc))
        return f"{name}: re-check stopped ({exc}); see the incident alert."
    with session_scope(factory) as s:
        pace.finish(s, action_id, "ok", f"brief {len(brief)} chars")
    decision, rules = apply_brief(
        settings,
        factory,
        detail,
        brief,
        claude=claude,
        now=now,
        allow_resume=True,
        alert_paused=False,
        **(brief_kw or {}),
    )
    from clipforge.discover.verdict import needs_operator
    from clipforge.schemas import RuleVerdict

    open_rules = [r for r in rules if r.verdict is not RuleVerdict.SUPPORTED]
    if decision == "joined":
        return f"{name}: ACTIVE. All {len(rules)} rules supported."
    if open_rules and all(needs_operator(r) for r in open_rules):
        return f"{name}: PAUSED until you confirm {len(open_rules)} rule(s) in Telegram."
    return f"{name}: still PAUSED: " + "; ".join(f"{r.text[:70]} ({r.why[:90]})" for r in open_rules[:4])


def nightly(factory: sessionmaker[Session], rechecker: Rechecker) -> list[str]:
    with session_scope(factory) as s:
        ids = due(s)[:MAX_PER_NIGHT]
    out = []
    for cid in ids:
        try:
            out.append(rechecker(cid))
        except AnthropicOutOfCredit as exc:  # the rest wait for tomorrow: no more page reads tonight
            out.append(f"campaign {cid}: re-check stopped: {exc}"[:300])
            break
        except Exception as exc:  # noqa: BLE001 - one campaign never stops discovery
            log.warning("re-check of campaign %s failed: %s", cid, exc)
            out.append(f"campaign {cid}: re-check failed: {type(exc).__name__}: {exc}"[:300])
    return out
