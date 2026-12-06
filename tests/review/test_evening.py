"""D2: arm message, arming, submit-now messages, reminders, Submitted / Missed."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import ClipRow, EveningRow, EventRow, PostRow, SubmissionRow, make_session_factory, transition
from clipforge.publish.dispatcher import dispatch_due_slots
from clipforge.review import keyboards
from clipforge.review.bot import BotDeps, on_callback
from clipforge.review.evening import (
    arm_evening,
    arm_time,
    mark_missed,
    mark_submitted,
    send_arm_message,
    send_reminders,
    send_submission_notices,
)
from clipforge.review.notify import NullNotifier
from clipforge.review.service import StaleAction
from clipforge.schemas import ClipState, Platform, PostState, SubmissionState
from tests.publish.test_dispatcher import approved_clip
from tests.review.fakes import FakeNotifier, callback_data, make_context, make_update
from tests.support.factories import Factory

DAY = date(2026, 11, 23)  # Monday
ARM_AT = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)  # 20:00 ET
FIRST_SLOT = datetime(2026, 11, 24, 1, 10, tzinfo=UTC)  # 20:10 ET


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


# --- arm time ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "local_hhmm", "utc_offset_h"),
    [
        (date(2026, 11, 23), "20:00", -5),  # weekday: first slot 20:10 minus 10 min
        (date(2026, 11, 28), "20:20", -5),  # Saturday: first slot 20:30
        (date(2026, 11, 1), "20:20", -5),  # Sunday, the evening DST ended
        (date(2026, 3, 8), "20:20", -4),  # Sunday, the evening DST started
    ],
)
def test_arm_time_follows_config_and_dst(settings: Settings, day: date, local_hhmm: str, utc_offset_h: int) -> None:
    at = arm_time(settings, day)
    assert at is not None
    assert f"{at.astimezone(settings.app.tz):%H:%M}" == local_hhmm
    assert at.utcoffset() == timedelta(hours=utc_offset_h)


# --- arm message ------------------------------------------------------------------------------------------------


async def test_arm_message_sent_once_in_its_window(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    clip = approved_clip(factory, session)
    assert not await send_arm_message(session, settings, notifier, ARM_AT - timedelta(minutes=1))
    assert await send_arm_message(session, settings, notifier, ARM_AT)
    assert not await send_arm_message(session, settings, notifier, ARM_AT + timedelta(minutes=1))
    (sent,) = notifier.sent
    assert sent.text.startswith("Ready to post tonight: 1 clip.")
    assert "20:10" in sent.text
    assert "20:40" not in sent.text  # empty slots are not listed
    assert [keyboards.decode(d)[0] for d in callback_data(sent.keyboard)] == ["arm", "skp"]
    assert callback_data(sent.keyboard)[0] == f"arm:{DAY.isoformat()}"
    evening = session.get(EveningRow, DAY)
    assert evening is not None
    assert evening.arm_message_id == 101
    # showing the plan must not move the clip (assignment happens on arming)
    assert session.get(ClipRow, clip.id).state is ClipState.APPROVED  # type: ignore[union-attr]


async def test_arm_message_not_sent_at_or_after_the_first_slot(
    session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    assert not await send_arm_message(session, settings, notifier, FIRST_SLOT)
    assert notifier.sent == []


async def test_arm_message_not_sent_when_already_skipped_or_armed(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    factory.evening(DAY, skipped=True)
    assert not await send_arm_message(session, settings, notifier, ARM_AT)
    session.get(EveningRow, DAY).skipped = False  # type: ignore[union-attr]
    session.get(EveningRow, DAY).armed_at = ARM_AT  # type: ignore[union-attr]
    assert not await send_arm_message(session, settings, notifier, ARM_AT)
    assert notifier.sent == []


async def test_failed_arm_message_is_retried_next_minute(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    from clipforge.review.notify import NotifyError

    approved_clip(factory, session)

    notifier.fail = True
    with pytest.raises(NotifyError):
        await send_arm_message(session, settings, notifier, ARM_AT)
    notifier.fail = False
    assert await send_arm_message(session, settings, notifier, ARM_AT + timedelta(minutes=1))
    assert len(notifier.sent) == 1


async def test_unconfigured_telegram_does_not_resend_every_minute(
    factory: Factory, session: Session, settings: Settings
) -> None:
    approved_clip(factory, session)
    null = NullNotifier()
    assert await send_arm_message(session, settings, null, ARM_AT)
    assert not await send_arm_message(session, settings, null, ARM_AT + timedelta(minutes=1))


# --- arming ---------------------------------------------------------------------------------------------------------


def test_arm_sets_armed_at_assigns_clips_and_logs_operator_event(
    factory: Factory, session: Session, settings: Settings
) -> None:
    clip = approved_clip(factory, session)
    row = arm_evening(session, settings, ARM_AT + timedelta(minutes=2), day=DAY)
    assert row.armed_at == ARM_AT + timedelta(minutes=2)
    assert session.get(ClipRow, clip.id).state is ClipState.SCHEDULED  # type: ignore[union-attr]
    assert row.slots_json[0]["clip_id"] == clip.id
    event = session.scalars(select(EventRow).where(EventRow.entity == "evening")).one()
    assert event.actor == "operator"
    assert event.to_state == "armed"


def test_arm_refusals(session: Session, settings: Settings) -> None:
    with pytest.raises(StaleAction, match="another evening"):
        arm_evening(session, settings, ARM_AT, day=DAY + timedelta(days=1))
    with pytest.raises(StaleAction, match="first slot"):
        arm_evening(session, settings, FIRST_SLOT)
    arm_evening(session, settings, ARM_AT)
    with pytest.raises(StaleAction, match="already armed"):
        arm_evening(session, settings, ARM_AT + timedelta(minutes=1))


def test_cannot_arm_a_skipped_evening(factory: Factory, session: Session, settings: Settings) -> None:
    factory.evening(DAY, skipped=True)
    with pytest.raises(StaleAction, match="skipped"):
        arm_evening(session, settings, ARM_AT)


# --- the whole evening, through the real dispatcher -----------------------------------------------------------------


async def test_full_evening_dry_run_sends_no_submit_message(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    """Dry-run (and private) posts are never submitted: they are closed silently, no Telegram message."""
    approved_clip(factory, session)
    await send_arm_message(session, settings, notifier, ARM_AT)
    arm_evening(session, settings, ARM_AT + timedelta(minutes=1), day=DAY)
    dispatch_due_slots(session, settings, FIRST_SLOT)
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT) == 0
    assert len(notifier.sent) == 1  # the arm message only
    for sub in session.scalars(select(SubmissionRow)):
        assert sub.notice_sent_at == FIRST_SLOT


def live_post(
    factory: Factory, session: Session, clip: ClipRow, platform: Platform, published: datetime, *, url: bool = True
) -> tuple[PostRow, SubmissionRow]:
    post = factory.post(clip, platform, publish_mode="live")
    transition(session, post, PostState.PUBLISHING)
    post.published_at = published
    if url:
        post.post_url = f"https://example.com/{platform.value}/1"
        transition(session, post, PostState.LIVE)
    return post, factory.submission(post, deadline_at=published + timedelta(minutes=30))


def live_submission(factory: Factory, session: Session, published: datetime) -> SubmissionRow:
    return live_post(factory, session, factory.clip(), Platform.TIKTOK, published)[1]


async def test_one_hand_message_per_clip_with_every_link_in_eastern_time(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    clip = factory.clip()
    live_post(factory, session, clip, Platform.TIKTOK, FIRST_SLOT)
    live_post(factory, session, clip, Platform.INSTAGRAM, FIRST_SLOT)
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT) == 1
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT) == 0
    (msg,) = notifier.sent
    assert msg.text.startswith("ACTION NEEDED by 20:40")
    assert "https://example.com/tiktok/1" in msg.text
    assert "https://example.com/instagram/1" in msg.text
    assert "https://contentrewards.com/c/campaigns/" in msg.text
    assert "UTC" not in msg.text
    assert callback_data(msg.keyboard) == [f"hd:{clip.id}", f"hm:{clip.id}"]


async def test_hand_message_waits_for_the_clips_other_platforms(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    clip = factory.clip()
    live_post(factory, session, clip, Platform.TIKTOK, FIRST_SLOT)
    other = factory.post(clip, Platform.INSTAGRAM, publish_mode="live")
    transition(session, other, PostState.PUBLISHING)  # still uploading
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT + timedelta(minutes=1)) == 0
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT + timedelta(minutes=3)) == 1


async def test_no_hand_message_while_auto_submit_can_still_do_it(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clipforge.crweb import pace
    from clipforge.review import evening

    monkeypatch.setattr(evening, "_auto_ready", lambda _s, _settings: True)
    clip = factory.clip()
    ok_post, ok_sub = live_post(factory, session, clip, Platform.TIKTOK, FIRST_SLOT)
    bad_post, _ = live_post(factory, session, clip, Platform.INSTAGRAM, FIRST_SLOT)
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT + timedelta(minutes=2)) == 0
    pace.record(session, "submit", "https://contentrewards.com/c/campaigns/x", "ok", post_id=ok_post.id)
    pace.record(session, "submit", "https://contentrewards.com/c/campaigns/x", "failed", post_id=bad_post.id)
    assert await send_submission_notices(session, settings, notifier, FIRST_SLOT + timedelta(minutes=3)) == 1
    (msg,) = notifier.sent
    assert "instagram" in msg.text
    assert "tiktok/1" not in msg.text
    assert ok_sub.notice_sent_at is not None  # closed silently


async def test_reminder_once_per_clip_before_the_deadline(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    clip = factory.clip()
    live_post(factory, session, clip, Platform.TIKTOK, FIRST_SLOT)
    live_post(factory, session, clip, Platform.INSTAGRAM, FIRST_SLOT)
    await send_submission_notices(session, settings, notifier, FIRST_SLOT)
    assert await send_reminders(session, settings, notifier, FIRST_SLOT + timedelta(minutes=21)) == 0
    assert await send_reminders(session, settings, notifier, FIRST_SLOT + timedelta(minutes=22)) == 1
    assert await send_reminders(session, settings, notifier, FIRST_SLOT + timedelta(minutes=23)) == 0
    assert notifier.sent[-1].text.startswith("8 minutes left to submit")
    assert "8 minutes left" in notifier.sent[-1].text


async def test_no_reminder_once_marked_or_before_the_message(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    sub = live_submission(factory, session, FIRST_SLOT)
    assert await send_reminders(session, settings, notifier, FIRST_SLOT + timedelta(minutes=25)) == 0  # no message yet
    await send_submission_notices(session, settings, notifier, FIRST_SLOT)
    mark_submitted(session, sub.id, FIRST_SLOT + timedelta(minutes=5))
    assert await send_reminders(session, settings, notifier, FIRST_SLOT + timedelta(minutes=25)) == 0


async def test_evening_result_once_after_the_last_slot(
    factory: Factory, session: Session, settings: Settings, notifier: FakeNotifier
) -> None:
    from clipforge.review.evening import send_evening_result

    clip = approved_clip(factory, session)
    arm_evening(session, settings, ARM_AT, day=DAY)
    slot_at = FIRST_SLOT
    post, sub = live_post(factory, session, clip, Platform.TIKTOK, slot_at)
    post.slot_at = slot_at
    mark_submitted(session, sub.id, slot_at + timedelta(minutes=5))
    last = FIRST_SLOT + timedelta(minutes=30)  # 20:40
    assert not await send_evening_result(session, settings, notifier, last + timedelta(minutes=34))
    assert await send_evening_result(session, settings, notifier, last + timedelta(minutes=35))
    assert not await send_evening_result(session, settings, notifier, last + timedelta(minutes=36))
    text = notifier.sent[-1].text
    assert text.startswith("Tonight: 1 clip posted (TikTok).")
    assert "Submitted to Content Rewards. Nothing for you to do." in text


# --- Submitted / Missed --------------------------------------------------------------------------------------------


def test_mark_submitted_and_missed(factory: Factory, session: Session) -> None:
    a = live_submission(factory, session, FIRST_SLOT)
    b = live_submission(factory, session, FIRST_SLOT)
    mark_submitted(session, a.id, FIRST_SLOT + timedelta(minutes=12))
    assert a.state is SubmissionState.SUBMITTED
    assert a.submitted_at == FIRST_SLOT + timedelta(minutes=12)
    assert a.note == ""
    mark_missed(session, b.id, FIRST_SLOT + timedelta(minutes=40))
    assert b.state is SubmissionState.MISSED
    assert b.submitted_at is None
    for sub in (a, b):
        with pytest.raises(StaleAction, match="already"):
            mark_submitted(session, sub.id, FIRST_SLOT + timedelta(minutes=41))


def test_late_submission_is_recorded_as_late(factory: Factory, session: Session) -> None:
    sub = live_submission(factory, session, FIRST_SLOT)
    mark_submitted(session, sub.id, FIRST_SLOT + timedelta(minutes=31))
    assert sub.state is SubmissionState.SUBMITTED
    assert "after the deadline" in sub.note


def test_unknown_submission_is_stale(session: Session) -> None:
    with pytest.raises(StaleAction, match="no longer exists"):
        mark_missed(session, 404, FIRST_SLOT)


# --- buttons -------------------------------------------------------------------------------------------------------


@pytest.fixture
def deps(settings: Settings, engine: Engine, notifier: FakeNotifier, monkeypatch: pytest.MonkeyPatch) -> BotDeps:
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "111")
    from clipforge.config import load_settings

    return BotDeps(
        settings=load_settings(),
        factory=make_session_factory(engine),
        notifier=notifier,
        clock=lambda: ARM_AT + timedelta(minutes=1),
    )


async def test_arm_and_skip_buttons(deps: BotDeps, session: Session) -> None:
    arm = make_update(111, keyboards.encode(keyboards.ARM, DAY.isoformat()))
    await on_callback(arm, make_context(deps))
    arm.callback_query.answer.assert_awaited_once_with("Posting tonight")
    session.expire_all()
    row = session.get(EveningRow, DAY)
    assert row is not None
    assert row.armed_at is not None

    again = make_update(111, keyboards.encode(keyboards.ARM, DAY.isoformat()))
    await on_callback(again, make_context(deps))
    assert "already armed" in again.callback_query.answer.await_args.args[0]

    skip = make_update(111, keyboards.encode(keyboards.SKIP, DAY.isoformat()))
    await on_callback(skip, make_context(deps))
    skip.callback_query.answer.assert_awaited_once_with("Skipped")
    session.expire_all()
    assert session.get(EveningRow, DAY).skipped is True  # type: ignore[union-attr]


async def test_old_arm_message_is_stale(deps: BotDeps) -> None:
    update = make_update(111, keyboards.encode(keyboards.ARM, "2026-11-22"))
    await on_callback(update, make_context(deps))
    assert "another evening" in update.callback_query.answer.await_args.args[0]


async def test_bad_date_in_arm_button_is_unknown(deps: BotDeps) -> None:
    update = make_update(111, "arm:not-a-date")
    await on_callback(update, make_context(deps))
    assert update.callback_query.answer.await_args.args[0] == "Unknown button"


async def test_submitted_and_missed_buttons(deps: BotDeps, factory: Factory, session: Session) -> None:
    a = live_submission(factory, session, ARM_AT)
    b = live_submission(factory, session, ARM_AT)
    session.commit()
    ok = make_update(111, keyboards.encode(keyboards.SUBMITTED, a.id))
    await on_callback(ok, make_context(deps))
    ok.callback_query.answer.assert_awaited_once_with("Marked submitted")
    miss = make_update(111, keyboards.encode(keyboards.MISSED, b.id))
    await on_callback(miss, make_context(deps))
    miss.callback_query.answer.assert_awaited_once_with("Marked missed")
    stale = make_update(111, keyboards.encode(keyboards.SUBMITTED, a.id))
    await on_callback(stale, make_context(deps))
    assert "already submitted" in stale.callback_query.answer.await_args.args[0]
    session.expire_all()
    assert session.get(SubmissionRow, a.id).state is SubmissionState.SUBMITTED  # type: ignore[union-attr]
    assert session.get(SubmissionRow, b.id).state is SubmissionState.MISSED  # type: ignore[union-attr]
    assert session.scalars(select(PostRow)).all()


def test_a_fixed_arm_time_wins_when_it_is_before_the_first_slot(settings: Settings) -> None:
    from datetime import time

    noon = settings.app.model_copy(update={"arm_message_at": time(12, 0)})
    s = Settings(noon, settings.secrets, settings.env)
    for day in (date(2026, 11, 23), date(2026, 11, 28)):  # weekday and Saturday
        at = arm_time(s, day)
        assert at is not None
        assert f"{at.astimezone(s.app.tz):%H:%M}" == "12:00"
    late = settings.app.model_copy(update={"arm_message_at": time(21, 0)})  # after the first slot: ignored
    at = arm_time(Settings(late, settings.secrets, settings.env), date(2026, 11, 23))
    assert at is not None
    assert f"{at.astimezone(settings.app.tz):%H:%M}" == "20:00"
