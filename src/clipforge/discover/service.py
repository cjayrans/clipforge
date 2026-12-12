"""Nightly campaign discovery (worker job `campaign_discovery`, and `cf discover run [--dry-run]`).

1. Read the public directory pages (`discovery.directory_urls`) and screen each card: niche, per-view campaign, no
   application, a platform we post to, rate and budget-left thresholds (`discover/filter.py`).
2. For every new or changed campaign (no count limit; Sonnet spend capped at `discovery.rules_cap_usd_per_day`,
   Carson 2026-12-06): read the campaign page, extract every
   visible rule (Sonnet, `discover/rules.py`), decide each verdict in code (`discover/verdict.py`), and check that it
   is stream clipping, accepting clips and well paid on our platforms.
3. A campaign with any unsupported or unclear rule is skipped and its rules go to the rule-gap log (stage pre_join).
   One where every visible rule is supported is joined by the paced browser (crweb/join.py re-checks the full brief
   after joining). When the browser can't join right now it is `deferred` and the next run tries again: the operator
   is never asked to join or paste a brief (Carson 2026-12-08).

A dry run reads the same pages and runs the same checks (Sonnet spend is real and recorded), but writes no discovery
rows or gaps, joins nothing and sends nothing; it returns the report.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.db import CampaignRow, DiscoveredCampaignRow, session_scope, utcnow
from clipforge.discover import gaps, recheck
from clipforge.discover.directory import (
    Detail,
    DirectoryClient,
    DirectoryError,
    Listing,
    name_from_title,
    next_page_url,
    parse_detail,
    parse_directory,
    twitch_logins,
)
from clipforge.discover.docs import Doc, Renderer, append_docs, doc_links, headless_text, read_docs
from clipforge.discover.filter import NOT_NICHE, best_rate, screen_detail, screen_listing
from clipforge.discover.recheck import Rechecker
from clipforge.discover.rules import Extraction, RulesError, extract_rules
from clipforge.discover.verdict import JudgeContext, blocking_before_join, judge_all
from clipforge.ingest.twitch_helix import HelixClient, HelixError
from clipforge.rank.claude_client import ClaudeClient
from clipforge.rank.profile import ProfileError, load_profile
from clipforge.review import alerts
from clipforge.schemas import CampaignRule, Platform

log = logging.getLogger(__name__)

RECHECK_DAYS = 7
RULES_STAGE = "discovery_rules"  # cost-ledger stage of rule checks (daily cap)
# Never checked or joined again by discovery (the operator decides what happens next).
DONE_DECISIONS = frozenset({"joined", "paused", "registered", "join_failed"})  # "halted"/"deferred": tried again

Joiner = Callable[[Detail, list[CampaignRule], Extraction], str]  # returns the decision


@dataclass
class Checked:
    listing: Listing
    decision: str  # filtered | known | skipped | would_join | joined | paused | join_button | error
    reasons: list[str] = field(default_factory=list)
    rules: list[CampaignRule] = field(default_factory=list)
    kind: str = ""
    rate: float | None = None
    deferred: list[CampaignRule] = field(default_factory=list)  # checked after joining
    note: str = ""  # why it counts as the niche when its text doesn't say so (the streamer plays the game)


@dataclass
class DiscoveryReport:
    started_at: datetime
    dry_run: bool
    listings: int = 0
    items: list[Checked] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    rechecks: list[str] = field(default_factory=list)  # paused campaigns re-checked after a capability release

    def by(self, *decisions: str) -> list[Checked]:
        return [c for c in self.items if c.decision in decisions]

    def summary(self) -> str:
        joined = self.by("joined", "join_button", "would_join")
        return (
            f"Discovery: {self.listings} campaigns listed, {len(self.by('skipped')) + len(joined)} checked, "
            f"{len(self.by('skipped'))} skipped for rules, "
            f"{len(joined)} {'would be joined' if self.dry_run else 'to join'}"
            + (f"; {len(self.errors)} error(s)" if self.errors else "")
            + ("".join(f"\nRe-checked: {r}" for r in self.rechecks))
        )

    def markdown(self) -> str:
        lines = [
            f"# Discovery {'dry run ' if self.dry_run else ''}{self.started_at:%Y-%m-%d %H:%M} UTC",
            "",
            self.summary(),
            "",
        ]
        for c in self.items:
            if c.decision in ("filtered", "known"):
                continue
            rate = f"${c.rate:.2f}/1K" if c.rate is not None else "rate ?"
            left = c.listing.budget_left_pct
            lines += [
                f"## {c.listing.title}",
                "",
                f"{c.listing.url} · {rate} · {left or 0:.0f}% budget left · {c.listing.creators or 0} creators · "
                f"{c.kind or '?'} · **{c.decision.replace('_', ' ')}**",
                "",
            ]
            if c.reasons:
                lines += [f"- {r}" for r in c.reasons] + [""]
            if c.deferred:
                lines += [f"- checked after joining: {r.text[:100]} ({r.why})" for r in c.deferred] + [""]
            if c.rules:
                lines += ["| verdict | category | capability | rule | why |", "|---|---|---|---|---|"]
                for r in c.rules:
                    text = r.text.replace("|", "/").replace("\n", " ")[:160]
                    why = r.why.replace("|", "/")
                    lines.append(f"| {r.verdict.value} | {r.category.value} | {r.capability or '-'} | {text} | {why} |")
                lines.append("")
        filtered = self.by("filtered")
        if filtered:
            lines += ["## Filtered before the rule check", ""]
            lines += [f"- {c.listing.title}: {'; '.join(c.reasons)}" for c in filtered]
        if self.errors:
            lines += ["", "## Errors", ""] + [f"- {e}" for e in self.errors]
        return "\n".join(lines) + "\n"


HIDDEN_NOTICE_RE = re.compile(
    r"visible once you join|join to (?:unlock|see)|hidden until (?:you )?join|unlock .{0,40}(?:requirement|file|rule)",
    re.I,
)


def is_hidden_notice(text: str) -> bool:
    """The public page's notice that requirements/files show only after joining is not a rule: those requirements
    are checked after joining (crweb/join.py), where an unsupported one pauses the campaign."""
    return bool(HIDDEN_NOTICE_RE.search(text))


def judge_context(
    settings: Settings,
    detail: Detail,
    *,
    page_text: str | None = None,
    docs: Sequence[Doc] = (),
    confirmed: frozenset[str] = frozenset(),
    overlay_ok: bool | None = None,
    overlay_problem: str = "",
) -> JudgeContext:
    app = settings.app
    acct = app.account_sets[app.discovery.account_set or next(iter(app.account_sets))]
    lo, hi = 12.0, 45.0
    skips: frozenset[str] = frozenset()
    if app.discovery.moment_profile:
        try:
            profile = load_profile(app.discovery.moment_profile)
            lo, hi = profile.window.min_s, profile.window.max_s
            skips = frozenset(r.id for r in profile.skip_rules)
        except ProfileError:
            pass
    per_evening = max(len(app.slots.weekdays), len(app.slots.saturday), len(app.slots.sunday))
    return JudgeContext(
        page_text=page_text if page_text is not None else detail.page_text,
        docs_read=frozenset(d.key for d in docs if d.ok),
        docs_failed=tuple(f"{d.url}: {d.error}" for d in docs if not d.ok),
        confirmed=confirmed,
        overlay_ok=overlay_ok,
        overlay_problem=overlay_problem,
        our_platforms=list(acct.platforms),
        facts=acct.facts,
        min_clip_s=lo,
        max_clip_s=hi,
        submit_minutes=app.submission_window_minutes,
        posts_per_evening=per_evening,
        skip_rules=skips,
        niche_games=tuple(n for n in (app.discovery.twitch_game or "", *app.discovery.niche_keywords) if n),
    )


def page_for_model(detail: Detail) -> str:
    """What the rule model reads (the same text its quotes are checked against)."""
    return detail.page_text


UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _known(session: Session, url: str) -> bool:
    """Already registered: the same page, or the same campaign id in any of its links (a campaign joined on the
    Whop-hosted experience has the same UUID in its whop.com link as on contentrewards.com)."""
    m = UUID_RE.search(url)
    conds = [CampaignRow.url == url, CampaignRow.source_page_url == url]
    if m:
        like = f"%{m.group(0).lower()}%"
        conds += [
            CampaignRow.url.ilike(like),
            CampaignRow.submission_url.ilike(like),
            CampaignRow.source_page_url.ilike(like),
        ]
    return session.scalars(select(CampaignRow.id).where(or_(*conds))).first() is not None


def _prior(session: Session, url: str) -> DiscoveredCampaignRow | None:
    return session.scalars(select(DiscoveredCampaignRow).where(DiscoveredCampaignRow.url == url)).first()


NOT_PLAYING = "streamer doesn't play"  # reason prefix of a streamer campaign whose channels don't play the game
MAX_LOGINS = 3  # Twitch channels checked per campaign
POOL_RANK = 1.0  # where a pool sorts among per-view rates when choosing what to check first


class GameCheck:
    """Does a streamer campaign's Twitch channel play the niche game (`discovery.twitch_game`)? Get Clips over the last
    `game_share_days`: at least `game_share_min_pct` % of the viewer clips in that category. A campaign found not
    playing is checked again only after `game_check_hours` (the directory is read every 2 hours): the check time is
    kept in the stored reason."""

    def __init__(self, settings: Settings, helix: HelixClient | None | Literal["auto"], now: datetime) -> None:
        self.cfg = settings.app.discovery
        self.now = now
        self.helix = HelixClient.from_settings(settings) if helix == "auto" else helix
        self._game_id: str | None = None
        self._shares: dict[str, tuple[float, int] | None] = {}

    def game_id(self) -> str | None:
        if self._game_id is None and self.helix is not None and self.cfg.twitch_game:
            self._game_id = self.helix.game_id(self.cfg.twitch_game)
        return self._game_id

    def share(self, login: str) -> tuple[float, int] | None:
        if login not in self._shares:
            gid = self.game_id()
            assert self.helix is not None
            assert gid is not None
            since = self.now - timedelta(days=self.cfg.game_share_days)
            self._shares[login] = self.helix.game_share(login, gid, since=since, until=self.now)
        return self._shares[login]

    def plays(
        self, lst: Listing, prior: DiscoveredCampaignRow | None, directory: DirectoryClient
    ) -> tuple[bool, str, Detail | None]:
        """(plays, why, the campaign page when it was read to find the channel)."""
        game = self.cfg.twitch_game or ""
        checked = checked_at(prior.reason) if prior is not None and prior.reason.startswith(NOT_PLAYING) else None
        fresh = timedelta(hours=self.cfg.game_check_hours)
        if prior is not None and checked is not None and self.now - checked < fresh:
            return False, prior.reason, None
        if self.helix is None:
            return False, "not the niche (no Twitch credentials to check the streamer's game)", None
        logins = twitch_logins(lst.description)
        detail: Detail | None = None
        if not logins:
            try:
                detail = parse_detail(directory.get(lst.url), lst)
            except Exception as exc:  # noqa: BLE001 - treated as not the niche this time
                return False, f"not the niche (page not read: {type(exc).__name__})", None
            logins = twitch_logins(detail.page_text + " " + " ".join(detail.links))
        if not logins and self.helix is not None:  # "Clip X's Twitch streams" with no link: X's exact channel name
            name = name_from_title(lst.title)
            try:
                found = self.helix.search_login(name) if name else None
            except HelixError as exc:
                return False, f"not the niche (Twitch search failed: {exc})"[:300], None
            logins = [found] if found else []
        if not logins:
            return False, f"{NOT_PLAYING} {game} {self.stamp()}: no Twitch channel linked or named", None
        seen: list[str] = []
        try:
            if self.game_id() is None:
                return False, f"not the niche (Twitch has no category {game!r})", None
            for login in logins[:MAX_LOGINS]:
                got = self.share(login)
                if got is None:
                    continue
                pct, n = got[0] * 100, got[1]
                seen.append(f"{login} {pct:.0f}% of {n} clips")
                if n and pct >= self.cfg.game_share_min_pct:
                    days = self.cfg.game_share_days
                    return True, f"{login} plays {game} ({pct:.0f}% of {n} clips in {days} days)", detail
        except HelixError as exc:
            return False, f"not the niche (Twitch check failed: {exc})"[:300], None
        return False, f"{NOT_PLAYING} {game} {self.stamp()}: {', '.join(seen) or 'channel not found'}"[:500], None

    def stamp(self) -> str:
        return f"(checked {self.now.astimezone(UTC):%Y-%m-%d %H:%M} UTC)"


CHECKED_RE = re.compile(r"\(checked (\d{4}-\d\d-\d\d \d\d:\d\d) UTC\)")


def checked_at(reason: str) -> datetime | None:
    m = CHECKED_RE.search(reason)
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=UTC) if m else None


def run_discovery(
    settings: Settings,
    factory: sessionmaker[Session],
    *,
    dry_run: bool = False,
    directory: DirectoryClient | None = None,
    claude: ClaudeClient | None = None,
    joiner: Joiner | None = None,
    now: datetime | None = None,
    doc_render: Renderer | None = headless_text,
    rechecker: Rechecker | None = None,
    sleep: Callable[[float], None] = time.sleep,
    helix: HelixClient | None | Literal["auto"] = "auto",
) -> DiscoveryReport:
    app = settings.app
    cfg = app.discovery
    now = now or utcnow()
    report = DiscoveryReport(started_at=now, dry_run=dry_run)
    if not dry_run and rechecker is not None:
        report.rechecks = recheck.nightly(factory, rechecker)
    if not cfg.directory_urls:
        report.errors.append("discovery.directory_urls is empty")
        return report
    directory = directory or DirectoryClient(delay_s=cfg.page_delay_s)
    acct = app.account_sets[cfg.account_set or next(iter(app.account_sets))]
    ours: list[Platform] = list(acct.platforms)
    listings: dict[str, Listing] = {}
    for start in cfg.directory_urls:
        url: str | None = start
        for _ in range(cfg.max_pages):  # every page of the directory, not only the first 100 cards (2026-12-08)
            if url is None:
                break
            try:
                html = directory.get(url)
                for lst in parse_directory(html):
                    listings.setdefault(lst.url, lst)
                url = next_page_url(html)
            except (DirectoryError, Exception) as exc:  # noqa: BLE001 - one bad page never stops the others
                report.errors.append(f"{url}: {type(exc).__name__}: {exc}"[:300])
                break
    report.listings = len(listings)
    game_check = GameCheck(settings, helix, now) if cfg.twitch_game else None
    joins_tried = 0
    excluded = [k.lower() for k in cfg.exclude_title_keywords]
    # Best paid first (the daily rule-check cap may stop the run); a pool has no rate, so it ranks by its budget.
    ordered = sorted(
        listings.values(),
        key=lambda x: (-(POOL_RANK if x.is_pool else (x.rate_per_1k or 0.0)), -(x.budget_left_usd or 0.0)),
    )
    for lst in ordered:
        screen = screen_listing(lst, cfg, ours)
        hit = next((k for k in excluded if k in lst.title.lower()), None)
        if hit is not None:
            screen.reasons.append(f"title says {hit!r} (discovery.exclude_title_keywords)")
            screen = type(screen)(False, screen.reasons)
        with session_scope(factory) as s:
            known = _known(s, lst.url)
            prior = _prior(s, lst.url)
        if known or (prior is not None and prior.decision in DONE_DECISIONS):
            why = "already registered" if known else f"already {prior.decision if prior else ''}"
            report.items.append(Checked(lst, "known", [why]))
            continue
        detail: Detail | None = None
        if game_check is not None and screen.reasons == [NOT_NICHE] and lst.category in cfg.streamer_categories:
            # A streamer campaign that never names the game: it counts when the streamer plays it (2026-12-08).
            plays, why, detail = game_check.plays(lst, prior, directory)
            screen = type(screen)(plays, [] if plays else [why])
            if plays:
                lst_note = why
            else:
                detail = None
        else:
            lst_note = ""
        if not screen.ok:
            report.items.append(Checked(lst, "filtered", screen.reasons, rate=lst.rate_per_1k))
            if not dry_run:
                _store(factory, lst, "filtered", "; ".join(screen.reasons), now=now)
            continue
        with session_scope(factory) as s:
            spent = costs.stage_spend(s, RULES_STAGE, since=costs.day_start_utc(now, app.tz))
        if spent >= cfg.rules_cap_usd_per_day:
            report.items.append(
                Checked(lst, "filtered", [f"today's rule-check spend cap (${cfg.rules_cap_usd_per_day:.2f})"])
            )
            continue
        try:
            detail = detail or parse_detail(directory.get(lst.url), lst)
        except Exception as exc:  # noqa: BLE001
            report.errors.append(f"{lst.url}: {type(exc).__name__}: {exc}"[:300])
            report.items.append(Checked(lst, "error", [str(exc)[:200]]))
            continue
        if (
            prior is not None
            and prior.page_hash == detail.rules_hash
            and prior.checked_on is not None
            and prior.checked_on >= (now - timedelta(days=RECHECK_DAYS)).date()
            and prior.decision in ("skipped",)
        ):
            report.items.append(Checked(lst, "skipped", ["unchanged since the last check: " + prior.reason[:200]]))
            continue
        docs = read_docs(doc_links(detail.page_text + "\n" + " ".join(detail.links)), render=doc_render)
        page = append_docs(detail.page_text, docs)
        try:
            claude = claude or ClaudeClient.from_settings(settings, factory)
            with costs.labelled(RULES_STAGE):
                extraction = extract_rules(claude, page, model=cfg.rules_model)
        except RulesError as exc:
            report.errors.append(f"{lst.url}: {exc}"[:300])
            report.items.append(Checked(lst, "error", [str(exc)[:200]]))
            continue
        except costs.AnthropicOutOfCredit as exc:  # alerted once by the client; the rest waits for tomorrow
            report.errors.append(str(exc)[:300])
            break
        visible = [r for r in extraction.rules if not is_hidden_notice(r.text)]
        rules = judge_all(visible, judge_context(settings, detail, page_text=page, docs=docs))
        rate = best_rate(detail, ours)
        reasons = screen_detail(detail, cfg, ours, extraction.kind).reasons
        hard, deferred = blocking_before_join(rules)
        blocked = hard + deferred if hard else hard  # skipped: every non-supported rule is a gap
        reasons += [f"{r.verdict.value}: {r.text[:100]} ({r.why})" for r in hard]
        if not rules:
            reasons.append("no rules could be read from the page")
        decision = "skipped" if reasons else "would_join"
        item = Checked(lst, decision, reasons, rules, extraction.kind, rate, deferred=[] if hard else deferred)
        item.note = lst_note
        report.items.append(item)
        if dry_run:
            continue
        with session_scope(factory) as s:
            if blocked:
                gaps.log_gaps(
                    s, blocked, stage="pre_join", campaign_name=lst.title, campaign_url=lst.url, rate_usd=rate,
                    budget_remaining_usd=lst.budget_left_usd, now=now,
                )  # fmt: skip
        if decision == "would_join" and item.deferred:
            with session_scope(factory) as s:
                gaps.log_gaps(
                    s, item.deferred, stage="deferred", campaign_name=lst.title, campaign_url=lst.url, rate_usd=rate,
                    budget_remaining_usd=lst.budget_left_usd, now=now,
                )  # fmt: skip
        if decision == "would_join":
            if lst.hosted_on == "contentrewards" and app.crweb.enabled and joiner is not None:
                if joins_tried:  # invariant 15: a random few minutes between two joins (Carson 2026-12-06)
                    sleep(pace.join_gap_s(settings))
                joins_tried += 1
                try:
                    item.decision = joiner(detail, rules, extraction)
                except Exception as exc:  # noqa: BLE001 - recorded so the campaign is never joined again by itself
                    item.decision = "join_failed"
                    item.reasons.append(f"join failed: {type(exc).__name__}: {exc}"[:300])
                    report.errors.append(f"{lst.url}: join failed: {type(exc).__name__}")
            else:  # never a manual Join message (Carson 2026-12-08): the next run joins it
                item.decision = "deferred"
        _store(factory, lst, item.decision, ("; ".join(reasons) or item.note)[:2000], rules=rules, detail=detail,
               now=now)  # fmt: skip
    log.info("%s", report.summary())
    joined = [c for c in report.items if c.decision == "joined"]
    if joined and not dry_run:  # Telegram only hears about discovery when something changed for it
        with session_scope(factory) as s:
            for c in joined:
                rate = f" (pays ${c.rate:.2f} per 1,000 views)" if c.rate is not None else ""
                if c.note:  # joined because the streamer plays the game: only those parts get clipped
                    rate += f". {c.note.split(' (')[0]}, so only those parts of the streams get clipped"
                alerts.raise_alert(
                    s, alerts.DISCOVERY, "discovery",
                    f"I joined a new campaign: {c.listing.title}{rate}. Nothing for you to do: its clips will show "
                    "up here for you to approve.",
                )  # fmt: skip
    return report


def _store(
    factory: sessionmaker[Session],
    lst: Listing,
    decision: str,
    reason: str,
    *,
    rules: list[CampaignRule] | None = None,
    detail: Detail | None = None,
    now: datetime,
) -> None:
    with session_scope(factory) as s:
        row = _prior(s, lst.url)
        if row is None:
            row = DiscoveredCampaignRow(url=lst.url, title=lst.title, hosted_on=lst.hosted_on, first_seen_at=now)
            s.add(row)
        row.title = lst.title[:200]
        row.org = lst.org
        row.rate_usd = lst.rate_per_1k
        row.budget_paid_usd = lst.budget_spent_usd
        row.budget_total_usd = lst.budget_total_usd
        row.participants = lst.creators
        row.platforms = list(lst.platforms)
        row.last_seen_at = now
        if row.decision not in ("joined", "registered") or decision in ("paused",):
            row.decision = decision
        row.reason = reason
        if rules is not None:
            row.rules_json = [r.model_dump(mode="json") for r in rules]
            row.checked_on = now.date() if isinstance(now, datetime) else date.today()
        if detail is not None:
            row.page_hash = detail.rules_hash


@dataclass
class OneResult:
    """What `check_and_join` did with one campaign, in plain words for Telegram."""

    decision: str  # joined | paused | skipped | deferred | join_button | halted | join_failed | error | known
    text: str


def check_and_join(
    settings: Settings,
    factory: sessionmaker[Session],
    url: str,
    *,
    anyway: bool = False,
    joiner: Joiner | None,
    directory: DirectoryClient | None = None,
    claude: ClaudeClient | None = None,
    now: datetime | None = None,
    doc_render: Renderer | None = headless_text,
) -> OneResult:
    """Carson asked in Telegram (and tapped Confirm) to check one campaign and join it. Same rule check as the nightly
    run; a campaign with a rule we can't do is skipped unless `anyway` (Carson, 2026-12-06: joining one that turns
    out not to fit is fine; it is then registered PAUSED and never clipped). Pace limits, the paced browser and the
    full-brief check after joining all still apply (invariants 14-16)."""
    from clipforge import compliance
    from clipforge.crweb.join import listing_from_page

    now = now or utcnow()
    url = url.strip().split("?")[0].rstrip("/")
    try:
        compliance.assert_automation_host(url)
    except compliance.ComplianceError:
        return OneResult("error", "That isn't a Content Rewards campaign link, so I can't join it.")
    with session_scope(factory) as s:
        if _known(s, url):
            return OneResult("known", "We already have that campaign.")
    directory = directory or DirectoryClient(delay_s=settings.app.discovery.page_delay_s)
    try:
        html = directory.get(url)
        lst = listing_from_page(html, url)
        if lst is None:
            return OneResult("error", "I couldn't read that campaign page. Check the link.")
        detail = parse_detail(html, lst)
    except Exception as exc:  # noqa: BLE001
        log.warning("check_and_join %s: %s", url, exc)
        return OneResult("error", "I couldn't open that campaign page right now. Try again later.")
    docs = read_docs(doc_links(detail.page_text + "\n" + " ".join(detail.links)), render=doc_render)
    page = append_docs(detail.page_text, docs)
    try:
        claude = claude or ClaudeClient.from_settings(settings, factory)
        with costs.labelled(RULES_STAGE):
            extraction = extract_rules(claude, page, model=settings.app.discovery.rules_model)
    except RulesError as exc:
        log.warning("check_and_join %s: %s", url, exc)
        return OneResult("error", "I couldn't read that campaign's rules right now. Try again later.")
    except costs.AnthropicOutOfCredit:
        return OneResult("error", "The Claude (Anthropic) account is out of credit, so I can't read the rules. Add "
                         "credit at console.anthropic.com, then ask again.")  # fmt: skip
    visible = [r for r in extraction.rules if not is_hidden_notice(r.text)]
    rules = judge_all(visible, judge_context(settings, detail, page_text=page, docs=docs))
    hard, _deferred = blocking_before_join(rules)
    title = lst.title or "that campaign"
    if hard and not anyway:
        why = "; ".join(r.text[:80] for r in hard[:3])
        _store(factory, lst, "skipped", why[:2000], rules=rules, detail=detail, now=now)
        return OneResult(
            "skipped",
            f"I didn't join {title}: it has rules we can't do ({why}). Say \"join it anyway\" if you still want it "
            "(it would be joined but never clipped).",
        )
    if joiner is None or not settings.app.crweb.enabled:
        return OneResult("deferred", "Joining is switched off right now. Ask Claude Code at the laptop.")
    try:
        decision = joiner(detail, rules, extraction)
    except Exception as exc:  # noqa: BLE001
        log.warning("check_and_join %s join failed: %s", url, exc)
        decision = "join_failed"
    if hard and decision == "joined":  # joined anyway: a rule judged unsupported before joining keeps it PAUSED,
        decision = _force_paused(settings, factory, url, hard)  # even if the full brief's read misses it (inv 16)
    _store(factory, lst, decision, "operator asked in Telegram" + (" (anyway)" if anyway else ""), rules=rules,
           detail=detail, now=now)  # fmt: skip
    texts = {
        "joined": f"Joined {title}. Every rule fits, so its streams get clipped from tonight.",
        "paused": f"Joined {title} and read its full brief, but some rules don't fit, so it won't be clipped. "
        "Nothing for you to do.",
        "halted": "Content Rewards showed something unexpected (sign-in or CAPTCHA), so I stopped. Ask Claude Code.",
        "deferred": "I can't join right now; I'll try again by myself within 2 hours. Nothing for you to do.",
        "join_failed": "Joining didn't work this time. Ask Claude Code at the laptop.",
    }
    return OneResult(decision, texts.get(decision, f"Done: {decision}."))


def _force_paused(settings: Settings, factory: sessionmaker[Session], url: str, hard: list[CampaignRule]) -> str:
    from clipforge.crweb.join import _existing
    from clipforge.ingest import registry
    from clipforge.schemas import CampaignStatus

    with session_scope(factory) as s:
        camp = _existing(s, url)
        if camp is None:
            return "paused"
        if camp.status is CampaignStatus.ACTIVE:
            why = "; ".join(r.text[:80] for r in hard[:3])
            registry.set_campaign_status(
                s, settings, camp.id, CampaignStatus.PAUSED, actor="system",
                detail=f"joined anyway from Telegram; rules that don't fit: {why}"[:500],
            )  # fmt: skip
    return "paused"
