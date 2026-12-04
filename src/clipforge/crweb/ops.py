"""Operator commands for the Content Rewards browser: `cf cr login`, `cf cr inspect`, `cf cr resume`."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.console import Console
from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance
from clipforge.config import Settings
from clipforge.crweb import browser as crb
from clipforge.db import make_engine, make_session_factory
from clipforge.discover.directory import Detail
from clipforge.discover.recheck import Rechecker
from clipforge.discover.rules import Extraction
from clipforge.discover.service import Joiner
from clipforge.schemas import CampaignRule

console = Console(highlight=False)
LOGIN_URL = "https://contentrewards.com/login?role=creator"
LOGIN_WAIT_S = 20 * 60


def login(
    settings: Settings,
    context_factory: crb.ContextFactory = crb.playwright_context,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    selectors: crb.Selectors | None = None,
) -> bool:
    """Open the persistent profile in a visible browser on the Content Rewards login page. The operator signs in by
    hand (emailed 6-digit code; Google refuses sign-in from automated browsers); this never fills anything. As soon
    as a signed-in contentrewards.com page shows, the session's cookies are saved (crb.save_state) and the browser
    closes by itself. Gives up after 20 minutes. Inside Docker it needs a display: `make cr-login` starts one,
    reachable at http://localhost:6080 only. Returns True when a signed-in session was saved."""
    profile = settings.data_dir / settings.app.crweb.profile_dir
    profile.mkdir(parents=True, exist_ok=True)
    sel = selectors or crb.Selectors.load(Path(settings.app.crweb.selectors_path))
    with crb.session_lock(settings.data_dir / "browser" / ".lock"):
        ok = _login(profile, sel, context_factory, sleep, clock)
    if ok:
        console.print("[green]Signed in. Session saved; the browser closed by itself. You can close the tab.[/green]")
    else:
        console.print("[red]No signed-in Content Rewards page seen within 20 minutes: nothing saved. "
                      "Run make cr-login again and sign in with the emailed code.[/red]")  # fmt: skip
    return ok


def _site_pages(ctx: Any) -> list[Any]:
    pages = []
    for page in list(getattr(ctx, "pages", []) or []):
        with contextlib.suppress(Exception):  # a page mid-navigation or just closed
            if crb.on_site_page(page):
                pages.append(page)
    return pages


def _signed_in(pages: list[Any], sel: crb.Selectors) -> bool:
    for page in pages:
        with contextlib.suppress(Exception):
            if crb.logged_in(page, sel):
                return True
    return False


