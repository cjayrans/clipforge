"""The Content Rewards browser: stop rules (CAPTCHA, login prompt, password field, off-host, missing element) with a
screenshot, the halt flag and an alert and no retry; pace limits; one session at a time; joining; submitting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.crweb import pace
from clipforge.crweb.browser import Browser, StopAutomation, halted, resume, session_lock
from clipforge.crweb.submit import auto_submits, submit_due
from clipforge.db import CRActionRow, EventRow, SubmissionRow, make_session_factory, session_scope, transition
from clipforge.schemas import PostState, PublishMode, SubmissionState
from tests.crweb.fakes import SEL, FakeContext, FakePage, Screen
from tests.support.factories import Factory

CAMP = "https://contentrewards.com/c/campaigns/abc"
NOW = datetime(2026, 11, 28, 3, 0, tzinfo=UTC)


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def on(settings: Settings) -> Settings:
    """Automation on (the config stays in dry-run: auto-submit looks at the mode each post was made in)."""
    crweb = settings.app.crweb.model_copy(update={"enabled": True})
    app = settings.app.model_copy(update={"crweb": crweb})
    s = Settings(app, settings.secrets, settings.env)
    (s.data_dir / app.crweb.profile_dir).mkdir(parents=True, exist_ok=True)
    return s


def browser(on: Settings, db: sessionmaker[Session], page: FakePage) -> Browser:
    return Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=SEL, sleep=lambda _s: None)


def alert_kinds(db: sessionmaker[Session]) -> list[str]:
    with session_scope(db) as s:
        return [e.to_state or "" for e in s.scalars(select(EventRow).where(EventRow.entity == "alert"))]


@pytest.mark.parametrize(
    ("screen", "kind"),
    [
        (Screen(CAMP, frames=["https://newassets.hcaptcha.com/captcha/v1"]), "captcha"),
        (Screen(CAMP, elements={"text=Verify you are human": ""}), "captcha"),
        (Screen("https://contentrewards.com/login?next=x"), "login_prompt"),
        (Screen(CAMP, elements={"input[type='password']": ""}), "login_prompt"),
        (Screen(CAMP, elements={"text=Sign in": ""}), "login_prompt"),
        (Screen("https://whop.com/experiences/x"), "unexpected_page"),
    ],
)
def test_stop_rules_halt_alert_screenshot_and_never_retry(
    on: Settings, db: sessionmaker[Session], screen: Screen, kind: str
) -> None:
    page = FakePage({CAMP: screen})
    br = browser(on, db, page)
    with pytest.raises(StopAutomation) as exc, br.open() as cr:
        cr.goto(CAMP)
    assert exc.value.kind == kind
    assert page.shots
    assert kind in page.shots[0]
    assert alert_kinds(db) == ["cr_automation_halted"]
    with session_scope(db) as s:
        assert halted(s) is not None
    assert "halted" in (br.usable() or "")  # nothing runs again until the operator resumes
    with session_scope(db) as s:
        assert resume(s)
    assert br.usable() is None


def test_a_missing_element_is_an_unexpected_page(on: Settings, db: sessionmaker[Session]) -> None:
    page = FakePage({CAMP: Screen(CAMP)})

    def join() -> None:
        with browser(on, db, page).open() as cr:
            cr.goto(CAMP)
            cr.click(SEL.join_button, "Join Campaign button")

    with pytest.raises(StopAutomation, match="unexpected_page"):
        join()


def test_only_contentrewards_and_never_a_password(on: Settings, db: sessionmaker[Session]) -> None:
    page = FakePage({CAMP: Screen(CAMP, elements={"input#password": ""})})
    with browser(on, db, page).open() as cr:
        with pytest.raises(ComplianceError, match="#14"):
            cr.goto("https://whop.com/experiences/x/campaigns/y")
        cr.goto(CAMP)
        with pytest.raises(ComplianceError, match="never fills a password"):
            cr.fill("input#password", "hunter2", "password")
    assert ("goto", "https://whop.com/experiences/x/campaigns/y") not in page.actions
    with pytest.raises(ComplianceError, match="#14"):
        compliance.assert_automation_host("https://whop.com/experiences/exp_x")


def test_one_session_at_a_time(tmp_path: Path) -> None:
    lock = tmp_path / ".lock"
    with session_lock(lock), pytest.raises(StopAutomation, match="busy"), session_lock(lock):
        pass


def test_automation_off_or_unverified_selectors_do_nothing(settings: Settings, db: sessionmaker[Session]) -> None:
    br = Browser(settings, db, context_factory=lambda _p, _h: None, selectors=SEL)
    assert br.usable() == "crweb.enabled is false"
    assert not auto_submits(settings, CAMP, made_in=PublishMode.LIVE)  # the example config ships with automation off


def test_pace_joins_have_no_count_limit_only_a_random_gap(on: Settings, db: sessionmaker[Session]) -> None:
    gap = on.app.crweb.join_spacing_s[0]
    with session_scope(db) as s:
        t = NOW
        for _ in range(15):  # more than the old 3-a-day / 10-a-week caps: no count limit (2026-12-06)
            pace.check(s, on, "join", now=t)
            pace.record(s, "join", CAMP, "ok", now=t)
            t += timedelta(seconds=gap + 1)
        with pytest.raises(ComplianceError, match="between joins"):
            pace.check(s, on, "join", now=t - timedelta(seconds=gap / 2))
        with pytest.raises(ComplianceError, match="min 90s"):
            pace.check(s, on, "submit", now=t - timedelta(seconds=gap + 1) + timedelta(seconds=30))
        pace.check(s, on, "submit", now=t - timedelta(seconds=gap + 1) + timedelta(seconds=91))


def test_config_can_never_loosen_the_pace() -> None:
    counts = compliance.PaceCounts(seconds_since_last_join=30, seconds_since_last_action=None)
    with pytest.raises(ComplianceError):
        compliance.assert_pace("join", counts, join_gap_s=0, min_spacing_s=0)


def _live_post(
    f: Factory,
    *,
    submission_url: str = CAMP,
    url: str = "https://www.tiktok.com/@x/video/1",
    made_in: PublishMode | None = PublishMode.LIVE,
) -> SubmissionRow:
    """A live post; `made_in` is the publish mode recorded on it when it was made."""
    camp = f.campaign(url=submission_url, submission_url=submission_url)
    post = f.post(f.clip(f.candidate(f.source(camp))), publish_mode=made_in.value if made_in else None)
    transition(f.session, post, PostState.PUBLISHING)
    post.post_url = url
    post.published_at = NOW
    transition(f.session, post, PostState.LIVE)
    return f.submission(post, campaign_id=camp.id, deadline_at=NOW + timedelta(minutes=30))


SUBMIT_SCREENS = {
    CAMP: Screen(CAMP, elements={"text=Submit": "", "text=Earnings": ""}, clicks={"text=Submit": "form"}),
    "form": Screen(
        CAMP, elements={"input[type='url']": "", "button[type='submit']": ""}, clicks={"button[type='submit']": "done"}
    ),
    "done": Screen(CAMP, elements={"text=Submitted": ""}),
}  # fmt: skip


def test_submit_marks_the_submission_submitted(on: Settings, db: sessionmaker[Session], monkeypatch: Any) -> None:
    with session_scope(db) as s:
        sub_id = _live_post(Factory(s)).id
    page = FakePage(dict(SUBMIT_SCREENS))
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 1
    assert ("fill", "input[type='url']=https://www.tiktok.com/@x/video/1") in page.actions
    with session_scope(db) as s:
        sub = s.get(SubmissionRow, sub_id)
        assert sub is not None
        assert sub.state is SubmissionState.SUBMITTED
        assert s.scalars(select(CRActionRow)).one().outcome == "ok"
    # one attempt per post: nothing more to do
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=5)) == 0


def test_submit_ticks_the_requirements_box_and_counts_the_closed_form_as_done(
    on: Settings, db: sessionmaker[Session]
) -> None:
    """The real form (2026-12-03): link box, "I've read the requirements" checkbox, Submit clip; no success text
    known, so the form closing is the confirmation."""
    from dataclasses import replace

    with session_scope(db) as s:
        sub_id = _live_post(Factory(s)).id
    screens = {
        CAMP: Screen(CAMP, elements={"text=Submit": "", "text=Earnings": ""}, clicks={"text=Submit": "form"}),
        "form": Screen(CAMP, elements={"input[type='url']": "", "box": "", "button[type='submit']": ""},
                       clicks={"button[type='submit']": "closed"}),
        "closed": Screen(CAMP, elements={"text=Submit": ""}),
    }  # fmt: skip
    page = FakePage(screens)
    sel = replace(SEL, submit_accept="box", submit_success="")
    br = Browser(on, db, context_factory=lambda _p, _h: FakeContext(page), selectors=sel, sleep=lambda _s: None)
    assert submit_due(on, db, browser=br, now=NOW + timedelta(minutes=2)) == 1
    acts = page.actions
    i_fill = acts.index(("fill", "input[type='url']=https://www.tiktok.com/@x/video/1"))
    assert i_fill < acts.index(("click", "box")) < acts.index(("click", "button[type='submit']"))
    with session_scope(db) as s:
        sub = s.get(SubmissionRow, sub_id)
        assert sub is not None
        assert sub.state is SubmissionState.SUBMITTED


def test_a_failed_submit_alerts_to_submit_by_hand_and_is_not_retried(on: Settings, db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        sub_id = _live_post(Factory(s)).id
    broken = {CAMP: Screen(CAMP, elements={"text=Submit": ""}, clicks={"text=Submit": "oops"}), "oops": Screen(CAMP)}
    page = FakePage(broken)
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 0
    with session_scope(db) as s:
        sub = s.get(SubmissionRow, sub_id)
        assert sub is not None
        assert sub.state is SubmissionState.AWAITING  # left to the one Submit-by-hand message (review/evening.py)
        assert s.scalars(select(CRActionRow)).one().outcome == "halted"
        assert not s.scalars(select(EventRow).where(EventRow.to_state == "cr_submit_failed")).all()  # no raw alert
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=10)) == 0  # no retry


def test_a_greyed_out_submit_button_closes_only_that_campaign(on: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-05: the campaign ran out of budget; Submit clip was disabled. No halt, no click: the campaign is
    drained, its open submissions are missed, one plain alert."""
    from clipforge.crweb.browser import halted
    from clipforge.db import CampaignRow
    from clipforge.schemas import CampaignStatus

    with session_scope(db) as s:
        sub_id = _live_post(Factory(s)).id
    notice = "This campaign is out of budget. Scheduled payouts still go out."
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Submit": "", "text=Earnings": "",
                                                  "main": f"Joined\nSubmit clip\n{notice}"},
                                  disabled={"text=Submit"})})  # fmt: skip
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 0
    assert all(kind != "click" for kind, _ in page.actions)
    with session_scope(db) as s:
        assert halted(s) is None
        sub = s.get(SubmissionRow, sub_id)
        assert sub is not None
        assert sub.state is SubmissionState.MISSED
        assert s.get(CampaignRow, sub.campaign_id).status is CampaignStatus.DRAINED  # type: ignore[union-attr]
        (alert,) = s.scalars(select(EventRow).where(EventRow.to_state == "campaign_closed")).all()
        assert "ran out of money" in alert.detail
        assert "Nothing for you to do" in alert.detail


