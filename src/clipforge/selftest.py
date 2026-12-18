"""`cf selftest`: prove the live system works end to end, run after every deploy (`make up`) and on demand.

Why (2026-12-17): every external service is mocked in the test suite, so a change can pass every test and still be
refused by the real service. That day the Telegram assistant passed its tests while the Anthropic API rejected every
question, and Carson found out from his phone. This runs the real request shapes against the real services:

- Anthropic: the assistant's tool loop exactly as the bot builds it (its prompt, tools and answer schema), both a
  round that calls a tool and a final round without tools; a forced-tool call on the ranking model and a JSON-schema
  call on the copy model (the shapes the pipeline uses).
- Gemini: one tiny text call per model (key, paid tier and model names; a Free Tier reply fails it).
- Groq: the transcription model is retrieved with the key (no audio).
- Telegram: the bot token works and the owner chat is reachable (no message is sent).
- Upload-Post: every platform of every account set is connected to its profile and needs no re-login.
- Content Rewards: each active campaign's page opens signed in and still takes submissions (one paced read).
- Local: the database, the worker's heartbeat and jobs record, every running service on the same build (2026-12-18: a
  partial deploy left the worker on old code that could no longer read the shared config), and disk space for a
  night's VOD.

It never publishes, approves, joins, submits or sends a Telegram message. A failure is recorded as a
`selftest_failed` alert, which reaches Telegram in plain words and gets a diagnosis. Cost: about $0.05 a run.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from clipforge import heartbeat
from clipforge.config import Settings
from clipforge.db import CampaignRow, session_scope

log = logging.getLogger(__name__)

SERVICE = "selftest"  # costs.service of its own calls (not counted in the assistant's daily cap)
MIN_FREE_GB = 60.0  # one night's VOD (up to ~25 GB) plus its MP4 rewrite and the renders
HEARTBEAT_MAX_S = 600
UPLOAD_POST_URL = "https://api.upload-post.com/api/uploadposts/users/{user}"  # docs.upload-post.com/api/user-profiles


@dataclass(frozen=True)
class Result:
    name: str
    ok: bool
    detail: str


Check = Callable[[Settings, sessionmaker[Session], datetime], str]


def _scrub(text_: str, settings: Settings) -> str:
    for secret in settings.secrets.secret_values():
        if len(secret) >= 6:
            text_ = text_.replace(secret, "[hidden]")
    return " ".join(text_.split())[:300]


# --- local ---------------------------------------------------------------------------------------------------------


def check_database(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    with session_scope(factory) as s:
        s.execute(text("SELECT 1"))
        n = s.scalar(select(CampaignRow.id).limit(1))
        s.rollback()
    return f"opens and reads (campaign rows: {'yes' if n is not None else 'none'})"


def check_worker(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    from clipforge.scheduler.worker import jobs_path

    age = heartbeat.age_s(settings.heartbeat_dir, "worker")
    if age is None or age > HEARTBEAT_MAX_S:
        raise RuntimeError(f"the worker heartbeat is {'missing' if age is None else f'{age / 60:.0f} min old'}")
    path = jobs_path(settings)
    if path.is_file():
        data = json.loads(path.read_text())  # raises on a damaged record
        if not isinstance(data, dict):
            raise RuntimeError("the jobs record is not an object")
    return f"heartbeat {age:.0f} s ago; jobs record readable"


SERVICES = ("worker", "bot", "chat")


def check_same_code(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    """Every running service (fresh heartbeat) started from the code this check runs (`heartbeat.code_fingerprint`)."""
    mine = heartbeat.code_fingerprint()
    running: list[str] = []
    problems: list[str] = []
    for name in SERVICES:
        age = heartbeat.age_s(settings.heartbeat_dir, name)
        if age is None or age > HEARTBEAT_MAX_S:
            continue  # not running (the worker check reports a missing worker)
        running.append(name)
        theirs = heartbeat.code_of(settings.heartbeat_dir, name)
        if theirs is None:
            problems.append(f"the {name} started before this check existed (older code): recreate it (make up)")
        elif theirs != mine:
            problems.append(f"the {name} runs different code than this build: recreate it (make up)")
    if problems:
        raise RuntimeError("; ".join(problems))
    return f"{', '.join(running) or 'no service'} on this build ({mine})"


def check_disk(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    free_gb = shutil.disk_usage(settings.data_dir).free / 1e9
    if free_gb < MIN_FREE_GB:
        raise RuntimeError(f"only {free_gb:.0f} GB free; a night's VOD needs about {MIN_FREE_GB:.0f} GB")
    return f"{free_gb:.0f} GB free"


# --- Anthropic -----------------------------------------------------------------------------------------------------


def _claude(settings: Settings, factory: sessionmaker[Session]) -> Any:
    from clipforge.rank.claude_client import ClaudeClient

    return ClaudeClient.from_settings(settings, factory)


def check_assistant(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    """The Telegram assistant's request exactly as `review.assistant.answer_question` builds it."""
    from clipforge.rank.prompts import load_prompt
    from clipforge.review import tools
    from clipforge.review.assistant import SCHEMA

    cfg = settings.app.assistant
    prompt = load_prompt("assistant")
    client = _claude(settings, factory)
    common: dict[str, Any] = {
        "model": cfg.model, "system": prompt.system, "schema": SCHEMA, "tools": tools.definitions(),
        "run_tool": tools.make_runner(settings, factory, now), "max_tokens": cfg.max_tokens, "service": SERVICE,
        "effort": cfg.effort,
    }  # fmt: skip
    ask = "Self-test from Claude Code, not from Carson: call the jobs tool once, then reply 'ok'. No action."
    first = client.tool_loop(messages=[{"role": "user", "content": ask}], max_rounds=2, **common)
    used = list(first.extra.get("tool_calls", []))
    if not isinstance(first.data, dict) or "reply" not in first.data:
        raise RuntimeError(f"the answer is not the expected JSON: {str(first.data)[:120]}")
    if "jobs" not in used:
        raise RuntimeError(f"the model did not use the jobs tool (used: {used or 'none'})")
    final = client.tool_loop(messages=[{"role": "user", "content": "Self-test: reply 'ok'."}], max_rounds=0, **common)
    if not isinstance(final.data, dict) or "reply" not in final.data:
        raise RuntimeError("the final round without tools did not return the expected JSON")
    return f"tool round and final round both answered ({cfg.model})"


