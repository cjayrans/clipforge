"""Read-only tools for the Telegram assistant (2026-12-17: Carson troubleshoots from his phone, rarely at the laptop).

Each tool reads the database, the chat log, a service's log file or the job outcomes and returns short plain text
(scrubbed, capped). Nothing here writes anything or touches `.env`. The model picks tools itself
(`ClaudeClient.tool_loop`); `run(name, args)` dispatches. Tool names avoid the engagement words COMPLIANCE #8 greps for.
"""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import CandidateRow, ClipRow, EventRow, SourceRow, session_scope
from clipforge.rank.claude_client import strict_object
from clipforge.review import chatlog

MAX_CHARS = 6000
SERVICES = ("worker", "bot", "chat")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict[str, Any]
    fn: Callable[[Session, Settings, datetime, dict[str, Any]], str]

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "strict": True,
            "input_schema": strict_object(self.properties),
        }


def _at(settings: Settings, when: datetime | None) -> str:
    if when is None:
        return "?"
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return f"{when.astimezone(settings.app.tz):%a %b %d %H:%M}"


def _int(args: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    v = args.get(key)
    return max(lo, min(hi, int(v))) if isinstance(v, (int, float)) and v > 0 else default  # 0 = default


# --------------------------------------------------------------------------------------------------


def _status(s: Session, settings: Settings, now: datetime, _a: dict[str, Any]) -> str:
    from clipforge.review.assistant import snapshot_system
    from clipforge.review.views import status_text

    return status_text(s, settings, now) + "\n\n" + "\n".join(snapshot_system(s, settings, now))


def _queue(s: Session, settings: Settings, now: datetime, _a: dict[str, Any]) -> str:
    from clipforge.review.views import queue_text

    return queue_text(s, settings, now)


def _costs(s: Session, settings: Settings, now: datetime, _a: dict[str, Any]) -> str:
    from clipforge.review.views import costs_text

    return costs_text(s, settings, now)


def _conversation(s: Session, settings: Settings, now: datetime, a: dict[str, Any]) -> str:
    hours = _int(a, "hours", 48, 1, 24 * 14)
    return chatlog.render(chatlog.recent(settings, now=now, hours=hours, limit=80), settings)


def _events(s: Session, settings: Settings, now: datetime, a: dict[str, Any]) -> str:
    hours = _int(a, "hours", 48, 1, 24 * 30)
    limit = _int(a, "limit", 40, 1, 100)
    q = select(EventRow).where(EventRow.at >= now - timedelta(hours=hours))
    if a.get("entity"):
        q = q.where(EventRow.entity == str(a["entity"]))
    if a.get("kind"):
        q = q.where(EventRow.to_state == str(a["kind"]))
    if a.get("entity_id"):
        q = q.where(EventRow.entity_id == str(a["entity_id"]))
    rows = s.scalars(q.order_by(EventRow.id.desc()).limit(limit)).all()
    lines = [
        f"- {_at(settings, e.at)} {e.entity}:{e.entity_id} {e.from_state or '-'}→{e.to_state or '-'}"
        f" ({e.actor or 'system'}): {' '.join((e.detail or '').split())[:500]}"
        for e in rows
    ]
    return "\n".join(lines) or "no matching events"


def _logs(s: Session, settings: Settings, now: datetime, a: dict[str, Any]) -> str:
    service = str(a.get("service") or "worker")
    if service not in SERVICES:
        return f"unknown service {service!r}; one of {', '.join(SERVICES)}"
    minutes = _int(a, "minutes", 120, 1, 60 * 24 * 7)
    max_lines = _int(a, "max_lines", 80, 1, 300)
    contains = str(a.get("contains") or "").lower()
    base = settings.data_dir / "logs" / f"{service}.log"
    files = [base.with_name(f"{base.name}.{i}") for i in (3, 2, 1)] + [base]
    cutoff = (now - timedelta(minutes=minutes)).astimezone(UTC).replace(tzinfo=None)
    out: deque[str] = deque(maxlen=max_lines)
    keep = False  # continuation lines (tracebacks) follow the line they belong to
    found = False
    for f in files:
        if not f.is_file():
            continue
        found = True
        with f.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stamp = _log_time(line)
                if stamp is not None:
                    keep = stamp >= cutoff and (not contains or contains in line.lower())
                if keep:
                    out.append(line.rstrip()[:400])
    if not found:
        return f"no log file for {service} yet (log files started 2026-12-17)"
    return "\n".join(out) or f"nothing in the {service} log in the last {minutes} min" + (
        f" containing {contains!r}" if contains else ""
    )


def _log_time(line: str) -> datetime | None:
    try:
        return datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")  # UTC (the containers run in UTC)
    except ValueError:
        return None


def _jobs(s: Session, settings: Settings, now: datetime, _a: dict[str, Any]) -> str:
    from clipforge.scheduler.worker import STARTED_KEY, build_jobs, jobs_path

    path = jobs_path(settings)
    try:
        state = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    started = state.get(STARTED_KEY)
    since = f"the worker started {_at(settings, datetime.fromisoformat(started))}" if started else "records began"
    lines = [f"(worker started {_at(settings, datetime.fromisoformat(started))})" if started else ""]
    for spec in build_jobs(settings):
        nxt = spec.trigger.get_next_fire_time(None, now.astimezone(settings.app.tz))
        st = state.get(spec.id) or {}
        if not isinstance(st, dict) or not st:
            last = f"no run recorded since {since}"
        else:
            outcome = "OK" if st.get("ok") else f"FAILED: {st.get('error')}"
            last = f"last ran {_at(settings, datetime.fromisoformat(st['at']))}: {outcome}"
        if st.get("ok") and st.get("last_error"):
            last += f" (last failure {_at(settings, datetime.fromisoformat(st['last_error_at']))}: {st['last_error']})"
        lines.append(f"- {spec.id}: {last}; next {_at(settings, nxt)}")
    return "\n".join(x for x in lines if x)


def _clip(s: Session, settings: Settings, now: datetime, a: dict[str, Any]) -> str:
    from clipforge.publish.queries import lineage
    from clipforge.review.views import why_line

    clip = s.get(ClipRow, int(a["clip_id"]))
    if clip is None:
        return "no such clip"
    lin = lineage(s, clip)
    events = s.scalars(
        select(EventRow).where(EventRow.entity == "clip", EventRow.entity_id == str(clip.id)).order_by(EventRow.id)
    ).all()
    lines = [
        f"clip {clip.id}: {clip.state.value}, {clip.duration_s:.0f}s, made {_at(settings, clip.rendered_at)}, "
        f"campaign {lin.campaign.name}, source {lin.source.id}, hook {lin.candidate.hook!r}",
        f"why picked: {why_line(lin.candidate) or lin.candidate.reasons or '-'}",
        "history:",
    ]
    lines += [
        f"- {_at(settings, e.at)} {e.from_state}→{e.to_state} ({e.actor}): {(e.detail or '')[:200]}" for e in events
    ]
    return "\n".join(lines)


def _source(s: Session, settings: Settings, now: datetime, a: dict[str, Any]) -> str:
    src = s.get(SourceRow, int(a["source_id"]))
    if src is None:
        return "no such source"
    events = s.scalars(
        select(EventRow).where(EventRow.entity == "source", EventRow.entity_id == str(src.id)).order_by(EventRow.id)
    ).all()
    n = len(s.scalars(select(CandidateRow.id).where(CandidateRow.source_id == src.id)).all())
    lines = [
        f"source {src.id}: {src.status.value}, {(src.duration_s or 0) / 3600:.1f} h, {n} candidates, "
        f"campaign {src.campaign_id}, url {src.url}",
        "history:",
    ]
    lines += [f"- {_at(settings, e.at)} {e.from_state}→{e.to_state}: {(e.detail or '')[:400]}" for e in events]
    return "\n".join(lines)


def _picks(s: Session, settings: Settings, now: datetime, a: dict[str, Any]) -> str:
    from clipforge.track.picks_report import report_picks

    sid = a.get("source_id")
    return report_picks(s, settings, str(a.get("since") or "3d"), int(sid) if sid else None)


def _db_check(s: Session, settings: Settings, now: datetime, _a: dict[str, Any]) -> str:
    db = settings.data_dir / "clipforge.db"
    files = (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
    sizes = ", ".join(f"{p.name} {p.stat().st_size / 1e6:.1f} MB" for p in files if p.is_file())
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute("PRAGMA quick_check").fetchall()
        finally:
            con.close()
        verdict = "ok" if rows == [("ok",)] else "; ".join(str(r[0]) for r in rows[:10])
    except sqlite3.Error as exc:
        verdict = f"could not check: {exc}"
    return f"database check (fresh read-only connection): {verdict}\nfiles: {sizes}"


def _campaigns(s: Session, settings: Settings, now: datetime, _a: dict[str, Any]) -> str:
    from clipforge.review.assistant import snapshot_campaigns

    return "\n".join(snapshot_campaigns(s, settings))


# Not nullable: the API allows at most 16 union-typed (nullable) parameters across all strict tools and the answer
# schema together (400 "Schemas contains too many parameters with union types", 2026-12-17: we had 19). Every tool
# parameter is required; 0 or "" means "use the default".
_INT = {"type": "integer", "description": "0 = default"}
_STR = {"type": "string", "description": "empty = any / default"}

TOOLS: tuple[Tool, ...] = (
    Tool("status", "Current state: posting mode, services alive, spend, pause, tonight's evening.", {}, _status),
    Tool("review_queue", "Clips waiting for review / approved / scheduled for tonight.", {}, _queue),
    Tool("spend", "AI and API spend this month by service.", {}, _costs),
    Tool(
        "conversation",
        "What Clipforge and Carson said in the Telegram chat (both directions), oldest first.",
        {"hours": _INT},
        _conversation,
    ),  # fmt: skip
    Tool(
        "events",
        "The audit log: every state change and alert with its full detail, newest first. Filter by entity "
        "(alert, clip, source, candidate, campaign, post, assistant, pipeline), kind (the new state, e.g. job_failed, "
        "pending_review, ranked) and/or entity_id.",
        {"entity": _STR, "kind": _STR, "entity_id": _STR, "hours": _INT, "limit": _INT},
        _events,
    ),
    Tool(
        "service_log",
        "Tail of a service's log file (worker runs the nightly clip-making and schedules; bot sends previews and "
        "answers; chat records Twitch chat). Times in the log are UTC. Use `contains` to filter (e.g. ERROR).",
        {"service": {"type": "string", "enum": list(SERVICES)}, "minutes": _INT, "contains": _STR, "max_lines": _INT},
        _logs,
    ),
    Tool(
        "jobs",
        "Every scheduled job: when it last ran, whether it worked (the error if not), and when it runs next.",
        {},
        _jobs,
    ),  # fmt: skip
    Tool(
        "clip_detail",
        "One clip: state, campaign, why it was picked, its history.",
        {"clip_id": {"type": "integer"}},
        _clip,
    ),  # fmt: skip
    Tool(
        "source_detail",
        "One stream/VOD: status, candidates, its history (download, rank, render notes).",
        {"source_id": {"type": "integer"}},
        _source,
    ),  # fmt: skip
    Tool(
        "finder_picks",
        "Why the finder picked each moment (crowd / Gemini scores, evidence) per stream.",
        {"since": _STR, "source_id": _INT},
        _picks,
    ),  # fmt: skip
    Tool(
        "database_check",
        "Integrity check of the database file on a fresh read-only connection, and file sizes.",
        {},
        _db_check,
    ),  # fmt: skip
    Tool("campaigns", "Registered campaigns, their status and last change.", {}, _campaigns),
)
BY_NAME = {t.name: t for t in TOOLS}


def definitions() -> list[dict[str, Any]]:
    return [t.definition() for t in TOOLS]


def make_runner(
    settings: Settings, factory: sessionmaker[Session], now: datetime
) -> Callable[[str, dict[str, Any]], str]:
    def run(name: str, args: dict[str, Any]) -> str:
        tool = BY_NAME.get(name)
        if tool is None:
            return f"unknown tool {name!r}"
        with session_scope(factory) as s:
            text = tool.fn(s, settings, now, args)
            s.rollback()  # read-only: never commit anything a tool might have touched
        text = chatlog.scrub(text, settings)
        return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"

    return run
