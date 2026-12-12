"""One Playwright persistent context on contentrewards.com, with the stop rules of COMPLIANCE invariant 14.

The profile lives in `data/<crweb.profile_dir>` and is logged in once by the operator by hand (`make cr-login`); this
code never types or stores a password and never fills a password field. After every navigation and click the page is
checked: a page off contentrewards.com, a login prompt or a password field, or a CAPTCHA raises `StopAutomation`,
which takes a screenshot to `data/browser/incidents/`, sets the halt flag (cleared only by `cf cr resume`), alerts the
operator and is never retried. A selector that is not on the page raises `StopAutomation` too (unexpected page),
except a signed-in campaign page that shows neither Join Campaign nor Submit clip: that closes only that campaign
(`SubmitBlocked` / `JoinBlocked`, Carson 2026-12-12), like a greyed-out button.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]
from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.db import FlagRow, session_scope, utcnow
from clipforge.review import alerts
from clipforge.schemas import hosted_on

HALT_FLAG = "cr_automation_halted"


class StopAutomation(RuntimeError):
    def __init__(self, kind: str, detail: str) -> None:
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}")


class SubmitBlocked(RuntimeError):
    """The campaign page is the expected one, but its Submit button is disabled (e.g. out of budget, paused by the
    brand). A campaign-level stop, not a halt: that campaign gets no more posts, automation goes on for the rest."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class JoinBlocked(SubmitBlocked):
    """The campaign page is the expected, signed-in one, but its Join button is disabled (full, closed, out of
    budget). A campaign-level stop like SubmitBlocked: that campaign is not joined, automation goes on."""


# Words of the notice Content Rewards shows next to a disabled Submit button (seen 2026-12-06: "This campaign is out
# of budget. Scheduled payouts still go out..."). Generic: no campaign data.
BLOCK_WORDS = ("budget", "paused", "ended", "closed", "no longer", "not accepting", "full", "limit")


NO_REASON = "the Submit clip button is greyed out"
NO_JOIN_BUTTON = "the campaign page has no Join Campaign button (application only, ended or closed)"
NO_SUBMIT_BUTTON = "the campaign page has no Submit clip button (ended or closed)"
# A page with neither button that reads like an error page is not a closed campaign: halt (invariant 14).
PAGE_ERROR_WORDS = (
    "something went wrong", "not found", "could not be found", "couldn't be found", "does not exist", "doesn't exist",
    "404", "application error", "an error occurred", "try again", "exception",
)  # fmt: skip
NO_BUTTON_FLAG = "cr_no_button_day"  # value: the operator-tz date a campaign was closed for showing no button
OUT_OF_BUDGET = ("out of budget", "no budget", "budget is spent", "budget spent", "budget exhausted", "budget reached")


def block_reason(main_text: str) -> str:
    """The first line of the page that explains why submitting is off, else a plain fallback."""
    lines = [x.strip() for x in main_text.splitlines() if len(x.strip()) > 20]  # sentences, not status chips
    for word in BLOCK_WORDS:  # most telling first: "budget" before "paused"
        for line in lines:
            if word in line.lower():
                return line.split(". ")[0].rstrip(".")[:160]
    return NO_REASON


class Locator(Protocol):
    def count(self) -> int: ...
    def click(self, *, timeout: float | None = None) -> None: ...
    def fill(self, value: str, *, timeout: float | None = None) -> None: ...
    def inner_text(self, *, timeout: float | None = None) -> str: ...
    def is_enabled(self, *, timeout: float | None = None) -> bool: ...
    @property
    def first(self) -> Locator: ...


class Page(Protocol):
    @property
    def url(self) -> str: ...
    @property
    def frames(self) -> list[Any]: ...
    def goto(self, url: str, *, timeout: float | None = None) -> Any: ...
    def locator(self, selector: str) -> Locator: ...
    def screenshot(self, *, path: str) -> Any: ...
    def wait_for_timeout(self, timeout: float) -> None: ...


