"""Telegram carries only what Carson must see, in plain words (2026-12-06): the alert filter, the morning summary,
the Done / Couldn't buttons of a Submit-by-hand message, and no clip queued for a campaign that cannot take one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import EventRow, SubmissionRow, transition
from clipforge.publish.dispatcher import approved_queue, submission_page_problem
from clipforge.review import alerts, keyboards
from clipforge.review.bot import BotDeps, on_callback
from clipforge.review.deliver import morning_summary_text
from clipforge.review.evening import send_submission_notices
from clipforge.schemas import ClipState, Platform, SubmissionState
from tests.publish.test_dispatcher import approved_clip
from tests.review.fakes import FakeNotifier, make_context, make_update
from tests.review.test_evening import FIRST_SLOT, deps, live_post, notifier  # noqa: F401
from tests.support.factories import Factory

RAW = ("Traceback", "Locator", "UTC", "Call log", "_failed", "cf ")


@pytest.mark.parametrize(
    ("kind", "detail", "sent"),
    [
        (alerts.VOD_QUEUED, "x's stream ended: VOD 1 queued", False),
        (alerts.POST_URL_READY, "Auto-submitted to X: https://...", False),
        (alerts.JOB_FAILED, "Job url_poller failed: NotifyError: telegram: TimedOut", False),
        (alerts.PUBLISH_UNKNOWN, "tiktok post 4 was published at 2026-12-05 01:13 UTC", False),
        (alerts.CR_SUBMIT_FAILED, "SUBMIT BY HAND: ... Locator.click: Timeout", False),
        (alerts.CR_AUTOMATION_HALTED, "Content Rewards automation stopped (busy): another session", False),
        (alerts.CR_AUTOMATION_HALTED, "Content Rewards automation stopped (captcha): frame", True),
        (alerts.CR_AUTOMATION_HALTED, "Content Rewards automation stopped (unexpected_page): Locator.click", True),
        (alerts.CAMPAIGN_CLOSED, "Boeshi: Content Rewards stopped taking clips (out of budget).", True),
        (alerts.WORKER_STALE, "The worker heartbeat is older than 10 minutes.", True),
        (alerts.ANTHROPIC_NO_CREDIT, "Anthropic account is out of credit: every Claude call is stopped", True),
    ],
)
def test_only_what_carson_must_see_reaches_telegram(kind: str, detail: str, sent: bool) -> None:
    text = alerts.telegram_text(kind, detail)
    assert (text is not None) is sent
    if text is not None:
        assert not any(r in text for r in RAW), text
        assert len(text) <= 300


def test_morning_summary_counts_new_clips_and_logged_problems(factory: Factory, session: Session) -> None:
    since = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)
    clip = factory.clip()
    transition(session, clip, ClipState.PENDING_REVIEW)
    alerts.raise_alert(session, alerts.RENDER_FAILED, 1, "candidate 1: render failed: ValueError")
    alerts.raise_alert(session, alerts.VOD_QUEUED, 1, "routine, not a problem")
    for ev in session.query(EventRow):
        ev.at = since + timedelta(hours=1)
    text = morning_summary_text(session, since)
    assert text.startswith("1 new clip below. Tap Approve")
    assert "1 thing went wrong overnight" in text
    assert "ValueError" not in text


def test_morning_summary_never_calls_old_clips_new(factory: Factory, session: Session) -> None:
    """2026-12-17: 5 clips from earlier nights (videos already sent) were announced as "5 new clips below"."""
    since = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)
    factory.campaign()
    old = factory.clip()
    transition(session, old, ClipState.PENDING_REVIEW)
    for ev in session.query(EventRow):
        ev.at = since - timedelta(days=1)
    text = morning_summary_text(session, since)
    assert text.startswith("No new clips today")
    assert "1 clip from earlier still waits for you: type /queue" in text
    assert "below" not in text
    fresh = factory.clip()
    transition(session, fresh, ClipState.PENDING_REVIEW)
    text = morning_summary_text(session, since - timedelta(hours=4), new_since=since)
    assert text.startswith("1 new clip below.")
    assert "1 clip from earlier still waits" in text
    failed = morning_summary_text(session, since, failed="the database could not be read")
    assert failed.startswith("Tonight's run failed, so no new clips: the database could not be read.")


def test_morning_summary_names_the_empty_anthropic_account(factory: Factory, session: Session) -> None:
    """2026-12-12: "nothing good enough" was wrong when the account was out of credit; its own message went out."""
    since = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)
    factory.campaign()
    text = morning_summary_text(session, since, no_credit=True)
    assert text.startswith("No new clips today: the Claude (Anthropic) account is out of credit")
    assert "went wrong" not in text
    assert morning_summary_text(session, since).startswith("No new clips today: no new streams")


def test_morning_summary_without_campaigns_says_why(session: Session) -> None:
    text = morning_summary_text(session, datetime(2026, 11, 23, tzinfo=UTC))
    assert text.startswith("No clips today: no campaign is active.")


async def test_done_marks_every_platform_of_the_clip(
    deps: BotDeps,  # noqa: F811
    factory: Factory,
    session: Session,
    settings: Settings,
    notifier: FakeNotifier,  # noqa: F811
) -> None:
    clip = factory.clip()
    _, a = live_post(factory, session, clip, Platform.TIKTOK, FIRST_SLOT)
    _, b = live_post(factory, session, clip, Platform.INSTAGRAM, FIRST_SLOT)
    await send_submission_notices(session, settings, notifier, FIRST_SLOT)
    session.commit()
    done = make_update(111, keyboards.encode(keyboards.HAND_DONE, clip.id))
    await on_callback(done, make_context(deps))
    done.callback_query.answer.assert_awaited_once_with("Thanks")
    session.expire_all()
    assert {session.get(SubmissionRow, x.id).state for x in (a, b)} == {SubmissionState.SUBMITTED}  # type: ignore[union-attr]
    again = make_update(111, keyboards.encode(keyboards.HAND_DONE, clip.id))
    await on_callback(again, make_context(deps))
    assert "already done" in again.callback_query.answer.await_args.args[0]


def test_no_clip_is_queued_for_a_campaign_without_its_own_page(
    factory: Factory, session: Session, settings: Settings
) -> None:
    """2026-12-06: a campaign registered from the directory (never joined) kept /discover as its link."""
    assert submission_page_problem("https://contentrewards.com/discover") is not None
    assert submission_page_problem("https://contentrewards.com/c/campaigns/abc") is None
    assert submission_page_problem("https://whop.com/x/campaigns/y") is None  # Whop: submitted by hand
    clip = approved_clip(factory, session)
    assert [q.clip_id for q in approved_queue(session, settings)] == [clip.id]
    from clipforge.publish.queries import lineage

    lineage(session, clip).campaign.submission_url = "https://contentrewards.com/discover"
    assert approved_queue(session, settings) == []