def test_whop_campaigns_never_touch_the_browser(on: Settings, db: sessionmaker[Session]) -> None:
    whop = "https://whop.com/experiences/exp_x/campaigns/y"
    with session_scope(db) as s:
        _live_post(Factory(s), submission_url=whop)
    page = FakePage({})
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 0
    assert page.actions == []
    assert not auto_submits(on, whop, made_in=PublishMode.LIVE)


def test_too_close_to_the_deadline_is_left_to_the_operator(on: Settings, db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        _live_post(Factory(s))
    page = FakePage(dict(SUBMIT_SCREENS))
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=27)) == 0
    assert page.actions == []


@pytest.mark.parametrize("made_in", [PublishMode.DRY_RUN, PublishMode.PRIVATE, None])
def test_posts_not_made_in_live_mode_are_never_submitted(
    on: Settings, db: sessionmaker[Session], made_in: PublishMode | None
) -> None:
    """A private test post is SELF_ONLY and unbranded; submitting it would burn the clip. The mode recorded on the
    post decides, so switching modes later never makes an old private post submittable (None: made before 0006)."""
    with session_scope(db) as s:
        _live_post(Factory(s), made_in=made_in)
    page = FakePage(dict(SUBMIT_SCREENS))
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 0
    assert page.actions == []
    assert not auto_submits(on, CAMP, made_in=made_in)


