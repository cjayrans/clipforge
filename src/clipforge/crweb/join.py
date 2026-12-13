"""Join a contentrewards.com campaign with the paced browser, read the full brief and check it again (finder-v3).

Some rules only show after joining (the public page hides "creator requirements" and reference files). The full
brief is checked with the same extraction and code verdicts as before joining. Any rule that is unsupported or
unclear registers the campaign PAUSED (nothing is clipped for it), logs the gap (stage post_join) and alerts the
operator; otherwise the campaign JSON is generated and registered ACTIVE (invariant 16).

`apply_brief` is the same check for a brief the operator pastes in Telegram (`/brief <id>`): the manual path for
Whop-hosted campaigns, and whenever browser automation is off. It also reads the documents the brief links to
(`discover/docs.py`), fetches and places a required overlay image (`discover/assets.py`) and applies the operator's
confirmations (`discover/confirm.py`). Rules only the operator can satisfy never raise a paused alert: the bot sends
one Confirm message instead.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance, costs
from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.crweb.browser import NO_JOIN_BUTTON, Browser, CRSession, JoinBlocked, Selectors, StopAutomation
from clipforge.db import CampaignRow, DiscoveredCampaignRow, session_scope, utcnow
from clipforge.discover import assets, campaign_gen, confirm, gaps, recheck
from clipforge.discover.capabilities import CATALOGUE_VERSION
from clipforge.discover.directory import Detail, DirectoryClient, Listing, parse_detail
from clipforge.discover.docs import Renderer, append_docs, doc_links, headless_text, read_docs
from clipforge.discover.filter import best_rate
from clipforge.discover.rules import Extraction, RulesError, extract_rules
from clipforge.discover.service import is_hidden_notice, judge_context
from clipforge.discover.verdict import blocking, judge_all, needs_operator
from clipforge.rank.claude_client import ClaudeClient
from clipforge.render.assets import project_root
from clipforge.review import alerts
from clipforge.review.service import set_flag
from clipforge.schemas import CampaignRule, CampaignStatus, slugify

log = logging.getLogger(__name__)


def brief_with_links(brief: str, links: Sequence[tuple[str, str]]) -> str:
    """The brief text plus its links (reference materials: requirement doc, channel, assets folder)."""
    if not links:
        return brief
    return brief + "\n\nLinks in the brief:\n" + "\n".join(f"- {t or 'link'}: {h}" for t, h in links)


def _existing(session: Session, url: str) -> CampaignRow | None:
    return session.scalars(
        select(CampaignRow).where(or_(CampaignRow.url == url, CampaignRow.source_page_url == url))
    ).first()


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
    allow_resume: bool = False,
    alert_paused: bool = True,
    doc_render: Renderer | None = headless_text,
    http: httpx.Client | None = None,
    asset_fetcher: assets.Fetcher | None = None,
    root: Path | None = None,
) -> tuple[str, list[CampaignRule]]:
    """Check the full brief (with the documents it links), write and register the campaign. Returns (decision
    joined|paused, rules). `allow_resume`: a PAUSED campaign whose rules now all pass becomes ACTIVE again.
    `alert_paused`: False for a re-check (its result is in the discovery report; no new "Joined ... PAUSED" alert)."""
    now = now or utcnow()
    root = root or project_root()
    full = Detail(
        listing=detail.listing, status=detail.status, payouts=detail.payouts, content_types=detail.content_types,
        hidden_requirements=0, hidden_references=0, hidden_content_rules=0,
        visible_text=detail.visible_text + "\n\nBrief after joining:\n" + brief_text, links=detail.links,
    )  # fmt: skip
    docs = read_docs(doc_links(full.page_text + "\n" + " ".join(detail.links)), http=http, render=doc_render)
    page = append_docs(full.page_text, docs)
    extraction = extract_rules(claude, page, model=settings.app.discovery.rules_model)
    visible = [r for r in extraction.rules if not is_hidden_notice(r.text)]
    lst = detail.listing
    overlay, overlay_ok, problem = None, None, ""
    wants_overlay = [r for r in visible if r.capability == "overlay_image"]
    if wants_overlay:
        layout = "stacked" if any(r.capability == "show_streamer_face" for r in visible) else "auto"
        links = assets.asset_links(page)
        links += [str(u) for r in wants_overlay for u in r.params.get("urls") or [] if str(u) not in links]
        rel, problem = assets.fetch_overlay(
            links, slug=slugify(lst.title), root=root, rule_texts=[r.text for r in wants_overlay], fetcher=asset_fetcher
        )
        if rel is not None:
            app = settings.app
            overlay, problem = assets.find_spot(rel, root, list(app.styles.values()), app.render.ad_label_text, layout)
        overlay_ok = overlay is not None
    with session_scope(factory) as s:
        old = _existing(s, lst.url)
        old_id = old.id if old is not None else None
        confirmed = confirm.confirmed_keys(s, old_id)
    ctx = judge_context(
        settings, full, page_text=page, docs=docs, confirmed=confirmed, overlay_ok=overlay_ok, overlay_problem=problem
    )
    rules = judge_all(visible, ctx)
    campaign = campaign_gen.build_campaign(
        full, rules, settings=settings, channels_hint=channels_hint or extraction.channels, summary=extraction.summary,
        overlay=overlay,
    )  # fmt: skip
    with session_scope(factory) as s:
        campaign = campaign_gen.distinct_name(s, campaign)
    campaign_gen.save_checked(campaign, page, settings.data_dir)
    with session_scope(factory) as s:
        row, status, why = campaign_gen.register(s, settings, campaign, page_text=page, allow_resume=allow_resume)
        set_flag(s, recheck.version_flag(row.id), str(CATALOGUE_VERSION))
        if old_id is not None and old_id != row.id:  # the brand renamed the campaign: the row found by its URL was
            set_flag(s, recheck.version_flag(old_id), str(CATALOGUE_VERSION))  # checked too (else re-read every run)
        blocked = blocking(rules)
        hard = [r for r in blocked if not needs_operator(r)]
        if hard:
            gaps.log_gaps(
                s, hard, stage="post_join", campaign_name=lst.title, campaign_url=lst.url,
                rate_usd=best_rate(full, []), budget_remaining_usd=lst.budget_left_usd, campaign_id=row.id, now=now,
            )  # fmt: skip
        deferred = [p for p in pre_join or [] if p.deferred]
        if deferred:
            gaps.log_join_outcome(
                s, deferred, campaign_name=lst.title, campaign_url=lst.url, campaign_id=row.id,
                active=status is CampaignStatus.ACTIVE, rate_usd=best_rate(full, []),
                budget_remaining_usd=lst.budget_left_usd, still_blocked=blocked, now=now,
            )  # fmt: skip
        if alert_paused and status is CampaignStatus.PAUSED and (hard or not blocked):
            shown = "; ".join(f"{r.verdict.value}: {r.text[:90]} ({r.why[:120]})" for r in hard[:4]) or why[:300]
            alerts.raise_alert(
                s, alerts.CAMPAIGN_PAUSED, row.id,
                f"Joined {lst.title} but it is PAUSED (nothing will be clipped): {shown}",
            )  # fmt: skip
        # Only operator rules left: the bot sends one Confirm message (review/discovery.py) instead of an alert.
        d = s.query(DiscoveredCampaignRow).filter_by(url=lst.url).first()
        if d is not None:
            d.campaign_id = row.id
            d.decision = "joined" if status is CampaignStatus.ACTIVE else "paused"
            d.rules_json = [r.model_dump(mode="json") for r in rules]
    return ("joined" if status is CampaignStatus.ACTIVE else "paused"), rules


def read_joined_brief(cr: CRSession, sel: Selectors) -> str:
    """The brief of a joined campaign page with its links (read only)."""
    brief = cr.text(sel.brief_container, "the campaign brief")
    return brief_with_links(brief, cr.links(sel.brief_container))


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
    brief_kw: dict[str, Any] | None = None,
) -> str:
    """`brief_kw`: passed to `apply_brief` (tests: document renderer, HTTP client, asset fetcher, assets root).
    Returns the discovery decision: joined, paused, deferred (pace or browser not usable: tomorrow), halted."""
    now = now or utcnow()
    url = detail.listing.url
    compliance.assert_automation_host(url)
    reason = browser.usable()
    if reason is not None:  # tried again by the next discovery run; the operator is never asked to join
        log.info("join of %s deferred: %s", url, reason)
        return "deferred"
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
            seen = cr.first_present([sel.joined_marker, sel.join_button])  # the page renders after load
            if seen is None:  # neither button: application only, ended or closed (2026-12-12): that campaign only
                raise JoinBlocked(cr.no_button_reason(NO_JOIN_BUTTON))
            if seen != sel.joined_marker:
                why = cr.join_blocked()
                if why is not None:
                    raise JoinBlocked(why)
                cr.click(sel.join_button, "Join Campaign button")
                seen = cr.wait_any([sel.joined_marker, sel.join_confirm], "the joined campaign page")
                if seen != sel.joined_marker:  # a confirm dialog came first
                    cr.click(sel.join_confirm, "the join confirm button")
                    cr.wait_any([sel.joined_marker], "the joined campaign page")
            brief = read_joined_brief(cr, sel)
    except JoinBlocked as exc:  # that campaign only: never joined, never retried (join_failed), no halt
        with session_scope(factory) as s:
            pace.finish(s, action_id, "failed", f"join blocked: {exc.reason}"[:500])
        log.info("join of %s skipped: %s", url, exc.reason)
        return "join_failed"
    except StopAutomation as exc:
        with session_scope(factory) as s:
            pace.finish(s, action_id, "halted", str(exc))
        return "halted"
    with session_scope(factory) as s:
        pace.finish(s, action_id, "ok", f"brief {len(brief)} chars")
    try:
        decision, _ = apply_brief(
            settings, factory, detail, brief, claude=claude, pre_join=rules, channels_hint=extraction.channels, now=now,
            **(brief_kw or {}),
        )  # fmt: skip
    except costs.AnthropicOutOfCredit as exc:  # joined, brief not checked: the next run reads it again
        log.warning("brief of %s not read: %s", url, exc)
        return "deferred"
    except RulesError as exc:
        log.warning("brief of %s not read: %s", url, exc)
        with session_scope(factory) as s:
            alerts.raise_alert(
                s, alerts.CAMPAIGN_PAUSED, "crweb",
                f"Joined {detail.listing.title} but could not read its brief yet; I'll read it again by myself on "
                "the next check. Nothing for you to do.",
            )  # fmt: skip
        return "deferred"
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