def check_rank_model(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    from clipforge.rank.claude_client import strict_object

    model = settings.app.models.rank
    res = _claude(settings, factory).forced_tool(
        model=model, system="Self-test.", user="Score this moment 1 to 10: a streamer laughs.",
        tool_name="score", tool_description="Record a score.",
        input_schema=strict_object({"score": {"type": "integer"}}), max_tokens=200,
    )  # fmt: skip
    if not isinstance(res.data, dict) or "score" not in res.data:
        raise RuntimeError("no score in the forced tool answer")
    return f"forced tool answered ({model})"


def check_copy_model(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    from clipforge.rank.claude_client import strict_object

    model = settings.app.models.copy_
    res = _claude(settings, factory).json_output(
        model=model, system="Self-test.", user="Write a 3-word hook for a funny GTA moment.",
        schema=strict_object({"hook": {"type": "string"}}), max_tokens=1000, service=SERVICE,
    )  # fmt: skip
    if not isinstance(res.data, dict) or not res.data.get("hook"):
        raise RuntimeError("no hook in the JSON answer")
    return f"JSON-schema answer ({model})"


# --- other services ------------------------------------------------------------------------------------------------


def check_gemini(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    from clipforge.rank.crowd.gemini_client import GeminiClient

    g = settings.app.gemini
    client = GeminiClient.from_settings(settings, factory)
    models = list(dict.fromkeys([g.judge_model, g.skim_model]))
    for model in models:
        if client.ping(model).get("ok") is not True:
            raise RuntimeError(f"{model} did not answer as asked")
    return f"paid key answers ({', '.join(models)})"


def check_groq(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    import groq

    key = settings.secrets.groq_api_key
    if key is None or not key.get_secret_value():
        raise RuntimeError("GROQ_API_KEY is not set")
    model = settings.app.models.transcribe
    groq.Groq(api_key=key.get_secret_value(), max_retries=1, timeout=30).models.retrieve(model)
    return f"key works, {model} available"


def check_telegram(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    from telegram import Bot

    token, chat = settings.secrets.telegram_bot_token, settings.secrets.telegram_owner_chat_id
    if token is None or not token.get_secret_value() or chat is None:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or TELEGRAM_OWNER_CHAT_ID is not set")

    async def probe() -> str:
        async with Bot(token.get_secret_value()) as bot:
            me = await bot.get_me()
            await bot.get_chat(chat)  # read-only: the owner chat exists and the bot may write to it
            return str(me.username)

    return f"bot @{asyncio.run(probe())} reaches the owner chat"


def check_upload_post(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    """GET /api/uploadposts/users/{username} (docs.upload-post.com/api/user-profiles, read 2026-12-17): each
    `social_accounts.<platform>` is an object when connected, "" or null when not; `reauth_required` is true when the
    token expired (the docs show it on the profile and inside the connection, so both are checked)."""
    import httpx

    key = settings.secrets.upload_post_api_key
    if key is None or not key.get_secret_value():
        raise RuntimeError("UPLOAD_POST_API_KEY is not set")
    out = []
    with httpx.Client(timeout=30, headers={"Authorization": f"Apikey {key.get_secret_value()}"}) as http:
        for name, acct in settings.app.account_sets.items():
            r = http.get(UPLOAD_POST_URL.format(user=acct.upload_post_user))
            if r.status_code != 200:
                raise RuntimeError(f"profile {acct.upload_post_user}: HTTP {r.status_code}")
            body = r.json()
            profile = body.get("profile") or {}
            accounts = profile.get("social_accounts") or {}
            problems = []
            if profile.get("reauth_required") is True:
                problems.append("the profile needs a re-login")
            for p in acct.platforms:
                conn = accounts.get(p.value)
                if not isinstance(conn, dict):
                    problems.append(f"{p.value} not connected")
                elif conn.get("reauth_required") is True:
                    problems.append(f"{p.value} needs a re-login")
            if problems:
                raise RuntimeError(f"{name} ({acct.upload_post_user}): {'; '.join(problems)}")
            out.append(f"{name}: {', '.join(p.value for p in acct.platforms)} connected")
    return "; ".join(out)


def check_content_rewards(settings: Settings, factory: sessionmaker[Session], now: datetime) -> str:
    """One paced read of each active Content Rewards campaign's page with the stored login (contentrewards.com only,
    invariant 14): signed in, and the Submit button still on. No click."""
    from clipforge.compliance import ComplianceError
    from clipforge.crweb import pace
    from clipforge.crweb.browser import Browser, StopAutomation
    from clipforge.schemas import CampaignStatus

    if not settings.app.crweb.enabled:
        return "crweb disabled: skipped"
    browser = Browser(settings, factory)
    why = browser.usable()
    if why is not None:
        raise RuntimeError(why)
    with session_scope(factory) as s:
        camps = [
            (c.id, c.name, c.submission_url)
            for c in s.scalars(select(CampaignRow).where(CampaignRow.status == CampaignStatus.ACTIVE))
            if c.platform_marketplace == "content_rewards" and c.submission_url
        ]
    if not camps:
        return "no active Content Rewards campaign"
    done = []
    for cid, name, url in camps:
        with session_scope(factory) as s:
            try:
                pace.check(s, settings, "read", now=now)
            except ComplianceError:
                done.append(f"{name}: skipped (another Content Rewards action just ran; pacing)")
                continue
            action_id = pace.record(s, "read", url, "started", now=now).id
        try:
            with browser.open() as cr:
                cr.goto(url)  # stops (and halts automation, with an alert) on a login page or CAPTCHA
                blocked = cr.submit_blocked()
        except StopAutomation as exc:
            if exc.kind == "busy":  # a submit is using the browser right now: nothing is wrong
                with session_scope(factory) as s:
                    pace.finish(s, action_id, "skipped", "selftest: browser busy")
                done.append(f"{name}: skipped (the browser is busy with a submission)")
                continue
            with session_scope(factory) as s:
                pace.finish(s, action_id, "halted", str(exc)[:300])
            raise RuntimeError(f"{name}: {exc}") from exc
        except Exception as exc:
            with session_scope(factory) as s:
                pace.finish(s, action_id, "error", str(exc)[:300])
            raise RuntimeError(f"{name}: {exc}") from exc
        with session_scope(factory) as s:
            pace.finish(s, action_id, "blocked" if blocked else "ok", blocked or "selftest: submit open")
        if blocked:
            raise RuntimeError(f"{name} (campaign {cid}) does not take submissions: {blocked}")
        done.append(f"{name}: signed in, Submit open")
    return "; ".join(done)


CHECKS: tuple[tuple[str, Check], ...] = (
    ("database", check_database),
    ("worker", check_worker),
    ("same code", check_same_code),
    ("disk", check_disk),
    ("telegram", check_telegram),
    ("claude assistant", check_assistant),
    ("claude ranking", check_rank_model),
    ("claude copy", check_copy_model),
    ("gemini", check_gemini),
    ("groq", check_groq),
    ("upload-post", check_upload_post),
    ("content rewards", check_content_rewards),
)


def run_selftest(
    settings: Settings,
    factory: sessionmaker[Session],
    *,
    now: datetime | None = None,
    checks: tuple[tuple[str, Check], ...] = CHECKS,
    only: set[str] | None = None,
) -> list[Result]:
    now = now or datetime.now(UTC)
    results = []
    for name, fn in checks:
        if only and name not in only:
            continue
        try:
            results.append(Result(name, True, fn(settings, factory, now)))
        except Exception as exc:  # noqa: BLE001 - each check reports its own failure
            log.warning("selftest %s failed", name, exc_info=True)
            results.append(Result(name, False, _scrub(f"{type(exc).__name__}: {exc}", settings)))
    failed = [r for r in results if not r.ok]
    if failed:
        _alert(settings, factory, failed)
    return results


def failure_text(failed: list[Result]) -> str:
    lines = [f"- {r.name}: {r.detail}" for r in failed]
    return "Clipforge's self-check after the update found a problem:\n" + "\n".join(lines) + "\nI'm looking into it."


def _alert(settings: Settings, factory: sessionmaker[Session], failed: list[Result]) -> None:
    from clipforge.review import alerts

    try:
        with session_scope(factory) as s:
            alerts.raise_alert(s, alerts.SELFTEST_FAILED, "selftest", failure_text(failed)[:1500])
    except Exception:  # noqa: BLE001
        log.exception("selftest: could not record the failure alert")