def test_a_post_made_in_live_mode_is_submitted_whatever_the_mode_is_now(
    on: Settings, db: sessionmaker[Session]
) -> None:
    private_now = Settings(on.app.model_copy(update={"publish_mode": PublishMode.PRIVATE}), on.secrets, on.env)
    with session_scope(db) as s:
        _live_post(Factory(s), made_in=PublishMode.LIVE)
    page = FakePage(dict(SUBMIT_SCREENS))
    assert submit_due(private_now, db, browser=browser(private_now, db, page), now=NOW + timedelta(minutes=2)) == 1


def test_any_browser_error_halts_like_a_stop(on: Settings, db: sessionmaker[Session]) -> None:
    """Review B2: a timeout on click is an unexpected page: screenshot, halt flag, alert, no retry."""

    class Timeout(Exception):
        pass

    page = FakePage({CAMP: Screen(CAMP, elements={"text=Join Campaign": ""})})

    def boom(*_a: object, **_k: object) -> None:
        raise Timeout("Timeout 30000ms exceeded")

    def join() -> None:
        with browser(on, db, page).open() as cr:
            cr.goto(CAMP)
            loc = page.locator("text=Join Campaign")
            loc.click = boom  # type: ignore[method-assign]
            page.locator = lambda _s: loc  # type: ignore[method-assign]
            cr.click("text=Join Campaign", "Join Campaign button")

    with pytest.raises(StopAutomation, match="Timeout"):
        join()
    assert alert_kinds(db) == ["cr_automation_halted"]
    assert "halted" in (browser(on, db, page).usable() or "")


