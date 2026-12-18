"""Ask Clipforge: Carson types a question in the Telegram chat (or replies to one of the bot's messages) and gets a
short answer (2026-12-06: he is usually away from the laptop and cannot ask Claude Code).

2026-12-17 (v4): the assistant sees the recent chat both ways (`chatlog`, so it knows what it told him) and
investigates with read-only tools (`review/tools.py`: events, service logs, job outcomes, clip and source history,
finder picks, a database check) in a tool loop before it answers. `diagnose()` runs the same loop by itself when a
failure alert is delivered (`DIAGNOSE_KINDS`, once per kind per day) and proposes a fix to confirm.

Answers only: nothing here changes any state besides its own log (an `events` row per question, entity
`assistant`) and a short history in `flags`. The model sees a guide (`prompts/assistant.md`) and a read-only snapshot
built from the database, in Eastern time; secrets are never put in it (and are scrubbed from it as a second line of
defence). Limits: `assistant.max_questions_per_day` and `assistant.daily_cap_usd` (costs service `assistant`), plus
the monthly cap every Anthropic call already checks.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from string import Template
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs, heartbeat
from clipforge.config import Settings
from clipforge.db import (
    CampaignRow,
    ClipRow,
    CostRow,
    DiscoveredCampaignRow,
    EveningRow,
    EventRow,
    PostRow,
    SubmissionRow,
    record_event,
    session_scope,
)
from clipforge.publish.queries import lineage
from clipforge.rank.claude_client import nullable, strict_object
from clipforge.rank.prompts import load_prompt
from clipforge.review import actions, alerts, chatlog, tools
from clipforge.review.service import get_flag, set_flag
from clipforge.schemas import CampaignStatus, ClipState, Slot

log = logging.getLogger(__name__)

SERVICE = "assistant"  # costs.service for the daily cap
ENTITY = "assistant"  # events.entity: one row per question (what confused Carson, for the next Claude Code session)
HISTORY_FLAG = "assistant_history"
HISTORY_TURNS = 10
HISTORY_HOURS = 24
MAX_SNAPSHOT_CHARS = 20_000  # about 6k tokens
MAX_QUESTION_CHARS = 1_000
MAX_ABOUT_CHARS = 3_000

UNAVAILABLE = "I couldn't answer right now (the AI service didn't respond). Try again in a minute."
# 2026-12-17: every failure used to say UNAVAILABLE, even when the AI service refused our request (a bug on our side
# that no retry fixes). Now the reply says what kind of failure it was, and a bug raises `assistant_failed`.
BUSY = "The AI service is busy or slow right now. Ask again in a minute."
BROKEN = (
    "Something on my side is broken, so I can't answer (the AI service refused my request). I've recorded it.\n"
    "Paste this to Claude Code: The Telegram assistant fails on every question: {error}"
)
SPEND_CAP = "The monthly AI spending limit is reached, so I can't answer until it's raised or the month ends."
NO_CREDIT = (
    "Your Claude (Anthropic) account is out of credit, so I can't answer. Add credit at console.anthropic.com, "
    "under Billing."
)
LIMIT_REACHED = "That's my limit of questions for today. Ask again tomorrow."
OFF = "Questions are turned off right now."
CONVERSATION_HOURS = 48
CONVERSATION_LINES = 30
DIAGNOSE_KINDS = frozenset(
    {
        alerts.JOB_FAILED,
        alerts.DB_IO_ERROR,
        alerts.SELFTEST_FAILED,
        alerts.PIPELINE_STAGE_FAILED,
        alerts.PUBLISH_FAILED,
        alerts.PUBLISH_UNKNOWN,
        alerts.SLOT_MISSED,
        alerts.CHAT_STOPPED,
        alerts.RENDER_FAILED,
    }
)


# --------------------------------------------------------------------------------------------------
# The read-only snapshot
# --------------------------------------------------------------------------------------------------


def _at(settings: Settings, when: datetime | None) -> str:
    if when is None:
        return "unknown"
    return f"{when.astimezone(settings.app.tz):%a %b %d %H:%M}"


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "never seen"
    if seconds < 120:
        return "running (seen just now)"
    return f"NOT seen for {seconds / 60:.0f} min (laptop asleep or stopped?)"


def _line(text: str | None, limit: int = 220) -> str:
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return alerts.redact_urls(first)[:limit]


def _system(session: Session, settings: Settings, now: datetime) -> list[str]:
    from clipforge.crweb.browser import halted

    mode = settings.publish_mode.value
    meaning = {"live": "real public posts", "private": "test posts only he can see", "dry_run": "nothing really posted"}
    lines = ["System:", f"- Posting mode: {mode} ({meaning.get(mode, mode)})"]
    for name in ("worker", "bot", "chat"):
        lines.append(f"- {name} process: {_age(heartbeat.age_s(settings.heartbeat_dir, name))}")
    spent = costs.month_to_date(session, settings.app, now=now)
    lines.append(f"- AI spend this month: ${spent:.2f} of ${settings.app.monthly_api_cap_usd:.2f}")
    paused = costs.is_paused(session)
    lines.append(f"- Clip-making: {'PAUSED: ' + _line(paused) if paused else 'not paused'}")
    lines.append(f"- Clip-making run right now: {_run_now(settings, now)}")
    halt = halted(session)
    lines.append(
        "- Auto-submit to Content Rewards: "
        + (f"STOPPED ({_line(halt, 160)}); hand-submit messages are sent instead" if halt else "on")
    )
    return lines


def _run_now(settings: Settings, now: datetime) -> str:
    import json

    from clipforge.scheduler.worker import run_marker_path

    try:
        data = json.loads(run_marker_path(settings).read_text())
        started = datetime.fromisoformat(str(data["started"]))
    except (OSError, ValueError, KeyError, TypeError):
        return "none"
    how = "started from Telegram (rerun)" if data.get("rerun") else "the scheduled nightly run"
    mins = max(0, int((now - started).total_seconds() // 60))
    return (
        f"IN PROGRESS since {_at(settings, started)} ({mins} min so far), {how}. While it runs, the worker log shows "
        "its job (nightly_pipeline or rerun_watch) as 'skipped: maximum number of running instances reached' every "
        "minute: that means busy, not stuck. Its clips and summary come when it finishes."
    )


def _tonight(session: Session, settings: Settings, now: datetime) -> list[str]:
    tz = settings.app.tz
    day = now.astimezone(tz).date()
    row = session.get(EveningRow, day)
    state = "not armed yet (he has not tapped Post tonight)"
    if row is not None and row.skipped:
        state = "skipped (nothing posts tonight)"
    elif row is not None and row.armed_at is not None:
        state = "armed (he tapped Post tonight)"
    lines = [f"Tonight ({day:%a %b %d}): {state}"]
    slots = [Slot.model_validate(s) for s in row.slots_json] if row is not None and row.slots_json else []
    if not slots:  # 2026-12-18: without tonight's row it guessed "20:30" on a Friday; give the exact planned times
        from clipforge.publish.slots import plan_slots

        slots = plan_slots(settings.app, day)
    for slot in slots:
        label = "empty"
        if slot.clip_id is not None:
            clip = session.get(ClipRow, slot.clip_id)
            if clip is not None:
                lin = lineage(session, clip)
                label = f'{lin.campaign.name}: "{lin.candidate.hook or ""}"'
        lines.append(f"- slot {slot.at.astimezone(tz):%H:%M}: {label}")
    since = now - timedelta(hours=30)
    for post in session.scalars(select(PostRow).where(PostRow.created_at >= since).order_by(PostRow.id)):
        sub = session.scalar(select(SubmissionRow).where(SubmissionRow.post_id == post.id))
        lines.append(
            f"- [post_id={post.id} clip_id={post.clip_id}] post on {post.platform.value} at "
            f"{_at(settings, post.published_at or post.slot_at)}: "
            f"{post.state.value}{' (' + _line(post.error, 100) + ')' if post.error else ''}; "
            f"Content Rewards submission: {sub.state.value if sub else 'none'}"
            + (f" (deadline {_at(settings, sub.deadline_at)})" if sub else "")
            + (f"; note: {_line(sub.note, 160)}" if sub and sub.note else "")
        )
    return lines


def _clips(session: Session, settings: Settings) -> list[str]:
    counts = dict(session.execute(select(ClipRow.state, func.count()).group_by(ClipRow.state)).all())
    lines = [
        "Clips:",
        f"- waiting for his review: {counts.get(ClipState.PENDING_REVIEW, 0)}",
        f"- approved, waiting to post: {counts.get(ClipState.APPROVED, 0)}",
        f"- scheduled for tonight: {counts.get(ClipState.SCHEDULED, 0)}",
        f"- posted so far: {counts.get(ClipState.PUBLISHED, 0)}",
    ]
    listed = session.scalars(
        select(ClipRow)
        .where(ClipRow.state.in_([ClipState.PENDING_REVIEW, ClipState.APPROVED, ClipState.SCHEDULED]))
        .order_by(ClipRow.id.desc())
        .limit(15)
    ).all()
    for clip in listed:
        lin = lineage(session, clip)
        what = {"pending_review": "to review", "approved": "approved", "scheduled": "scheduled"}[clip.state.value]
        lines.append(
            f"  - [clip_id={clip.id}] {what}: {lin.campaign.name}, {clip.duration_s:.0f} sec, "
            f'"{lin.candidate.hook or ""}", made {_at(settings, clip.rendered_at)}'
        )
    return lines


def _campaigns(session: Session, settings: Settings) -> list[str]:
    lines = ["Campaigns (registered):"]
    rows = session.scalars(select(CampaignRow).order_by(CampaignRow.id)).all()
    if not rows:
        lines.append("- none")
    for camp in rows:
        why = session.scalar(
            select(EventRow.detail)
            .where(EventRow.entity == "campaign", EventRow.entity_id == str(camp.id))
            .order_by(EventRow.id.desc())
            .limit(1)
        )
        budget = f", ${camp.budget_remaining_usd:,.0f} budget left (as last read)" if camp.budget_remaining_usd else ""
        line = (
            f"- [campaign_id={camp.id}] {camp.name}: {camp.status.value}, ${camp.cpm_usd:.2f} per 1,000 views{budget}"
        )
        if camp.status is not CampaignStatus.ACTIVE and why:
            line += f"; last change: {_line(why, 160)}"
        lines.append(line)
    active = sum(1 for c in rows if c.status is CampaignStatus.ACTIVE)
    lines.append(f"- active now: {active}")
    return lines


def _discovery(session: Session, settings: Settings) -> list[str]:
    last = session.scalar(select(func.max(DiscoveredCampaignRow.last_seen_at)))
    if last is None:
        return ["Nightly campaign check: has not run yet."]
    rows = session.scalars(
        select(DiscoveredCampaignRow).where(DiscoveredCampaignRow.last_seen_at >= last - timedelta(hours=2))
    ).all()
    by: dict[str, int] = {}
    for r in rows:
        by[r.decision] = by.get(r.decision, 0) + 1
    meaning = {
        "filtered": "not a fit at a glance (pay, budget, platform, music/edits)",
        "skipped": "read, but a rule we can't do",
        "joined": "joined",
        "paused": "joined, then paused",
        "known": "already registered",
    }
    lines = [f"Nightly campaign check (last run {_at(settings, last)}): {len(rows)} GTA 6 campaigns seen"]
    for decision, n in sorted(by.items()):
        lines.append(f"- {n} {meaning.get(decision, decision)}")
    for r in rows:
        why = f"; {_line(r.reason, 160)}" if r.decision in ("skipped", "paused", "joined", "deferred") else ""
        lines.append(f"  - {r.title} (${r.rate_usd or 0:.2f}/1k) {r.url}: {r.decision}{why}")
    return lines


def _alerts(session: Session, settings: Settings, now: datetime) -> list[str]:
    rows = session.scalars(
        select(EventRow)
        .where(EventRow.entity == alerts.ALERT_ENTITY, EventRow.at >= now - timedelta(hours=48))
        .order_by(EventRow.id.desc())
        .limit(25)
    ).all()
    lines = ["Recent system notes (last 48 h, newest first; most were never sent to him):"]
    lines += [f"- {_at(settings, e.at)} {e.to_state}: {_line(e.detail)}" for e in rows] or ["- none"]
    return lines


def scrub(text: str, settings: Settings) -> str:
    """Second line of defence: no secret value ever leaves in a prompt."""
    for name in type(settings.secrets).model_fields:
        value = getattr(settings.secrets, name, None)
        raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
        if isinstance(raw, str) and len(raw) >= 6:
            text = text.replace(raw, "[hidden]")
    return text


snapshot_system = _system  # review/tools.py reuses these sections
snapshot_campaigns = _campaigns


def snapshot(session: Session, settings: Settings, now: datetime) -> str:
    """Read-only: what is going on right now, in Eastern time."""
    parts = [
        _system(session, settings, now),
        _tonight(session, settings, now),
        _clips(session, settings),
        _campaigns(session, settings),
        _discovery(session, settings),
        _alerts(session, settings, now),
    ]
    text = "\n\n".join("\n".join(p) for p in parts)
    return scrub(text, settings)[:MAX_SNAPSHOT_CHARS]


# --------------------------------------------------------------------------------------------------
# History, limits, the call
# --------------------------------------------------------------------------------------------------


def load_history(session: Session, now: datetime) -> list[dict[str, str]]:
    raw = get_flag(session, HISTORY_FLAG)
    try:
        items = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        return []
    cutoff = now - timedelta(hours=HISTORY_HOURS)
    keep = [
        i
        for i in items
        if isinstance(i, dict) and datetime.fromisoformat(i.get("at", "1970-01-01T00:00:00+00:00")) >= cutoff
    ]
    return keep[-HISTORY_TURNS:]


def save_history(session: Session, history: list[dict[str, str]]) -> None:
    set_flag(session, HISTORY_FLAG, json.dumps(history[-HISTORY_TURNS:]))


def limit_reason(session: Session, settings: Settings, now: datetime) -> str | None:
    cfg = settings.app.assistant
    start = costs.day_start_utc(now, settings.app.tz)
    asked = (
        session.scalar(
            select(func.count()).select_from(EventRow).where(EventRow.entity == ENTITY, EventRow.at >= start)
        )
        or 0
    )
    if asked >= cfg.max_questions_per_day:
        return f"{asked} questions today (max {cfg.max_questions_per_day})"
    spent = (
        session.scalar(
            select(func.coalesce(func.sum(CostRow.usd), 0.0)).where(CostRow.service == SERVICE, CostRow.at >= start)
        )
        or 0.0
    )
    if spent >= cfg.daily_cap_usd:
        return f"${spent:.2f} spent today (max ${cfg.daily_cap_usd:.2f})"
    return None


def messages_for(history: list[dict[str, str]], user_turn: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in history:
        out.append({"role": "user", "content": item["q"]})
        out.append({"role": "assistant", "content": item["a"]})
    out.append({"role": "user", "content": user_turn})
    return out


ClientFactory = Callable[[], Any]  # -> object with .answer(model=, system=, messages=, max_tokens=, service=)


ARG_PROPS = {
    "clip_id": nullable({"type": "integer"}),
    "post_id": nullable({"type": "integer"}),
    "campaign_id": nullable({"type": "integer"}),
    "url": nullable({"type": "string"}),
    "reason": nullable({"type": "string"}),
    "anyway": nullable({"type": "boolean"}),
    "service": nullable({"type": "string", "enum": ["worker", "bot", "chat"]}),
}
SCHEMA = strict_object(
    {
        "reply": {"type": "string"},
        "action": nullable(
            strict_object(
                {
                    "kind": {"type": "string", "enum": sorted(actions.KINDS)},
                    "summary": {"type": "string"},
                    "args": strict_object(ARG_PROPS),
                }
            )
        ),
    }
)


@dataclass(frozen=True)
class Answer:
    reply: str
    action: actions.Action | None = None


def _kinds_text() -> str:
    return "\n".join(f"- {k}: {v}" for k, v in actions.KINDS.items())


def answer_question(
    settings: Settings,
    factory: sessionmaker[Session],
    question: str,
    *,
    about: str | None = None,
    now: datetime,
    client_factory: ClientFactory,
    actor: str = "operator",
) -> Answer:
    """The reply for one question, and an action to confirm if one fits (never raises for an API problem: a plain
    line instead). The action is only proposed: nothing runs until he taps Confirm. `actor` "system": a diagnosis
    Clipforge started itself (`diagnose`)."""
    cfg = settings.app.assistant
    if not cfg.enabled:
        return Answer(OFF)
    question = scrub(question.strip()[:MAX_QUESTION_CHARS], settings)  # a pasted secret is never stored or resent
    prompt = load_prompt("assistant")
    with session_scope(factory) as s:
        why = limit_reason(s, settings, now)
        if why is not None:
            log.info("assistant limit: %s", why)
            return Answer(LIMIT_REACHED)
        history = load_history(s, now)
        snap = snapshot(s, settings, now)
    talk = chatlog.render(
        chatlog.recent(settings, now=now, hours=CONVERSATION_HOURS, limit=CONVERSATION_LINES), settings
    )
    user_turn = Template(prompt.user).safe_substitute(
        now=f"{now.astimezone(settings.app.tz):%A %b %d, %H:%M}",
        snapshot=snap,
        conversation=talk,
        about=alerts.redact_urls(
            scrub((about or "(none: he did not reply to a specific message)")[:MAX_ABOUT_CHARS], settings)
        ),
        question=question,
        kinds=_kinds_text(),
    )
    action: actions.Action | None = None
    used: list[str] = []
    failed = False
    try:
        result = client_factory().tool_loop(
            model=cfg.model, system=prompt.system, messages=messages_for(history, user_turn), schema=SCHEMA,
            tools=tools.definitions(), run_tool=tools.make_runner(settings, factory, now),
            max_rounds=cfg.max_tool_rounds, max_tokens=cfg.max_tokens, service=SERVICE, effort=cfg.effort,
        )  # fmt: skip
        used = list(result.extra.get("tool_calls", []))
        data = result.data if isinstance(result.data, dict) else {}
        reply = scrub(str(data.get("reply") or "").strip(), settings) or UNAVAILABLE
        raw = data.get("action")
        if isinstance(raw, dict):
            raw = {**raw, "args": {k: v for k, v in (raw.get("args") or {}).items() if v is not None}}
            action = actions.parse(raw)
    except Exception as exc:  # noqa: BLE001 - any API, cap or network problem: one plain line, logged
        log.warning("assistant could not answer: %s: %s", type(exc).__name__, exc)
        reply, broken = failure_reply(exc)
        failed = True
        if broken:
            try:
                with session_scope(factory) as s:
                    alerts.raise_alert(
                        s, alerts.ASSISTANT_FAILED, "assistant",
                        scrub(f"Telegram assistant failed: {type(exc).__name__}: {exc}", settings)[:1500],
                    )  # fmt: skip
            except Exception:  # noqa: BLE001
                log.exception("could not record the assistant failure")
        reply = scrub(reply, settings)
    with session_scope(factory) as s:
        proposed = f"\nProposed: {action.kind} {action.args}" if action else ""
        looked = f"\nLooked at: {', '.join(used)}" if used else ""
        record_event(
            s, ENTITY, "question", None, "answered", actor=actor,
            detail=f"Q: {question}\nA: {reply}{proposed}{looked}"[:2000],
        )  # fmt: skip
        if not failed and reply != UNAVAILABLE:
            save_history(s, [*history, {"at": now.isoformat(), "q": question, "a": reply}])
    return Answer(reply, action)


def failure_reply(exc: BaseException) -> tuple[str, bool]:
    """(what Carson reads, whether it is a bug on our side that waiting will not fix)."""
    import anthropic

    if isinstance(exc, costs.AnthropicOutOfCredit):
        return NO_CREDIT, False
    if isinstance(exc, costs.SpendCapReached):
        return SPEND_CAP, False
    if isinstance(exc, (anthropic.APITimeoutError, anthropic.APIConnectionError, anthropic.RateLimitError)):
        return BUSY, False
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return BUSY, False  # 500, 529 overloaded
    error = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
    return BROKEN.format(error=error), True


DIAGNOSE_FLAG = "assistant_diagnosed"  # flag key prefix: <prefix>:<kind>:<local date>


def diagnose_question(kind: str, text: str) -> str:
    return (
        "[Not from Carson: Clipforge started this check itself because this problem was just recorded. "
        f"Problem kind: {kind}. Detail: {text}]\n"
        "Investigate with your tools (events, service_log, jobs, database_check, ...) and tell Carson in plain words: "
        "what broke, what it means for tonight's clips or posts, and whether it is already fixed. If one of the "
        "actions fixes it, propose it. If it needs a code change, say so and end with the 'Paste this to Claude "
        "Code' brief."
    )


def should_diagnose(session: Session, settings: Settings, kind: str, entity_id: str, now: datetime) -> bool:
    """At most once per kind per local day (per job for job_failed: a flaky poller must not use up the nightly
    run's diagnosis), only while questions are on, and never for Telegram itself being down (nothing to tell him)."""
    if kind not in DIAGNOSE_KINDS or not settings.app.assistant.enabled:
        return False
    which = f"{kind}:{entity_id}" if kind == alerts.JOB_FAILED else kind
    key = f"{DIAGNOSE_FLAG}:{which}:{now.astimezone(settings.app.tz).date().isoformat()}"
    if get_flag(session, key) is not None:
        return False
    set_flag(session, key, now.isoformat())
    return True


def diagnose(
    settings: Settings,
    factory: sessionmaker[Session],
    kind: str,
    text: str,
    *,
    now: datetime,
    client_factory: ClientFactory,
) -> Answer:
    """A failure was just reported: look into it and explain it (the bot sends the answer, with Confirm if a fix
    action fits)."""
    return answer_question(
        settings, factory, diagnose_question(kind, text), now=now, client_factory=client_factory, actor="system"
    )


def make_asker(settings: Settings, factory: sessionmaker[Session]) -> Callable[[str, str | None, datetime], Answer]:
    """What `cf bot` uses: a blocking call (the bot runs it in a thread)."""
    from clipforge.rank.claude_client import ClaudeClient

    def client() -> Any:
        return ClaudeClient.from_settings(settings, factory)

    def ask(question: str, about: str | None, now: datetime) -> Answer:
        return answer_question(settings, factory, question, about=about, now=now, client_factory=client)

    return ask


def make_diagnoser(settings: Settings, factory: sessionmaker[Session]) -> Callable[[str, str, datetime], Answer]:
    """What `cf bot` uses when a failure alert goes out: (kind, alert text, now) -> the diagnosis. Blocking."""
    from clipforge.rank.claude_client import ClaudeClient

    def client() -> Any:
        return ClaudeClient.from_settings(settings, factory)

    def run(kind: str, text: str, now: datetime) -> Answer:
        return diagnose(settings, factory, kind, text, now=now, client_factory=client)

    return run
