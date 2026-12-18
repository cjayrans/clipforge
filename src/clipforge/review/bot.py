"""Telegram review bot (python-telegram-bot v21+, long polling). Docs: docs/ARCHITECTURE.md §4.6, PRD F7.

Security: every update is checked against `TELEGRAM_OWNER_CHAT_ID`. A group-(-1) gate stops all other chats before
any handler runs (they get no reply), and each handler repeats the check (`owner_only`). With no owner configured the
bot refuses to start. Handlers are thin: DB actions live in `review.service` / `review.evening`.

Background work (asyncio tasks; no JobQueue, whose extra is not a declared dependency): preview sender, alert
delivery, heartbeat file every 60 s (the container healthcheck reads it) and the worker-heartbeat watchdog.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import wraps
from typing import Any

from sqlalchemy.orm import Session, sessionmaker
from telegram import InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from clipforge import heartbeat
from clipforge.config import Settings
from clipforge.crweb.ops import make_joiner, make_rechecker
from clipforge.db import make_engine, make_session_factory, session_scope
from clipforge.db.health import report_db_io_restart, restart_on_db_io_error
from clipforge.db.migrate import upgrade
from clipforge.publish.manual_url import PostUrlError, attach_post_url, submission_for
from clipforge.review import actions, chatlog, keyboards
from clipforge.review.assistant import (
    LIMIT_REACHED,
    OFF,
    UNAVAILABLE,
    Answer,
    make_asker,
    make_diagnoser,
    should_diagnose,
)
from clipforge.review.deliver import check_worker_heartbeat, deliver_pending_alerts
from clipforge.review.discovery import send_pending_confirmations
from clipforge.review.evening import (
    arm_evening,
    hand_done,
    hand_missed,
    mark_missed,
    mark_submitted,
    skip_from_button,
)
from clipforge.review.notify import Notifier, notifier_from_settings
from clipforge.review.previews import resend_pending_previews, send_pending_previews, send_pending_vod_proposals
from clipforge.review.remote import restart_if_requested
from clipforge.review.service import (
    ReviewHooks,
    StaleAction,
    approve_clip,
    reject_clip,
    skip_tonight,
)
from clipforge.review.views import costs_text, queue_text, status_text
from clipforge.schemas import BrandDecision, RejectReason
from clipforge.track.reconcile import (
    ReconcileError,
    apply_amount_reply,
    choose_decision,
    clear_pending_amount,
    next_open_submission,
    reconcile_prompt,
)

log = logging.getLogger(__name__)

TICK_S = 15.0
HEARTBEAT_EVERY_S = 60.0

Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]


def is_owner_chat(chat_id: int | None, owner_chat_id: int | None) -> bool:
    """True only for the configured owner chat. No owner configured means nobody is the owner."""
    return chat_id is not None and owner_chat_id is not None and chat_id == owner_chat_id


@dataclass
class BotDeps:
    settings: Settings
    factory: sessionmaker[Session]
    notifier: Notifier
    hooks: ReviewHooks = field(default_factory=ReviewHooks)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    # Ask Clipforge (review/assistant.py): (question, the bot message he replied to, now) -> reply. Blocking.
    ask: Callable[[str, str | None, datetime], Answer] | None = None
    # 2026-12-17: (alert kind, alert text, now) -> a diagnosis Clipforge sends by itself. Blocking.
    diagnose: Callable[[str, str, datetime], Answer] | None = None
    joiner_factory: Callable[[], Any] | None = None  # actions: join / check campaigns (paced browser)
    rechecker_factory: Callable[[], Any] | None = None


@dataclass
class Outcome:
    """What a button press did: a toast, then optionally a new keyboard and/or a follow-up message."""

    toast: str
    markup: InlineKeyboardMarkup | None = None
    clear_keyboard: bool = True
    reply: str | None = None
    reply_markup: InlineKeyboardMarkup | None = None


ActionHandler = Callable[[BotDeps, list[str], int | None], Awaitable[Outcome]]


def _deps(context: ContextTypes.DEFAULT_TYPE) -> BotDeps:
    deps = context.application.bot_data["deps"]
    assert isinstance(deps, BotDeps)
    return deps


def _from_owner(update: Update, deps: BotDeps) -> bool:
    chat = update.effective_chat
    return is_owner_chat(chat.id if chat else None, deps.settings.secrets.telegram_owner_chat_id)


def owner_only(handler: Handler) -> Handler:
    @wraps(handler)
    async def guarded(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _from_owner(update, _deps(context)):
            return
        await handler(update, context)

    return guarded


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1: stop every update that is not from the owner chat before any other handler sees it."""
    if not _from_owner(update, _deps(context)):
        log.info("ignored update from a non-owner chat")
        raise ApplicationHandlerStop


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------