@dataclass(frozen=True)
class Selectors:
    verified: bool
    login_markers: list[str]
    captcha_frames: list[str]
    captcha_markers: list[str]
    join_button: str
    joined_marker: str
    brief_container: str
    submit_open: str
    submit_url_input: str
    submit_confirm: str
    submit_success: str
    submissions_url: str
    submission_row: str
    rejection_reason: str
    # Elements only a signed-in session shows (the account sidebar). Optional: older files lack it.
    signed_in_markers: list[str] = field(default_factory=list)
    # Optional steps: a confirm button in a dialog after "Join Campaign" (clicked only if it shows up), and the
    # "I've read the requirements" checkbox of the submit form. Empty = no such step.
    join_confirm: str = ""
    submit_accept: str = ""
    # Shown while the campaign page is still loading its status and action button (seen 2026-12-09: a "Checking
    # status..." chip and a "Loading" button where Join Campaign appears). A page showing one is never read as a
    # campaign without buttons.
    loading_markers: list[str] = field(
        default_factory=lambda: ["text=Checking status >> visible=true", "text=/^Loading$/ >> visible=true"]
    )

    @classmethod
    def load(cls, path: Path) -> Selectors:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(**{k: raw[k] for k in cls.__dataclass_fields__ if k in raw})


def halted(session: Session) -> str | None:
    flag = session.get(FlagRow, HALT_FLAG)
    return flag.value if flag is not None else None


def resume(session: Session) -> bool:
    flag = session.get(FlagRow, HALT_FLAG)
    if flag is None:
        return False
    session.delete(flag)
    session.flush()
    return True


def check_page(page: Page, sel: Selectors) -> None:
    """Invariant 14: stop on a page off contentrewards.com, a login prompt or password field, or a CAPTCHA."""
    url = page.url or ""
    if url and not url.startswith("about:") and hosted_on(url) != "contentrewards":
        raise StopAutomation("unexpected_page", f"left contentrewards.com for {urlsplit(url).netloc}")
    if "/login" in urlsplit(url).path or "/signin" in urlsplit(url).path:
        raise StopAutomation("login_prompt", "the session is logged out (login page)")
    if page.locator("input[type='password']").count() > 0:
        raise StopAutomation("login_prompt", "a password field is on the page")
    for frame in page.frames:
        furl = str(getattr(frame, "url", "") or "")
        if any(c in furl for c in sel.captcha_frames):
            raise StopAutomation("captcha", f"CAPTCHA frame {urlsplit(furl).netloc}")
    for marker in sel.captcha_markers:
        if page.locator(marker).count() > 0:
            raise StopAutomation("captcha", f"CAPTCHA on the page ({marker})")
    for marker in sel.login_markers:
        if page.locator(marker).count() > 0:
            raise StopAutomation("login_prompt", f"login prompt on the page ({marker})")


def on_site_page(page: Page) -> bool:
    """A contentrewards.com page other than the login page."""
    url = page.url or ""
    if not url.startswith("http") or hosted_on(url) != "contentrewards":
        return False
    path = urlsplit(url).path
    return "/login" not in path and "/signin" not in path


def logged_in(page: Page, sel: Selectors) -> bool:
    """A contentrewards.com page of a signed-in session: every signed-in marker (the account sidebar) is there. The
    signed-in dashboard still holds a hidden sign-in link (2026-12-03), so the absence of one proves nothing; without
    configured markers it falls back to that absence."""
    if not on_site_page(page):
        return False
    if sel.signed_in_markers:
        return all(page.locator(m).count() > 0 for m in sel.signed_in_markers)
    return not any(page.locator(m).count() > 0 for m in sel.login_markers)


ContextFactory = Callable[[Path, bool], Any]  # (profile dir, headless) -> context with .pages / .new_page() / .close()


def state_path(profile: Path) -> Path:
    """Cookies saved after the operator's login, next to the profile. Chromium drops session cookies (no expiry)
    when the browser closes, so the profile alone does not keep a Content Rewards login; this file does."""
    return profile.parent / "cr-state.json"


