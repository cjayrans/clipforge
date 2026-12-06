"""A scripted stand-in for a Playwright page/context: screens keyed by URL, each with its elements (selector ->
text), frames, and what a click on an element leads to. No browser is ever started in tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from clipforge.crweb.browser import Selectors


@dataclass
class Screen:
    url: str
    elements: dict[str, str] = field(default_factory=dict)
    frames: list[str] = field(default_factory=list)
    clicks: dict[str, str] = field(default_factory=dict)  # selector -> name of the next screen
    links: list[tuple[str, str]] = field(default_factory=list)  # (text, href) of the page's links
    disabled: set[str] = field(default_factory=set)  # selectors of elements shown greyed out


class FakeLocator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> FakeLocator:
        return self

    def count(self) -> int:
        return 1 if self.selector in self.page.screen.elements else 0

    def click(self, *, timeout: float | None = None) -> None:
        self.page.actions.append(("click", self.selector))
        nxt = self.page.screen.clicks.get(self.selector)
        if nxt is not None:
            self.page.screen = self.page.screens[nxt]

    def fill(self, value: str, *, timeout: float | None = None) -> None:
        self.page.actions.append(("fill", f"{self.selector}={value}"))

    def inner_text(self, *, timeout: float | None = None) -> str:
        return self.page.screen.elements[self.selector]

    def is_enabled(self, *, timeout: float | None = None) -> bool:
        return self.selector not in self.page.screen.disabled

    def evaluate_all(self, script: str) -> list[list[str]]:
        self.page.actions.append(("read_links", self.selector))
        return [[t, h] for t, h in self.page.screen.links] if self.selector.endswith(" a[href]") else []


class FakePage:
    def __init__(self, screens: dict[str, Screen]) -> None:
        self.screens = screens
        self.screen = Screen("about:blank")
        self.actions: list[tuple[str, str]] = []
        self.shots: list[str] = []

    @property
    def url(self) -> str:
        return self.screen.url

    @property
    def frames(self) -> list[Any]:
        return [SimpleNamespace(url=u) for u in self.screen.frames]

    def goto(self, url: str, *, timeout: float | None = None) -> None:
        self.actions.append(("goto", url))
        self.screen = self.screens[url]

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def screenshot(self, *, path: str) -> None:
        self.shots.append(path)
        Path(path).write_bytes(b"png")

    def wait_for_timeout(self, timeout: float) -> None:
        return None


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.pages = [page]
        self.closed = False

    def new_page(self) -> FakePage:
        return self.pages[0]

    def close(self) -> None:
        self.closed = True


SEL = Selectors(
    verified=True,
    login_markers=["text=Sign in"],
    captcha_frames=["hcaptcha.com", "challenges.cloudflare.com"],
    captcha_markers=["text=Verify you are human"],
    join_button="text=Join Campaign",
    joined_marker="text=Submit",
    brief_container="main",
    submit_open="text=Submit",
    submit_url_input="input[type='url']",
    submit_confirm="button[type='submit']",
    submit_success="text=Submitted",
    submissions_url="https://contentrewards.com/c/submissions",
    submission_row="[data-submission-id]",
    rejection_reason="text=Reason",
    signed_in_markers=["text=Earnings"],
)
