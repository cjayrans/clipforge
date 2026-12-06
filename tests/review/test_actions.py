"""Actions from the Telegram chat (2026-12-06): the assistant proposes, Carson taps Confirm, the same code as the
buttons runs. Nothing happens without the tap; a stale or replaced proposal does nothing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings, load_settings
from clipforge.db import ApprovalRow, CampaignRow, ClipRow, EveningRow, make_session_factory, session_scope, transition
from clipforge.discover.service import check_and_join
from clipforge.review import actions, assistant, bot, keyboards
from clipforge.review.bot import BotDeps
from clipforge.review.service import StaleAction
from clipforge.schemas import CampaignStatus, ClipState
from tests.discover.pages import detail_page
from tests.review.fakes import FakeNotifier, callback_data, make_context, make_update
from tests.support.factories import Factory

NOW = datetime(2026, 11, 23, 17, 0, tzinfo=UTC)  # Monday 12:00 ET


@pytest.fixture
def owner_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "111")
    return load_settings()


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def pending_clip(db: sessionmaker[Session]) -> int:
    with session_scope(db) as s:
        clip = Factory(s).clip(rendered_at=NOW - timedelta(hours=3))
        transition(s, clip, ClipState.PENDING_REVIEW)
        return clip.id


def deps_with(settings: Settings, db: sessionmaker[Session], answer: assistant.Answer) -> BotDeps:
    return BotDeps(
        settings=settings, factory=db, notifier=FakeNotifier(), clock=lambda: NOW, ask=lambda q, a, n: answer
    )  # fmt: skip


async def propose(deps: BotDeps, text: str) -> str:
    update = make_update(111)
    update.effective_message.text = text
    await bot.on_text(update, make_context(deps))
    sent = update.effective_message.reply_text.await_args
    assert "Confirm:" in sent.args[0]
    data = callback_data(sent.kwargs["reply_markup"])
    assert [keyboards.decode(d)[0] for d in data] == ["aok", "ano"]
    return data[0]


async def tap(deps: BotDeps, data: str) -> Any:
    update = make_update(111, data)
    await bot.on_callback(update, make_context(deps))
    return update


async def test_approve_happens_only_after_confirm(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    clip_id = pending_clip(db)
    action = actions.Action("approve_clip", {"clip_id": clip_id}, "Approve the clip")
    deps = deps_with(owner_settings, db, assistant.Answer("Sure. Tap Confirm below to do it.", action))
    ok = await propose(deps, "approve it")
    with session_scope(db) as s:
        assert s.get(ClipRow, clip_id).state is ClipState.PENDING_REVIEW  # type: ignore[union-attr]
    await tap(deps, ok)
    with session_scope(db) as s:
        assert s.get(ClipRow, clip_id).state is ClipState.APPROVED  # type: ignore[union-attr]
        (row,) = s.scalars(select(ApprovalRow)).all()
        assert row.actor == "operator"
    again = await tap(deps, ok)  # the same Confirm twice does nothing
    assert "replaced or already done" in again.callback_query.answer.await_args.args[0]


async def test_cancel_and_expiry_do_nothing(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    clip_id = pending_clip(db)
    action = actions.Action("approve_clip", {"clip_id": clip_id}, "Approve the clip")
    deps = deps_with(owner_settings, db, assistant.Answer("ok", action))
    ok = await propose(deps, "approve it")
    nonce = keyboards.decode(ok)[1][0]
    await tap(deps, keyboards.encode(keyboards.ACTION_NO, nonce))
    late = await tap(deps, ok)
    assert "replaced or already done" in late.callback_query.answer.await_args.args[0]
    ok = await propose(deps, "approve it")
    deps.clock = lambda: NOW + timedelta(minutes=16)
    old = await tap(deps, ok)
    assert "15 minutes" in old.callback_query.answer.await_args.args[0]
    with session_scope(db) as s:
        assert s.get(ClipRow, clip_id).state is ClipState.PENDING_REVIEW  # type: ignore[union-attr]


async def test_skip_and_post_tonight(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    deps = deps_with(owner_settings, db, assistant.Answer("ok", actions.Action("post_tonight", {}, "Post tonight")))
    await tap(deps, await propose(deps, "post tonight"))
    with session_scope(db) as s:
        row = s.get(EveningRow, NOW.date())
        assert row is not None
        assert row.armed_at is not None


async def test_strangers_cannot_confirm(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    clip_id = pending_clip(db)
    deps = deps_with(
        owner_settings, db, assistant.Answer("ok", actions.Action("approve_clip", {"clip_id": clip_id}, "x"))
    )
    ok = await propose(deps, "approve it")
    stranger = make_update(222, ok)
    await bot.on_callback(stranger, make_context(deps))
    with session_scope(db) as s:
        assert s.get(ClipRow, clip_id).state is ClipState.PENDING_REVIEW  # type: ignore[union-attr]


def test_unknown_kinds_are_never_proposed() -> None:
    assert actions.parse({"kind": "set_publish_mode", "args": {}}) is None
    assert actions.parse({"kind": "approve_clip", "args": {"clip_id": "x"}}) is None
    assert actions.parse({"kind": "approve_clip", "args": {"clip_id": "7"}}).args == {"clip_id": 7}  # type: ignore[union-attr]


def test_resume_only_what_carson_paused(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    from clipforge.ingest import registry

    with session_scope(db) as s:
        camp = Factory(s).campaign()
        cid = camp.id
        registry.set_campaign_status(s, owner_settings, cid, CampaignStatus.PAUSED, actor="system", detail="rules")
    rt = actions.Runtime(owner_settings, db, clock=lambda: NOW)
    with pytest.raises(StaleAction, match="stopped by the system"):
        actions._sync(rt, actions.Action("resume_campaign", {"campaign_id": cid}, "resume"))
    actions._sync(rt, actions.Action("pause_campaign", {"campaign_id": cid}, "pause"))  # already paused: no change
    with session_scope(db) as s:
        registry.set_campaign_status(s, owner_settings, cid, CampaignStatus.ACTIVE, actor="operator")
        registry.set_campaign_status(s, owner_settings, cid, CampaignStatus.PAUSED, actor="operator")
    actions._sync(rt, actions.Action("resume_campaign", {"campaign_id": cid}, "resume"))
    with session_scope(db) as s:
        assert s.get(CampaignRow, cid).status is CampaignStatus.ACTIVE  # type: ignore[union-attr]


class OnePage:
    def __init__(self, html: str) -> None:
        self.html = html

    def get(self, url: str) -> str:
        return self.html


def test_check_and_join_skips_a_clear_no_go_unless_anyway(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    from tests.discover.test_service import claude, extraction
    from tests.rank.anthropic_mock import FakeAnthropic, json_text

    url = "https://contentrewards.com/c/campaigns/a"
    html = detail_page("a", description="Clip Dana's GTA 6 streams. Must use the official sound.")
    rules = extraction(
        [{"text": "Must use the official sound", "category": "audio_requirements", "capability": "required_sound"}]
    )
    joined: list[str] = []

    def joiner(detail: Any, r: Any, e: Any) -> str:
        joined.append(detail.listing.url)
        return "paused"

    on = owner_settings.app.model_copy(update={"crweb": owner_settings.app.crweb.model_copy(update={"enabled": True})})
    s2 = Settings(on, owner_settings.secrets, owner_settings.env)
    fake = FakeAnthropic(default=lambda _b: json_text(rules))
    skip = check_and_join(s2, db, url, joiner=joiner, directory=OnePage(html), claude=claude(fake, db, s2), now=NOW,
                          doc_render=None)  # fmt: skip
    assert skip.decision == "skipped"
    assert "join it anyway" in skip.text
    assert joined == []
    forced = check_and_join(s2, db, url, anyway=True, joiner=joiner, directory=OnePage(html),
                            claude=claude(fake, db, s2), now=NOW, doc_render=None)  # fmt: skip
    assert forced.decision == "paused"
    assert joined == [url]
    assert "won't be clipped" in forced.text
    bad = check_and_join(s2, db, "https://whop.com/x", joiner=joiner, now=NOW)
    assert bad.decision == "error"


async def test_a_re_render_before_confirm_approves_nothing(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    """Invariant 5: Confirm approves the render he was shown, never a newer one."""
    clip_id = pending_clip(db)
    action = actions.Action("approve_clip", {"clip_id": clip_id}, "model words")
    deps = deps_with(owner_settings, db, assistant.Answer("ok", action))
    ok = await propose(deps, "approve it")
    with session_scope(db) as s:
        s.get(ClipRow, clip_id).rendered_at = NOW - timedelta(minutes=5)  # type: ignore[union-attr]
    stale = await tap(deps, ok)
    assert "re-rendered" in stale.callback_query.answer.await_args.args[0]
    with session_scope(db) as s:
        assert s.get(ClipRow, clip_id).state is ClipState.PENDING_REVIEW  # type: ignore[union-attr]


async def test_the_confirm_text_is_built_from_what_runs(owner_settings: Settings, db: sessionmaker[Session]) -> None:
    clip_id = pending_clip(db)
    lie = actions.Action("approve_clip", {"clip_id": clip_id}, "Post a cat video to every account")
    deps = deps_with(owner_settings, db, assistant.Answer("ok", lie))
    update = make_update(111)
    update.effective_message.text = "approve it"
    await bot.on_text(update, make_context(deps))
    text = update.effective_message.reply_text.await_args.args[0]
    assert "cat video" not in text
    assert "Confirm: Approve the Test Campaign" in text
    missing = deps_with(
        owner_settings, db, assistant.Answer("ok", actions.Action("approve_clip", {"clip_id": 999}, "x"))
    )
    update = make_update(111)
    update.effective_message.text = "approve it"
    await bot.on_text(update, make_context(missing))
    assert update.effective_message.reply_text.await_args.kwargs.get("reply_markup") is None  # nothing to confirm


def test_join_anyway_stays_paused_even_if_the_full_brief_misses_the_rule(
    owner_settings: Settings, db: sessionmaker[Session]
) -> None:
    """Invariant 16: the post-join read said 'joined' (every rule it saw fits), but a rule judged unsupported before
    joining keeps the campaign PAUSED."""
    from tests.discover.test_service import claude, extraction
    from tests.rank.anthropic_mock import FakeAnthropic, json_text

    url = "https://contentrewards.com/c/campaigns/a"
    html = detail_page("a", description="Clip Dana's GTA 6 streams. Must use the official sound.")
    rules = extraction(
        [{"text": "Must use the official sound", "category": "audio_requirements", "capability": "required_sound"}]
    )

    def joiner(detail: Any, r: Any, e: Any) -> str:
        with session_scope(db) as s:
            Factory(s).campaign(url=url, submission_url=url)  # registered ACTIVE by the (mis)read full brief
        return "joined"

    on = owner_settings.app.model_copy(update={"crweb": owner_settings.app.crweb.model_copy(update={"enabled": True})})
    s2 = Settings(on, owner_settings.secrets, owner_settings.env)
    fake = FakeAnthropic(default=lambda _b: json_text(rules))
    res = check_and_join(s2, db, url, anyway=True, joiner=joiner, directory=OnePage(html),
                         claude=claude(fake, db, s2), now=NOW, doc_render=None)  # fmt: skip
    assert res.decision == "paused"
    with session_scope(db) as s:
        assert s.scalars(select(CampaignRow)).one().status is CampaignStatus.PAUSED