async def _reply(update: Update, text: str) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(text)


@owner_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(
        update,
        "Questions? Just type them here, or reply to any of my messages and ask about it.\n"
        "Commands (optional): /status  /queue  /skip  /costs  /reconcile",
    )


@owner_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps(context)
    with session_scope(deps.factory) as session:
        text = status_text(session, deps.settings, deps.clock())
    await _reply(update, text)


@owner_only
async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tonight's slots and counts, then every clip waiting for review again with its video and buttons."""
    deps = _deps(context)
    with session_scope(deps.factory) as session:
        text = queue_text(session, deps.settings, deps.clock())
    await _reply(update, text)
    sent = await resend_pending_previews(deps.factory, deps.settings, deps.notifier)
    if not sent:
        await _reply(update, "No clips are waiting for your review.")


@owner_only
async def cmd_costs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps(context)
    with session_scope(deps.factory) as session:
        text = costs_text(session, deps.settings, deps.clock())
    await _reply(update, text)


@owner_only
async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps(context)
    try:
        with session_scope(deps.factory) as session:
            skip_tonight(session, deps.settings, deps.clock())
    except StaleAction as exc:
        await _reply(update, str(exc))
        return
    await _reply(update, "Tonight is skipped. Nothing will publish; approved clips stay queued for the next evening.")


