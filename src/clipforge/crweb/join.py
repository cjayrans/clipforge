"""Join a contentrewards.com campaign with the paced browser, read the full brief and check it again (finder-v3).

Some rules only show after joining (the public page hides "creator requirements" and reference files). The full
brief is checked with the same extraction and code verdicts as before joining. Any rule that is unsupported or
unclear registers the campaign PAUSED (nothing is clipped for it), logs the gap (stage post_join) and alerts the
operator; otherwise the campaign JSON is generated and registered ACTIVE (invariant 16).

`apply_brief` is the same check for a brief the operator pastes in Telegram (`/brief <id>`): the manual path for
Whop-hosted campaigns, and whenever browser automation is off.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.crweb.browser import Browser, StopAutomation
from clipforge.db import DiscoveredCampaignRow, session_scope, utcnow
from clipforge.discover import campaign_gen, gaps
from clipforge.discover.directory import Detail, DirectoryClient, Listing, parse_detail
from clipforge.discover.filter import best_rate
from clipforge.discover.rules import Extraction, RulesError, extract_rules
from clipforge.discover.service import judge_context
from clipforge.discover.verdict import blocking, judge_all
from clipforge.rank.claude_client import ClaudeClient
from clipforge.review import alerts
from clipforge.schemas import CampaignRule, CampaignStatus

log = logging.getLogger(__name__)


def apply_brief(
    settings: Settings,
    factory: sessionmaker[Session],
    detail: Detail,
    brief_text: str,
    *,
    claude: ClaudeClient,
    pre_join: list[CampaignRule] | None = None,
    channels_hint: list[str] | None = None,
    now: datetime | None = None,
) -> tuple[str, list[CampaignRule]]:
    """Check the full brief, write and register the campaign. Returns (decision joined|paused, rules)."""
    now = now or utcnow()
    full = Detail(
        listing=detail.listing, status=detail.status, payouts=detail.payouts, content_types=detail.content_types,
        hidden_requirements=0, hidden_references=0, hidden_content_rules=0,
        visible_text=detail.visible_text + "\n\nBrief after joining:\n" + brief_text, links=detail.links,
    )  # fmt: skip
    from clipforge.discover.service import page_for_model

    extraction = extract_rules(claude, page_for_model(full), model=settings.app.discovery.rules_model)
    from clipforge.discover.service import is_hidden_notice

    rules = judge_all([r for r in extraction.rules if not is_hidden_notice(r.text)], judge_context(settings, full))
    campaign = campaign_gen.build_campaign(
        full, rules, settings=settings, channels_hint=channels_hint or extraction.channels, summary=extraction.summary
    )
    campaign_gen.write_campaign_json(campaign, settings.data_dir)
    lst = detail.listing
    with session_scope(factory) as s:
        row, status, why = campaign_gen.register(s, settings, campaign, page_text=full.page_text)
        blocked = blocking(rules)
        if blocked:
            gaps.log_gaps(
                s, blocked, stage="post_join", campaign_name=lst.title, campaign_url=lst.url,
                rate_usd=best_rate(full, []), budget_remaining_usd=lst.budget_left_usd, campaign_id=row.id, now=now,
            )  # fmt: skip
        deferred = [p for p in pre_join or [] if p.deferred]
        if deferred:
            gaps.log_join_outcome(
                s, deferred, campaign_name=lst.title, campaign_url=lst.url, campaign_id=row.id,
                active=status is CampaignStatus.ACTIVE, rate_usd=best_rate(full, []),
                budget_remaining_usd=lst.budget_left_usd, still_blocked=blocked, now=now,
            )  # fmt: skip
        new = [r for r in blocked if pre_join is None or r.text not in {p.text for p in pre_join}]
        if status is CampaignStatus.PAUSED:
            shown = "; ".join(f"{r.verdict.value}: {r.text[:90]}" for r in (new or blocked)[:4]) or why[:300]
            alerts.raise_alert(
                s, alerts.CAMPAIGN_PAUSED, row.id,
                f"Joined {lst.title} but it is PAUSED (nothing will be clipped): {shown}",
            )  # fmt: skip
        d = s.query(DiscoveredCampaignRow).filter_by(url=lst.url).first()
        if d is not None:
            d.campaign_id = row.id
            d.decision = "joined" if status is CampaignStatus.ACTIVE else "paused"
            d.rules_json = [r.model_dump(mode="json") for r in rules]
    return ("joined" if status is CampaignStatus.ACTIVE else "paused"), rules


def join_campaign(
    settings: Settings,
    factory: sessionmaker[Session],
    detail: Detail,
    rules: list[CampaignRule],
    extraction: Extraction,
    *,
    browser: Browser,
    claude: ClaudeClient,
    now: datetime | None = None,
) -> str:
    """Returns the discovery decision: joined, paused, deferred (pace or browser not usable: tomorrow), halted."""
    now = now or utcnow()
    url = detail.listing.url
    compliance.assert_automation_host(url)
    reason = browser.usable()
    if reason is not None:
        log.info("join of %s deferred: %s", url, reason)
        return "join_button"
    with session_scope(factory) as s:
        try:
            pace.check(s, settings, "join", now=now)
        except ComplianceError as exc:
            log.info("join of %s deferred: %s", url, exc)
            return "deferred"
        action_id = pace.record(s, "join", url, "started", now=now).id  # counts toward the limits even if it fails
    sel = browser.sel
    try:
        with browser.open() as cr:
            cr.goto(url)
            if not cr.present(sel.joined_marker):
                cr.click(sel.join_button, "Join Campaign button")
                seen = cr.wait_any([sel.joined_marker, sel.join_confirm], "the joined campaign page")
                if seen != sel.joined_marker:  # a confirm dialog came first
                    cr.click(sel.join_confirm, "the join confirm button")
                    cr.wait_any([sel.joined_marker], "the joined campaign page")
            brief = cr.text(sel.brief_container, "the campaign brief")
    except StopAutomation as exc:
        with session_scope(factory) as s:
            pace.finish(s, action_id, "halted", str(exc))
        return "halted"
    with session_scope(factory) as s:
        pace.finish(s, action_id, "ok", f"brief {len(brief)} chars")
    try:
        decision, _ = apply_brief(
            settings, factory, detail, brief, claude=claude, pre_join=rules, channels_hint=extraction.channels, now=now
        )
    except RulesError as exc:
        with session_scope(factory) as s:
            alerts.raise_alert(
                s, alerts.CAMPAIGN_PAUSED, "crweb",
                f"Joined {detail.listing.title} but could not read its brief ({exc}); not registered: paste it with "
                "/brief in Telegram.",
            )  # fmt: skip
        return "join_button"
    return decision


def apply_operator_brief(
    settings: Settings,
    factory: sessionmaker[Session],
    discovered_id: int,
    brief_text: str,
    *,
    claude: ClaudeClient,
    directory: DirectoryClient | None = None,
) -> str:
    """`/brief <id> <text>` in Telegram: re-read the campaign's public page (one paced GET) for its payouts, then run
    the post-join check on the pasted brief. Returns a one-line result for the operator."""
    with session_scope(factory) as s:
        row = s.get(DiscoveredCampaignRow, discovered_id)
        if row is None:
            return f"No discovered campaign {discovered_id}."
        url, pre = row.url, [CampaignRule.model_validate(r) for r in row.rules_json or []]
    if len(brief_text.strip()) < 40:
        return "Paste the whole brief after the id (the rules, requirements and links)."
    directory = directory or DirectoryClient(delay_s=settings.app.discovery.page_delay_s)
    html = directory.get(url)
    listing = listing_from_page(html, url)
    if listing is None:
        return f"Could not read {url} again; try later."
    detail = parse_detail(html, listing)
    decision, rules = apply_brief(settings, factory, detail, brief_text, claude=claude, pre_join=pre)
    blocked = blocking(rules)
    if decision == "joined":
        return f"{listing.title}: all {len(rules)} rules supported. Registered ACTIVE; its VODs will be clipped."
    shown = "; ".join(f"{r.verdict.value}: {r.text[:80]}" for r in blocked[:3])
    return f"{listing.title}: PAUSED ({len(blocked)} rule(s) we cannot follow): {shown}"


def listing_from_page(html: str, url: str) -> Listing | None:
    """A Listing built from one campaign page (its campaign object has the card's fields)."""
    from clipforge.discover.directory import flight_objects

    cid = url.rstrip("/").rsplit("/", 1)[-1]
    for o in flight_objects(html):
        if str(o.get("id")) == cid and isinstance(o.get("payouts"), list):
            return Listing(
                    campaign_id=cid, url=url, title=str(o.get("name") or "")[:200],
                    org=str(o.get("organizationName") or ""), category="", description=str(o.get("description") or ""),
                    platforms=[str(p) for p in o.get("platforms") or []], rate_per_1k=None, budget_total_usd=None,
                    budget_spent_usd=None, creators=None, requires_application=bool(o.get("requiresApplication")),
                    kind=str(o.get("payoutType") or ""),
            )  # fmt: skip
    return None