def _login(
    profile: Path,
    sel: crb.Selectors,
    context_factory: crb.ContextFactory,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> bool:
    """Waits for a signed-in page. While any contentrewards.com page other than the login page is open, the cookies
    are saved every few seconds and once more before closing, so a sign-in the markers miss is still kept."""
    ctx = context_factory(profile, False)
    saved = False
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(LOGIN_URL)
        console.print(
            "Sign in to Content Rewards in the browser window with the emailed 6-digit code "
            "(not Google). It saves and closes by itself once you are in."
        )
        deadline = clock() + LOGIN_WAIT_S
        next_note = clock() + 30
        while clock() < deadline and ctx.pages:
            pages = _site_pages(ctx)
            if pages:
                with contextlib.suppress(Exception):
                    crb.save_state(ctx, profile)
                    saved = True
                if _signed_in(pages, sel):
                    sleep(3)  # let the site finish setting its cookies
                    crb.save_state(ctx, profile)
                    return True
            if clock() >= next_note:
                next_note = clock() + 30
                urls = [str(getattr(p, "url", ""))[:80] for p in list(getattr(ctx, "pages", []) or [])]
                console.print(f"waiting for a signed-in page; open: {urls}; session saved so far: {saved}")
            sleep(2)
        if saved:
            console.print(
                "[yellow]No signed-in sidebar seen, but a contentrewards.com page was open: its session was "
                "saved. cf cr inspect tells whether it is signed in.[/yellow]"
            )
        return False
    finally:
        try:
            if _site_pages(ctx):
                with contextlib.suppress(Exception):
                    crb.save_state(ctx, profile)
            ctx.close()
        finally:
            pw = getattr(ctx, "_clipforge_pw", None)
            if pw is not None:
                pw.stop()


def inspect(settings: Settings, url: str, out: Path | None = None) -> Path:
    """Read-only: open `url` in the logged-in profile and write its accessibility tree and visible text, to check
    config/crweb_selectors.yaml. No clicks, no typing. Stops like any automation on a login prompt or CAPTCHA, but
    does not set the halt flag."""
    compliance.assert_automation_host(url)
    sel = crb.Selectors.load(Path(settings.app.crweb.selectors_path))
    profile = settings.data_dir / settings.app.crweb.profile_dir
    out = out or settings.data_dir / "browser" / "inspect.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with crb.session_lock(settings.data_dir / "browser" / ".lock"):
        ctx = crb.playwright_context(profile, True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(url, timeout=settings.app.crweb.nav_timeout_s * 1000)
            crb.check_page(page, sel)
            found = {
                k: page.locator(v).count()
                for k, v in vars(sel).items()
                if isinstance(v, str) and v and k != "submissions_url"
            }
            data = {
                "url": page.url,
                "aria": page.locator("body").aria_snapshot(),
                "text": page.locator("body").inner_text()[:20000],
                "selector_matches": found,
            }
        finally:
            ctx.close()
            pw = getattr(ctx, "_clipforge_pw", None)
            if pw is not None:
                pw.stop()
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    console.print(f"wrote {out}: selector matches {data['selector_matches']}")
    return out


def resume(session: Session, settings: Settings) -> None:
    if crb.resume(session):
        console.print("Content Rewards automation resumed (the next join/submit runs normally).")
    else:
        console.print("automation was not halted")


def discover_run(settings: Settings, dry_run: bool = True, out: Path | None = None) -> str:
    """`cf discover run [--dry-run]`."""
    from clipforge.db.migrate import upgrade
    from clipforge.discover.service import run_discovery

    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        factory = make_session_factory(engine)
        joiner = rechecker = None
        if not dry_run and settings.app.crweb.enabled:
            joiner, rechecker = make_joiner(settings, factory), make_rechecker(settings, factory)
        report = run_discovery(settings, factory, dry_run=dry_run, joiner=joiner, rechecker=rechecker)
    finally:
        engine.dispose()
    text = report.markdown()
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    return text


def make_joiner(settings: Settings, factory: sessionmaker[Session]) -> Joiner:
    """The discovery joiner: the paced browser plus Sonnet for the full brief."""
    from clipforge.crweb.join import join_campaign
    from clipforge.rank.claude_client import ClaudeClient

    br = crb.Browser(settings, factory)
    claude = ClaudeClient.from_settings(settings, factory)

    def joiner(detail: Detail, rules: list[CampaignRule], extraction: Extraction) -> str:
        return join_campaign(settings, factory, detail, rules, extraction, browser=br, claude=claude)

    return joiner


def make_rechecker(settings: Settings, factory: sessionmaker[Session]) -> Rechecker:
    """Re-check a joined campaign: paced read of its page (no join click), the full brief checked again."""
    from clipforge.discover.recheck import recheck_campaign
    from clipforge.rank.claude_client import ClaudeClient

    br = crb.Browser(settings, factory)
    claude = ClaudeClient.from_settings(settings, factory)

    def rechecker(campaign_id: int) -> str:
        return recheck_campaign(settings, factory, campaign_id, browser=br, claude=claude)

    return rechecker


def discover_recheck(settings: Settings, campaign_id: int) -> str:
    """`cf discover recheck <campaign id>`."""
    from clipforge.db.migrate import upgrade

    if not settings.app.crweb.enabled:
        return "crweb.enabled is false in config: the browser may not read the joined page."
    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        return make_rechecker(settings, make_session_factory(engine))(campaign_id)
    finally:
        engine.dispose()