def save_state(ctx: Any, profile: Path) -> Path:
    path = state_path(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    ctx.storage_state(path=str(path))
    os.chmod(path, 0o600)
    return path


def restore_state(ctx: Any, profile: Path) -> int:
    """Add the saved cookies (session cookies included) to a freshly opened context; returns how many."""
    path = state_path(profile)
    if not path.is_file():
        return 0
    cookies = json.loads(path.read_text(encoding="utf-8")).get("cookies", [])
    if cookies:
        ctx.add_cookies(cookies)
    return len(cookies)


def playwright_context(profile: Path, headless: bool) -> Any:  # pragma: no cover - real browser
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    ctx = pw.chromium.launch_persistent_context(str(profile), headless=headless, locale="en-US")
    setattr(ctx, "_clipforge_pw", pw)  # noqa: B010 - stopped in Browser.open's finally
    restore_state(ctx, profile)
    return ctx


@dataclass
class CRSession:
    """One browser session: navigate and act like a person (random pauses), check every page."""

    page: Page
    sel: Selectors
    delay_s: tuple[float, float]
    timeout_ms: float
    sleep: Callable[[float], None] = time.sleep
    rng: random.Random = field(default_factory=random.Random)
    log: list[str] = field(default_factory=list)
    # Called before a campaign is closed for showing neither button (Browser: at most one a day, else a halt).
    on_no_button: Callable[[str], None] | None = None
    expected_path: str | None = None  # the path last asked for with goto (the campaign page)

    def pause(self) -> None:
        self.sleep(self.rng.uniform(*self.delay_s))

    def goto(self, url: str) -> None:
        compliance.assert_automation_host(url)
        self.pause()
        self.expected_path = urlsplit(url).path
        self.page.goto(url, timeout=self.timeout_ms)
        self.log.append(f"goto {urlsplit(url).path}")
        check_page(self.page, self.sel)

    def present(self, selector: str) -> bool:
        return self.page.locator(selector).count() > 0

    def require(self, selector: str, what: str) -> Locator:
        loc = self.page.locator(selector)
        if loc.count() == 0:
            raise StopAutomation("unexpected_page", f"{what} not found ({selector})")
        return loc.first

    def click(self, selector: str, what: str) -> None:
        self.pause()
        self.require(selector, what).click(timeout=self.timeout_ms)
        self.log.append(f"click {what}")
        check_page(self.page, self.sel)

    def fill(self, selector: str, value: str, what: str) -> None:
        if "password" in selector.lower():
            raise ComplianceError(14, "the browser never fills a password field")
        self.pause()
        self.require(selector, what).fill(value, timeout=self.timeout_ms)
        self.log.append(f"fill {what}")
        check_page(self.page, self.sel)

    def enabled(self, selector: str, what: str) -> bool:
        """Read only: the element is there and not disabled."""
        return bool(self.require(selector, what).is_enabled(timeout=self.timeout_ms))

    def submit_blocked(self) -> str | None:
        """On a campaign page: why Submit is off (the page's own notice), or None when it is on. Only on a signed-in
        page (a signed-out page also shows Join: that is a halt, invariant 14), and only with a notice that says why
        (a greyed-out button with no reason may be a page still loading: a halt too)."""
        if not logged_in(self.page, self.sel):
            raise StopAutomation("login_prompt", "the campaign page is not signed in")
        seen = self.first_present([self.sel.submit_open, self.sel.join_button])  # the page renders after load
        if seen is None:  # neither button (2026-12-12): that campaign only, if it is surely its rendered page
            return self.no_button_reason(NO_SUBMIT_BUTTON)
        if not self.present(self.sel.submit_open):
            return "not joined on Content Rewards"
        if self.enabled(self.sel.submit_open, "the Submit button"):
            return None
        reason = self.page_reason(NO_REASON)
        if reason == NO_REASON:
            raise StopAutomation("unexpected_page", "Submit clip is greyed out and the page says no reason")
        return reason

    def page_reason(self, fallback: str) -> str:
        """The campaign page's own line saying why it takes no action (budget, closed, ended…), else `fallback`."""
        try:
            text = self.text(self.sel.brief_container, "the campaign page")
        except StopAutomation:
            text = ""
        reason = block_reason(text)
        return fallback if reason == NO_REASON else reason

    def no_button_reason(self, fallback: str) -> str:
        """The page shows neither Join Campaign nor Submit clip (application only, ended, closed). That closes only
        that campaign (Carson 2026-12-12: one such page halted all auto-submits for 3 days), and only when the page is
        surely that campaign's rendered, signed-in page: signed-in markers configured and all shown, the URL still
        the campaign's, its main text there and not an error page, and no other campaign closed this way today
        (renamed buttons would close every campaign one by one). Anything else halts (invariant 14)."""
        if not self.sel.signed_in_markers:
            raise StopAutomation("unexpected_page", "no Join or Submit button, and no signed-in markers are configured")
        if not logged_in(self.page, self.sel):
            raise StopAutomation("login_prompt", "the campaign page is not signed in")
        if self.loading():  # never a closed campaign: the page did not finish loading
            raise StopAutomation("unexpected_page", "the campaign page was still loading after a minute")
        here = urlsplit(self.page.url or "").path.rstrip("/")
        if self.expected_path is None or here != self.expected_path.rstrip("/"):
            moved = f"no Join or Submit button, and the page moved to {here or 'blank'}"
            raise StopAutomation("unexpected_page", moved)
        text = self.text(self.sel.brief_container, "the campaign page text").strip()  # missing: unexpected_page
        if not text:
            raise StopAutomation("unexpected_page", "no Join or Submit button, and the campaign page is empty")
        if any(w in text.lower() for w in PAGE_ERROR_WORDS):
            raise StopAutomation("unexpected_page", "no Join or Submit button, and the page reads like an error page")
        if self.on_no_button is not None:
            self.on_no_button(fallback)
        reason = block_reason(text)
        return fallback if reason == NO_REASON else reason

    def join_blocked(self) -> str | None:
        """On a signed-in campaign page not joined yet: why Join is off (the page's notice, or a plain fallback), or
        None when it can be clicked. A greyed-out Join closes only that campaign (full, out of budget, closed): no
        click, no halt (2026-12-08: one closed campaign halted all automation for a day and a half). A signed-out page
        still halts after the click (the sign-in prompt it leads to, invariant 14)."""
        if self.enabled(self.sel.join_button, "the Join Campaign button"):
            return None
        return self.page_reason("the Join Campaign button is greyed out")

    def text(self, selector: str, what: str) -> str:
        return self.require(selector, what).inner_text(timeout=self.timeout_ms)

    def links(self, selector: str) -> list[tuple[str, str]]:
        """(text, href) of every link inside `selector`: read only (no click). innerText drops hrefs, and a brief's
        reference materials (requirement doc, the streamer's channel, the assets folder) are links."""
        loc: Any = self.page.locator(f"{selector} a[href]")
        try:
            data = loc.evaluate_all("els => els.map(e => [(e.innerText || '').trim(), e.href])")
        except Exception:  # noqa: BLE001 - no links readable: the brief text alone is checked
            return []
        out = []
        for item in data or []:
            text, href = (str(item[0]), str(item[1])) if len(item) == 2 else ("", "")
            if href.startswith(("http://", "https://")) and (text, href) not in out:
                out.append((text, href))
        return out

    def wait_any(self, selectors: list[str], what: str, *, seconds: float = 20.0) -> str:
        """Wait (page time, no extra pause) until one of `selectors` is on the page; returns it. Otherwise the page is
        unexpected: StopAutomation."""
        wanted = [x for x in selectors if x]
        for _ in range(max(1, int(seconds * 2))):
            for selector in wanted:
                if self.present(selector):
                    return selector
            self.page.wait_for_timeout(500)
        check_page(self.page, self.sel)
        raise StopAutomation("unexpected_page", f"{what} not found ({' | '.join(wanted)})")

    def loading(self) -> bool:
        return any(self.present(m) for m in self.sel.loading_markers)

    def first_present(
        self, selectors: list[str], *, seconds: float = 20.0, loading_grace_s: float = 40.0
    ) -> str | None:
        """Wait (page time, no extra pause) until one of `selectors` is on the page; returns it, or None when none
        showed up. While the page still shows a loading marker the wait goes on up to `loading_grace_s` more
        (2026-12-09: the page was read before its Join button had rendered). The page is checked (invariant 14)
        either way."""
        wanted = [x for x in selectors if x]
        ticks = max(1, int(seconds * 2))
        extra = int(loading_grace_s * 2)
        i = 0
        while True:
            for selector in wanted:  # checked once more after every wait, the last one included
                if self.present(selector):
                    return selector
            if i >= ticks and not (extra > 0 and self.loading()):
                break
            self.page.wait_for_timeout(500)
            if i >= ticks:
                extra -= 1
            i += 1
        check_page(self.page, self.sel)
        return None

    def wait_gone(self, selector: str, what: str, *, seconds: float = 20.0) -> None:
        for _ in range(max(1, int(seconds * 2))):
            if not self.present(selector):
                check_page(self.page, self.sel)
                return
            self.page.wait_for_timeout(500)
        raise StopAutomation("unexpected_page", f"{what} did not happen ({selector} still on the page)")


@contextlib.contextmanager
def session_lock(path: Path) -> Iterator[None]:
    """One browser session at a time (worker jobs and CLI commands share the profile)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StopAutomation("busy", "another Content Rewards browser session is running") from exc
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


class Browser:
    """Opens `CRSession`s on the persistent profile; turns StopAutomation into the halt flag, an incident screenshot
    and an operator alert."""

    def __init__(
        self,
        settings: Settings,
        factory: sessionmaker[Session],
        *,
        context_factory: ContextFactory = playwright_context,
        selectors: Selectors | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.factory = factory
        self.cfg = settings.app.crweb
        self.context_factory = context_factory
        self.sel = selectors or Selectors.load(Path(self.cfg.selectors_path))
        self.sleep = sleep
        self.profile = settings.data_dir / self.cfg.profile_dir
        self.incidents = settings.data_dir / "browser" / "incidents"

    def usable(self) -> str | None:
        """Why automation may not run now, or None."""
        if not self.cfg.enabled:
            return "crweb.enabled is false"
        if not self.sel.verified:
            return "config/crweb_selectors.yaml is not verified yet"
        if not self.profile.is_dir():
            return "no logged-in browser profile (run make cr-login)"
        with session_scope(self.factory) as s:
            reason = halted(s)
        return f"automation halted: {reason} (cf cr resume)" if reason else None

    @contextlib.contextmanager
    def open(self, *, headless: bool | None = None) -> Iterator[CRSession]:
        with session_lock(self.settings.data_dir / "browser" / ".lock"):
            ctx = self.context_factory(self.profile, self.cfg.headless if headless is None else headless)
            try:
                page = ctx.pages[0] if getattr(ctx, "pages", None) else ctx.new_page()
                cr = CRSession(page, self.sel, self.cfg.delay_s, self.cfg.nav_timeout_s * 1000, sleep=self.sleep,
                               on_no_button=self._no_button_today)  # fmt: skip
                try:
                    yield cr
                except SubmitBlocked:
                    raise  # a campaign-level stop: no halt, no incident
                except StopAutomation as exc:
                    self._incident(page, exc)
                    raise
                except Exception as exc:  # a timeout, a detached element, a refused action: unexpected, stop for good
                    stop = StopAutomation("unexpected_page", f"{type(exc).__name__}: {exc}"[:300])
                    self._incident(page, stop)
                    raise stop from exc
            finally:
                with contextlib.suppress(Exception):
                    ctx.close()
                pw = getattr(ctx, "_clipforge_pw", None)
                if pw is not None:
                    with contextlib.suppress(Exception):
                        pw.stop()

    def _no_button_today(self, reason: str) -> None:
        """At most one campaign a day is closed for showing neither button; a second one halts: the buttons may have
        been renamed (selector drift), which would otherwise close every campaign one by one."""
        day = utcnow().astimezone(self.settings.app.tz).date().isoformat()
        with session_scope(self.factory) as s:
            flag = s.get(FlagRow, NO_BUTTON_FLAG)
            if flag is not None and flag.value == day:
                raise StopAutomation(
                    "unexpected_page",
                    "a second campaign page today shows neither Join Campaign nor Submit clip: the buttons may have "
                    "changed (check with cf cr inspect)",
                )
            if flag is None:
                s.add(FlagRow(key=NO_BUTTON_FLAG, value=day))
            else:
                flag.value = day

    def _incident(self, page: Page, exc: StopAutomation) -> None:
        self.incidents.mkdir(parents=True, exist_ok=True)
        shot = self.incidents / f"{utcnow():%Y%m%dT%H%M%S}-{exc.kind}.png"
        with contextlib.suppress(Exception):
            page.screenshot(path=str(shot))
        with session_scope(self.factory) as s:
            if halted(s) is None:
                s.add(FlagRow(key=HALT_FLAG, value=f"{exc.kind}: {exc.detail}"[:500]))
            alerts.raise_alert(
                s, alerts.CR_AUTOMATION_HALTED, "crweb",
                f"Content Rewards automation stopped ({exc.kind}): {exc.detail}. Nothing will be retried. "
                f"Screenshot: {shot.name}. Fix it in the browser profile (make cr-login), then cf cr resume.",
            )  # fmt: skip