@owner_only
async def cmd_brief(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/brief <discovered id> <brief text>: check a campaign brief you pasted (after joining it by hand)."""
    deps = _deps(context)
    msg = update.effective_message
    text = (msg.text or "") if msg is not None else ""
    parts = text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await _reply(update, "Send it as: /brief <id> <the full brief>  (the id is in the JOIN? message)")
        return
    await _reply(update, "Checking the brief (about a minute)...")
    try:
        result = await asyncio.to_thread(_check_brief, deps, int(parts[1]), parts[2])
    except Exception as exc:  # noqa: BLE001 - tell the operator, never crash the bot
        log.exception("brief check failed")
        result = f"Could not check the brief: {type(exc).__name__}"
    await _reply(update, result)


def _check_brief(deps: BotDeps, discovered_id: int, brief: str) -> str:
    from clipforge.crweb.join import apply_operator_brief
    from clipforge.rank.claude_client import ClaudeClient

    claude = ClaudeClient.from_settings(deps.settings, deps.factory)
    return apply_operator_brief(deps.settings, deps.factory, discovered_id, brief, claude=claude)


@owner_only
async def cmd_posturl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/posturl <post id> <link>: give the bot the link of a post the platform published but has not released yet."""
    deps = _deps(context)
    args = context.args or []
    if len(args) != 2 or not args[0].isdigit():
        await _reply(update, "Send it as: /posturl <post id> <link>  (the post id is in the SUBMIT NOW message)")
        return
    try:
        with session_scope(deps.factory) as session:
            post = attach_post_url(session, deps.settings, int(args[0]), args[1], deps.clock())
            sub = submission_for(session, post)
            deadline = "" if sub is None else f"\nDeadline: {sub.deadline_at.astimezone(deps.settings.app.tz):%H:%M}"
            platform = post.platform.value
    except PostUrlError as exc:
        await _reply(update, str(exc))
        return
    await _reply(update, f"Post {args[0]} ({platform}): link saved. It is now a live post.{deadline}")


# --------------------------------------------------------------------------------------------------
# Buttons
# --------------------------------------------------------------------------------------------------


async def _approve(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    clip_id = keyboards.int_part(parts)
    stamp = keyboards.int_part(parts, 1)
    with session_scope(deps.factory) as session:
        approve_clip(session, clip_id, stamp=stamp, now=deps.clock(), message_id=message_id)
    return Outcome("Approved", reply="Approved. Before posting, I'll ask you to tap Post tonight.")


async def _reject_menu(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    clip_id = keyboards.int_part(parts)
    stamp = keyboards.int_part(parts, 1)
    return Outcome("Why?", markup=keyboards.reject_reason_keyboard(clip_id, stamp), clear_keyboard=False)


async def _reject(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    clip_id = keyboards.int_part(parts)
    stamp = keyboards.int_part(parts, 1)
    try:
        reason = RejectReason(parts[2])
    except (IndexError, ValueError) as exc:
        raise ValueError("bad reject reason") from exc
    with session_scope(deps.factory) as session:
        reject_clip(session, clip_id, reason, stamp=stamp, now=deps.clock(), message_id=message_id)
    return Outcome("Rejected", reply="Rejected. It won't be posted.")


async def _new_hook(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    clip_id = keyboards.int_part(parts)
    return Outcome("Working...", clear_keyboard=False, reply=await deps.hooks.new_hook(clip_id))


async def _better_moment(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    clip_id = keyboards.int_part(parts)
    stamp = keyboards.int_part(parts, 1)
    return Outcome("Working...", clear_keyboard=False, reply=await deps.hooks.better_moment(clip_id, stamp))


async def _shorter(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    clip_id = keyboards.int_part(parts)
    return Outcome("Working...", clear_keyboard=False, reply=await deps.hooks.shorter(clip_id))


async def _arm(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    day = date.fromisoformat(parts[0])  # ValueError -> "Unknown button"
    with session_scope(deps.factory) as session:
        arm_evening(session, deps.settings, deps.clock(), day=day)
    return Outcome("Posting tonight", reply="OK, tonight's clips will post. You'll get one message with the result.")


async def _skip(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    day = date.fromisoformat(parts[0])
    with session_scope(deps.factory) as session:
        skip_from_button(session, deps.settings, deps.clock(), day=day)
    return Outcome("Skipped", reply="OK, nothing posts tonight. Your approved clips wait for tomorrow.")


async def _submitted(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    with session_scope(deps.factory) as session:
        sub = mark_submitted(session, keyboards.int_part(parts), deps.clock())
        late = " (after the deadline)" if "after the deadline" in sub.note else ""
    return Outcome("Marked submitted", reply=f"Submission {sub.id}: submitted{late}.")


async def _hand_done(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    with session_scope(deps.factory) as session:
        hand_done(session, keyboards.int_part(parts), deps.clock())
    return Outcome("Thanks", reply="Got it: marked submitted.")


async def _hand_missed(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    with session_scope(deps.factory) as session:
        hand_missed(session, keyboards.int_part(parts), deps.clock())
    return Outcome("OK", reply="OK, marked as not submitted.")


async def _missed(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    with session_scope(deps.factory) as session:
        sub = mark_missed(session, keyboards.int_part(parts), deps.clock())
    return Outcome("Marked missed", reply=f"Submission {sub.id}: marked missed.")


async def _vod(deps: BotDeps, parts: list[str], message_id: int | None, *, add: bool) -> Outcome:
    from clipforge.ingest.twitch_helix import decide

    proposal_id = keyboards.int_part(parts)
    with session_scope(deps.factory) as session:
        text = decide(session, deps.settings, proposal_id, add=add, now=deps.clock())
    return Outcome("Added" if add else "Dismissed", reply=text)


async def _vod_add(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    return await _vod(deps, parts, message_id, add=True)


async def _vod_dismiss(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    return await _vod(deps, parts, message_id, add=False)


async def _rules_confirm(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    from clipforge.discover.confirm import confirm_group

    campaign_id = keyboards.int_part(parts)
    if len(parts) < 2:
        raise ValueError("no rule group")
    with session_scope(deps.factory) as session:
        text = confirm_group(session, deps.settings, campaign_id, parts[1])
    return Outcome("Confirmed", reply=text)


ACTION_HANDLERS: dict[str, ActionHandler] = {
    keyboards.APPROVE: _approve,
    keyboards.REJECT: _reject_menu,
    keyboards.REJECT_REASON: _reject,
    keyboards.NEW_HOOK: _new_hook,
    keyboards.SHORTER: _shorter,
    keyboards.BETTER_MOMENT: _better_moment,
    keyboards.ARM: _arm,
    keyboards.SKIP: _skip,
    keyboards.SUBMITTED: _submitted,
    keyboards.MISSED: _missed,
    keyboards.HAND_DONE: _hand_done,
    keyboards.HAND_MISSED: _hand_missed,
    keyboards.VOD_ADD: _vod_add,
    keyboards.VOD_DISMISS: _vod_dismiss,
    keyboards.RULES_CONFIRM: _rules_confirm,
}


@owner_only
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps(context)
    query = update.callback_query
    if query is None:
        return
    try:
        action, parts = keyboards.decode(query.data or "")
        handler = ACTION_HANDLERS[action]
    except (ValueError, KeyError):
        await query.answer("Unknown button", show_alert=True)
        return
    message_id = query.message.message_id if query.message is not None else None
    try:
        outcome = await handler(deps, parts, message_id)
    except StaleAction as exc:
        await query.answer(str(exc)[:200], show_alert=True)
        return
    except ReconcileError as exc:
        await query.answer(exc.message[:200], show_alert=True)
        return
    except ValueError:
        await query.answer("Unknown button", show_alert=True)
        return
    await query.answer(outcome.toast)
    if outcome.markup is not None or outcome.clear_keyboard:
        with contextlib.suppress(Exception):  # message may be too old to edit; the action already happened
            await query.edit_message_reply_markup(reply_markup=outcome.markup)
    if outcome.reply and query.message is not None:
        if outcome.reply_markup is not None:
            await query.message.reply_text(outcome.reply, reply_markup=outcome.reply_markup)
        else:
            await query.message.reply_text(outcome.reply)


# --------------------------------------------------------------------------------------------------
# /reconcile (PRD §4.4): walk the open submissions, oldest first
# --------------------------------------------------------------------------------------------------


def _next_prompt(deps: BotDeps) -> tuple[str, InlineKeyboardMarkup | None]:
    with session_scope(deps.factory) as session:
        sub = next_open_submission(session)
        if sub is None:
            return "Nothing left to reconcile.", None
        return reconcile_prompt(session, sub, deps.settings), keyboards.reconcile_keyboard(sub.id)


@owner_only
async def cmd_reconcile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    deps = _deps(context)
    with session_scope(deps.factory) as session:
        clear_pending_amount(session)  # a fresh walk drops an unanswered amount question
    text, markup = _next_prompt(deps)
    if update.effective_message is not None:
        await update.effective_message.reply_text(text, reply_markup=markup)


async def _reconcile(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    sub_id = keyboards.int_part(parts)
    try:
        decision = BrandDecision(parts[1])
    except (IndexError, ValueError) as exc:
        raise ValueError("bad decision") from exc
    with session_scope(deps.factory) as session:
        needs_amount = choose_decision(session, sub_id, decision, deps.clock())
    if needs_amount:
        return Outcome(decision.value.capitalize(), reply="Reply with the total $ amount paid so far, or 0.")
    text, markup = _next_prompt(deps)
    return Outcome(decision.value.capitalize(), reply=text, reply_markup=markup)


ACTION_HANDLERS[keyboards.RECONCILE] = _reconcile


@owner_only
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A plain message from the owner is the answer to an open "$ amount" question, if there is one."""
    deps = _deps(context)
    message = update.effective_message
    text = getattr(message, "text", None)
    if message is None or not text:
        return
    chatlog.note(deps.settings, "in", text, message_id=getattr(message, "message_id", None), now=deps.clock())
    try:
        with session_scope(deps.factory) as session:
            sub = apply_amount_reply(session, text, deps.clock())
            saved = None if sub is None else f"Saved: #{sub.id} {sub.brand_decision.value}, paid ${sub.paid_usd:.2f}."
    except ValueError:
        await message.reply_text("Send the amount as a number, like 12.50 or 0.")
        return
    except ReconcileError as exc:
        await message.reply_text(exc.message)
        return
    if saved is None:
        await _ask(deps, update, context, text)  # no open "$ amount" question: it's a question for the assistant
        return
    prompt, markup = _next_prompt(deps)
    await message.reply_text(f"{saved}\n\n{prompt}", reply_markup=markup)


async def _ask(deps: BotDeps, update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Ask Clipforge: answer a question in the chat. The message he replied to (if any) is what he asks about."""
    message = update.effective_message
    if deps.ask is None or message is None:
        return
    replied = getattr(message, "reply_to_message", None)
    about = (getattr(replied, "text", None) or getattr(replied, "caption", None)) if replied is not None else None
    chat = update.effective_chat
    bot = getattr(context, "bot", None)
    if bot is not None and chat is not None:
        with contextlib.suppress(Exception):  # "typing..." is a nicety
            await bot.send_chat_action(chat_id=chat.id, action="typing")
    answer = await asyncio.to_thread(deps.ask, text, about, deps.clock())
    chatlog.note(deps.settings, "out", answer.reply, now=deps.clock())
    if answer.action is None:
        await message.reply_text(answer.reply[:4000])
        return
    with session_scope(deps.factory) as session:
        action = actions.describe(session, deps.settings, answer.action)  # Confirm text built in code
        nonce = actions.store_pending(session, action, deps.clock()) if action is not None else None
    if action is None or nonce is None:
        await message.reply_text(answer.reply[:4000] + "\n\n(I couldn't find what you meant; say it another way.)")
        return
    await message.reply_text(
        f"{answer.reply[:3500]}\n\nConfirm: {action.summary}", reply_markup=keyboards.action_keyboard(nonce)
    )


SLOW_ACTIONS = frozenset({"check_campaigns", "join_campaign", "new_hook", "shorter", "better_moment"})


def _runtime(deps: BotDeps) -> actions.Runtime:
    return actions.Runtime(
        settings=deps.settings, factory=deps.factory, clock=deps.clock, new_hook=deps.hooks.new_hook,
        shorter=deps.hooks.shorter, better_moment=deps.hooks.better_moment, joiner_factory=deps.joiner_factory,
        rechecker_factory=deps.rechecker_factory,
    )  # fmt: skip


async def _action_ok(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    """Carson tapped Confirm: run the proposed action (a human action, actor operator)."""
    with session_scope(deps.factory) as session:
        action = actions.take_pending(session, keyboards.int_part(parts), deps.clock())
    if action.kind not in SLOW_ACTIONS:
        return Outcome("Done", reply=await actions.execute(_runtime(deps), action))

    async def run() -> None:
        try:
            text = await actions.execute(_runtime(deps), action)
        except StaleAction as exc:
            text = str(exc)
        except Exception:  # noqa: BLE001 - tell him plainly; details in the log
            log.exception("action %s failed", action.kind)
            text = "That didn't work. Ask me what went wrong and I'll look into it."
        with contextlib.suppress(Exception):
            await deps.notifier.send_text(text)

    task = asyncio.get_running_loop().create_task(run())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return Outcome("On it", reply="On it. This can take a few minutes; I'll message you when it's done.")


async def _action_no(deps: BotDeps, parts: list[str], message_id: int | None) -> Outcome:
    with session_scope(deps.factory) as session:
        actions.cancel_pending(session)
    return Outcome("Cancelled", reply="OK, nothing done.")


_BACKGROUND: set[asyncio.Task[None]] = set()
ACTION_HANDLERS[keyboards.ACTION_OK] = _action_ok
ACTION_HANDLERS[keyboards.ACTION_NO] = _action_no


# --------------------------------------------------------------------------------------------------
# Background tasks and wiring
# --------------------------------------------------------------------------------------------------


async def background_tick(deps: BotDeps, *, beat: bool) -> None:
    """One pass of the bot's periodic work. Each part is isolated: one failure never stops the others."""
    if beat:
        heartbeat.beat(deps.settings.heartbeat_dir, "bot")
        try:
            restart_if_requested(deps.factory, "bot")  # Carson confirmed a restart in Telegram (2026-12-17)
        except Exception as exc:
            log.exception("bot background step restart check failed")
            restart_on_db_io_error(exc, service="bot", heartbeat_dir=deps.settings.heartbeat_dir)
    for name, step in (
        ("previews", lambda: send_pending_previews(deps.factory, deps.settings, deps.notifier)),
        ("alerts", lambda: deliver_pending_alerts(deps.factory, deps.notifier, on_problem=_problem_hook(deps))),
        ("vod proposals", lambda: send_pending_vod_proposals(deps.factory, deps.notifier)),
        ("rule confirmations", lambda: send_pending_confirmations(deps.factory, deps.notifier)),
    ):
        try:
            await step()
        except Exception as exc:
            log.exception("bot background step %s failed", name)
            restart_on_db_io_error(exc, service="bot", heartbeat_dir=deps.settings.heartbeat_dir)
    try:
        with session_scope(deps.factory) as session:
            check_worker_heartbeat(session, deps.settings, deps.clock())
    except Exception as exc:
        log.exception("bot background step watchdog failed")
        restart_on_db_io_error(exc, service="bot", heartbeat_dir=deps.settings.heartbeat_dir)


def _problem_hook(deps: BotDeps) -> Callable[[str, str, str], None]:
    """A failure alert was just passed: look into it in the background and tell Carson (once per kind per day)."""

    def hook(kind: str, entity_id: str, detail: str) -> None:
        if deps.diagnose is None:
            return
        with session_scope(deps.factory) as session:
            if not should_diagnose(session, deps.settings, kind, entity_id, deps.clock()):
                return
        task = asyncio.get_running_loop().create_task(_send_diagnosis(deps, kind, detail))
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)

    return hook


async def _send_diagnosis(deps: BotDeps, kind: str, detail: str) -> None:
    assert deps.diagnose is not None
    try:
        answer = await asyncio.to_thread(deps.diagnose, kind, detail, deps.clock())
        if answer.reply in (UNAVAILABLE, LIMIT_REACHED, OFF):
            return  # nothing useful to say; the alert itself (if any) already went out
        text, markup = answer.reply[:4000], None
        if answer.action is not None:
            with session_scope(deps.factory) as session:
                action = actions.describe(session, deps.settings, answer.action)
                nonce = actions.store_pending(session, action, deps.clock()) if action is not None else None
            if action is not None and nonce is not None:
                text = f"{answer.reply[:3500]}\n\nConfirm: {action.summary}"
                markup = keyboards.action_keyboard(nonce)
        await deps.notifier.send_text(text, markup)
    except Exception:  # noqa: BLE001 - a diagnosis is a bonus; the failure is logged and alerted already
        log.exception("diagnosis of %s failed", kind)


async def _background(app: Application) -> None:  # type: ignore[type-arg]
    deps = app.bot_data["deps"]
    last_beat = 0.0
    loop = asyncio.get_running_loop()
    while True:
        now = loop.time()
        beat = now - last_beat >= HEARTBEAT_EVERY_S
        if beat:
            last_beat = now
        await background_tick(deps, beat=beat)
        await asyncio.sleep(TICK_S)


async def _post_init(app: Application) -> None:  # type: ignore[type-arg]
    app.bot_data["background"] = asyncio.create_task(_background(app))


async def _post_shutdown(app: Application) -> None:  # type: ignore[type-arg]
    task = app.bot_data.get("background")
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def register_handlers(app: Application) -> None:  # type: ignore[type-arg]
    app.add_handler(TypeHandler(Update, gate), group=-1)
    for name, fn in (
        ("start", cmd_help),
        ("help", cmd_help),
        ("status", cmd_status),
        ("queue", cmd_queue),
        ("costs", cmd_costs),
        ("skip", cmd_skip),
        ("reconcile", cmd_reconcile),
        ("posturl", cmd_posturl),
        ("brief", cmd_brief),
    ):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))


def build_application(
    settings: Settings,
    *,
    factory: sessionmaker[Session],
    notifier: Notifier | None = None,
    hooks: ReviewHooks | None = None,
) -> Application:  # type: ignore[type-arg]
    token = settings.secrets.telegram_bot_token
    if token is None or settings.secrets.telegram_owner_chat_id is None:
        raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID must be set to run the bot")
    app = (
        Application.builder()
        .token(token.get_secret_value())
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.bot_data["deps"] = BotDeps(
        settings=settings,
        factory=factory,
        notifier=notifier or notifier_from_settings(settings),
        hooks=hooks or ReviewHooks(),
        ask=make_asker(settings, factory) if settings.app.assistant.enabled else None,
        diagnose=make_diagnoser(settings, factory) if settings.app.assistant.enabled else None,
        joiner_factory=lambda: make_joiner(settings, factory),
        rechecker_factory=lambda: make_rechecker(settings, factory),
    )
    register_handlers(app)
    return app


def run_bot(settings: Settings, *, hooks: ReviewHooks | None = None) -> None:
    """`cf bot`: run the bot until stopped. New hook / Shorter use `pipeline.make_review_hooks` (Phase 2)."""
    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        factory = make_session_factory(engine)
        with session_scope(factory) as session:
            report_db_io_restart(session, settings.heartbeat_dir, "bot")
        if hooks is None:
            from clipforge.pipeline import make_review_hooks  # lazy: the pipeline imports review modules

            hooks = make_review_hooks(settings, factory)
        app = build_application(settings, factory=factory, hooks=hooks)
        log.info("bot starting (publish mode %s)", settings.publish_mode.value)
        app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
    finally:
        engine.dispose()