def test_a_signed_out_campaign_page_halts_and_never_closes_the_campaign(
    on: Settings, db: sessionmaker[Session]
) -> None:
    """Invariant 14: a signed-out page also shows Join Campaign; that is a halt, not "not joined"."""
    from clipforge.crweb.browser import halted
    from clipforge.db import CampaignRow
    from clipforge.schemas import CampaignStatus

    with session_scope(db) as s:
        sub_id = _live_post(Factory(s)).id
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Join Campaign": "", "main": "Join this campaign"})})
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 0
    with session_scope(db) as s:
        assert halted(s) is not None
        sub = s.get(SubmissionRow, sub_id)
        assert sub is not None
        assert sub.state is SubmissionState.AWAITING
        assert s.get(CampaignRow, sub.campaign_id).status is CampaignStatus.ACTIVE  # type: ignore[union-attr]


def test_a_greyed_out_button_without_a_reason_halts(on: Settings, db: sessionmaker[Session]) -> None:
    """No notice on the page (maybe still loading): never guess a campaign is closed."""
    from clipforge.crweb.browser import halted

    with session_scope(db) as s:
        _live_post(Factory(s))
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Submit": "", "text=Earnings": "", "main": "Joined"},
                                  disabled={"text=Submit"})})  # fmt: skip
    submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2))
    with session_scope(db) as s:
        assert halted(s) is not None


@pytest.mark.parametrize("status", ["paused", "drained"])
def test_block_campaign_leaves_a_stopped_campaign_alone(on: Settings, db: sessionmaker[Session], status: str) -> None:
    """Invariant 16: automation never touches a campaign the operator (or anything) already stopped."""
    from clipforge.crweb.submit import block_campaign
    from clipforge.db import CampaignRow
    from clipforge.schemas import CampaignStatus

    with session_scope(db) as s:
        sub = _live_post(Factory(s))
        camp = s.get(CampaignRow, sub.campaign_id)
        assert camp is not None
        camp.status = CampaignStatus(status)
        cid, sub_id = camp.id, sub.id
    with session_scope(db) as s:
        block_campaign(s, on, cid, "This campaign is out of budget")
    with session_scope(db) as s:
        assert s.get(CampaignRow, cid).status is CampaignStatus(status)  # type: ignore[union-attr]
        assert s.get(SubmissionRow, sub_id).state is SubmissionState.AWAITING  # type: ignore[union-attr]
        assert not s.scalars(select(EventRow).where(EventRow.to_state == "campaign_closed")).all()


def test_a_signed_in_page_without_any_button_closes_only_that_campaign(on: Settings, db: sessionmaker[Session]) -> None:
    """2026-12-12: neither Submit clip nor Join Campaign on a signed-in campaign page (ended or closed). Like a
    greyed-out button: that campaign is paused, its open submissions are missed, no click, no halt."""
    from clipforge.crweb.browser import halted
    from clipforge.db import CampaignRow
    from clipforge.schemas import CampaignStatus

    with session_scope(db) as s:
        sub_id = _live_post(Factory(s)).id
    page = FakePage({CAMP: Screen(CAMP, elements={"text=Earnings": "", "main": "Joined"})})
    assert submit_due(on, db, browser=browser(on, db, page), now=NOW + timedelta(minutes=2)) == 0
    assert all(kind != "click" for kind, _ in page.actions)
    assert page.shots == []
    with session_scope(db) as s:
        assert halted(s) is None
        sub = s.get(SubmissionRow, sub_id)
        assert sub is not None
        assert sub.state is SubmissionState.MISSED
        assert s.get(CampaignRow, sub.campaign_id).status is CampaignStatus.PAUSED  # type: ignore[union-attr]
        (alert,) = s.scalars(select(EventRow).where(EventRow.to_state == "campaign_closed")).all()
        assert "no Submit clip button" in alert.detail
