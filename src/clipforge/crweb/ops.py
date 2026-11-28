"""Operator commands for the Content Rewards browser: `cf cr login`, `cf cr inspect`, `cf cr resume`."""

from __future__ import annotations

import json
import time
from pathlib import Path

from rich.console import Console
from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance
from clipforge.config import Settings
from clipforge.crweb import browser as crb
from clipforge.db import make_engine, make_session_factory
from clipforge.discover.directory import Detail
from clipforge.discover.rules import Extraction
from clipforge.discover.service import Joiner
from clipforge.schemas import CampaignRule

console = Console(highlight=False)
LOGIN_URL = "https://contentrewards.com/login?role=creator"
LOGIN_WAIT_S = 20 * 60


def login(settings: Settings) -> None:
    """Open the persistent profile in a visible browser on the Content Rewards login page and wait until the operator
    closes the window (or 20 minutes). The operator types their own credentials; this never fills anything. Inside
    Docker it needs a display: `make cr-login` starts one, reachable at http://localhost:6080 only."""
    profile = settings.data_dir / settings.app.crweb.profile_dir
    profile.mkdir(parents=True, exist_ok=True)
    with crb.session_lock(settings.data_dir / "browser" / ".lock"):
        _login(profile)
    console.print(f"profile saved in {profile} (keep it private: it is a logged-in session)")


def _login(profile: Path) -> None:
    ctx = crb.playwright_context(profile, False)
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(LOGIN_URL)
        console.print("Log in to Content Rewards in the browser window, then close the window.")
        deadline = time.monotonic() + LOGIN_WAIT_S
        while time.monotonic() < deadline and ctx.pages:
            time.sleep(2)
    finally:
        try:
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
                if isinstance(v, str) and k != "submissions_url"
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
        joiner = None
        if not dry_run and settings.app.crweb.enabled:
            joiner = make_joiner(settings, factory)
        report = run_discovery(settings, factory, dry_run=dry_run, joiner=joiner)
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
