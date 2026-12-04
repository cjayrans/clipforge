"""`cf cr login` (2026-12-03: the first login was lost). Content Rewards keeps its sign-in in a session cookie, which
Chromium drops when the browser closes, and the operator closed the noVNC tab rather than the browser inside it. Now
the login notices a signed-in page by itself, saves the cookies to a file and closes; every later session restores
them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from clipforge.config import Settings
from clipforge.crweb import browser as crb
from clipforge.crweb import ops
from tests.crweb.fakes import SEL, FakeContext, FakePage, Screen

LOGIN = ops.LOGIN_URL
HOME = "https://contentrewards.com/c/discover"


class LoginContext(FakeContext):
    def __init__(self, page: FakePage) -> None:
        super().__init__(page)
        self.saved: list[str] = []
        self.added: list[dict[str, Any]] = []

    def storage_state(self, *, path: str) -> None:
        self.saved.append(path)
        Path(path).write_text(json.dumps({"cookies": [{"name": "session", "value": "x", "domain": ".contentrewards.com",
                                                       "path": "/", "expires": -1}]}))  # fmt: skip

    def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.added.extend(cookies)


def _page() -> FakePage:
    return FakePage({
        LOGIN: Screen(LOGIN, elements={"text=Sign in": ""}),
        HOME: Screen(HOME, elements={"text=Earnings": "", "a[href^='/login']": "hidden"}),  # as seen 2026-12-03
        "signed-out": Screen(HOME, elements={"a[href^='/login']": "Sign in", "text=Sign in": ""}),
    })  # fmt: skip


def test_logged_in_reads_the_page() -> None:
    page = _page()
    page.goto(LOGIN)
    assert not crb.logged_in(page, SEL)
    page.screen = page.screens["signed-out"]
    assert not crb.logged_in(page, SEL)
    page.screen = page.screens[HOME]
    assert crb.logged_in(page, SEL)
    page.screen = Screen("https://accounts.google.com/signin")
    assert not crb.logged_in(page, SEL)


def test_login_saves_the_session_and_closes_by_itself_once_signed_in(settings: Settings) -> None:
    page = _page()
    ctx = LoginContext(page)
    ticks = {"n": 0}

    def sleep(_s: float) -> None:
        ticks["n"] += 1
        if ticks["n"] == 3:  # the operator finishes signing in
            page.screen = page.screens[HOME]

    assert ops.login(settings, context_factory=lambda _p, _h: ctx, selectors=SEL, sleep=sleep, clock=lambda: 0.0)
    state = crb.state_path(settings.data_dir / settings.app.crweb.profile_dir)
    assert set(ctx.saved) == {str(state)}
    assert state.stat().st_mode & 0o777 == 0o600
    assert ctx.closed
    assert ("goto", LOGIN) in page.actions
    assert not [a for a in page.actions if a[0] in ("fill", "click")]  # never types or clicks anything


def test_login_that_never_signs_in_saves_nothing(settings: Settings) -> None:
    page = _page()
    ctx = LoginContext(page)
    t = {"now": 0.0}

    def sleep(s: float) -> None:
        t["now"] += 60.0

    assert not ops.login(
        settings, context_factory=lambda _p, _h: ctx, selectors=SEL, sleep=sleep, clock=lambda: t["now"]
    )
    assert ctx.saved == []
    assert ctx.closed


def test_a_signed_in_page_the_markers_miss_is_still_saved(settings: Settings) -> None:
    page = _page()
    page.screens["odd"] = Screen(HOME, elements={"text=Something new": ""})
    ctx = LoginContext(page)
    t = {"now": 0.0, "n": 0}

    def sleep(_s: float) -> None:
        t["n"] += 1
        t["now"] += 60.0
        if t["n"] == 1:
            page.screen = page.screens["odd"]

    assert not ops.login(
        settings, context_factory=lambda _p, _h: ctx, selectors=SEL, sleep=sleep, clock=lambda: t["now"]
    )
    assert ctx.saved  # kept anyway: cf cr inspect tells whether it is signed in


def test_a_new_session_restores_the_saved_cookies(tmp_path: Path) -> None:
    profile = tmp_path / "browser" / "cr-profile"
    ctx = LoginContext(_page())
    assert crb.restore_state(ctx, profile) == 0
    crb.save_state(ctx, profile)
    again = LoginContext(_page())
    assert crb.restore_state(again, profile) == 1
    assert again.added[0]["name"] == "session"
