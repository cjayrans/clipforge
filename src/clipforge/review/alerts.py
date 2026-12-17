"""Operator alerts: written as `events` rows, delivered to Telegram by the bot.

Convention shared with the ingest branch: `events(entity="alert", to_state=<kind>, detail=<text>)`. Writing an alert
never needs Telegram; the bot's alert task (review.bot) delivers pending alerts and keeps a cursor in `flags`.
Never put secrets in `message` (URLs with query strings are shortened).
"""

from __future__ import annotations

import logging
import re

from sqlalchemy.orm import Session

from clipforge.db import EventRow, record_event

log = logging.getLogger(__name__)

ALERT_ENTITY = "alert"

# Kinds raised by publish / review / track / scheduler.
EVENING_SKIPPED = "evening_skipped"
SLOT_MISSED = "slot_missed"
PUBLISH_FAILED = "publish_failed"
PUBLISH_UNKNOWN = "publish_unknown"
POST_URL_READY = "post_url_ready"
CLIP_EXPIRED = "clip_expired"
GATE_REFUSED = "gate_refused"
WORKER_STALE = "worker_stale"
JOB_FAILED = "job_failed"
PREVIEW_TOO_BIG = "preview_too_big"

# Kinds raised by the nightly pipeline and the New hook / Shorter re-render (Phase 2).
PIPELINE_STAGE_FAILED = "pipeline_stage_failed"
PIPELINE_EMPTY = "pipeline_empty"
RANK_EMPTY = "rank_empty"
RENDER_FAILED = "render_failed"
RERENDER_FAILED = "rerender_failed"
BETTER_MOMENT_FAILED = "better_moment_failed"  # Better moment found or rendered nothing (own plain text)
SOURCE_SPEND_CAP = "source_spend_cap"  # moments-v2: one source reached per_source_cap_usd
# finder-v3
CHAT_STOPPED = "chat_stopped"  # the chat recorder stopped (login refused) or its heartbeat is stale
VOD_QUEUED = "vod_queued"  # an ended stream's VOD was registered for tonight's run
DISCOVERY = "discovery"  # nightly discovery summary / join buttons
CR_AUTOMATION_HALTED = "cr_automation_halted"  # CAPTCHA, login prompt or unexpected page: no retry
CR_SUBMIT_FAILED = "cr_submit_failed"  # submit by hand
CAMPAIGN_PAUSED = "campaign_paused"  # a rule we cannot support was found after joining
CAMPAIGN_CLOSED = "campaign_closed"  # Content Rewards stopped taking clips (out of budget, paused, not joined)
NO_NEW_FOOTAGE = "no_new_footage"
GEMINI_FREE_TIER = "gemini_free_tier"  # the Gemini key is on the Free Tier: Gemini stopped for the night
DB_IO_ERROR = "db_io_error"  # a service could not read the database and restarted itself (db/health.py)
ASSISTANT_FAILED = "assistant_failed"  # the Telegram assistant hit a bug (its reply already told Carson)
SELFTEST_FAILED = "selftest_failed"  # `cf selftest` after a deploy: a live service check failed
ANTHROPIC_NO_CREDIT = "anthropic_no_credit"  # the Anthropic account's credit is used up: Claude stopped for the day

# What reaches Telegram (2026-12-06, Carson: only what he must see, in plain words). Every other kind is stored as an
# events row and logged; the morning summary counts them. kind -> fixed text, or None to send the alert's own text
# (only kinds whose raise site writes a plain message).
TELEGRAM_KINDS: dict[str, str | None] = {
    CAMPAIGN_CLOSED: None,
    WORKER_STALE: "Clipforge is not running, so tonight's clips will not post. Make sure the laptop is awake and "
    "Docker is open.",
    GEMINI_FREE_TIER: "The AI that watches streams has a billing problem, so no new clips tonight. "
    "Ask Claude to check.",
    ANTHROPIC_NO_CREDIT: "Your Claude (Anthropic) account is out of credit, so no clips can be written and no new "
    "campaigns checked. Add credit at console.anthropic.com, under Billing (turn on auto-reload so it doesn't happen "
    "again). Everything starts again by itself the next night.",
    DISCOVERY: None,  # sent only when a campaign was joined (discover/service.py)
    RERENDER_FAILED: "Couldn't make a new version of that clip. The video you already have still works: tap Approve "
    "or Reject on it.",
    BETTER_MOMENT_FAILED: None,  # pipeline.finish_better_moment writes a plain message
    SELFTEST_FAILED: None,  # selftest.py writes the plain list of what failed
    DB_IO_ERROR: "Clipforge couldn't read its database and restarted itself to fix it. I'm checking that "
    "everything works again (next message).",
    "host_refused": "A footage link was refused: we never download from YouTube, Kick or other platforms. "
    "Nothing for you to do.",  # CLAUDE.md: refuse and alert (ingest.alerts.HOST_REFUSED)
}
# Real failures counted in the morning summary (not routine notices like vod_queued or post_url_ready).
PROBLEM_KINDS = frozenset(
    {
        JOB_FAILED,
        DB_IO_ERROR,
        ASSISTANT_FAILED,
        SELFTEST_FAILED,
        PIPELINE_STAGE_FAILED,
        RANK_EMPTY,
        RENDER_FAILED,
        RERENDER_FAILED,
        BETTER_MOMENT_FAILED,
        PUBLISH_FAILED,
        PUBLISH_UNKNOWN,
        GATE_REFUSED,
        SLOT_MISSED,
        CHAT_STOPPED,
        CR_AUTOMATION_HALTED,
        PREVIEW_TOO_BIG,
        SOURCE_SPEND_CAP,
    }  # fmt: skip
)
# Every halt is sent (invariant 14), in plain words; submissions fall back to Submit-by-hand messages meanwhile.
HALT_TEXT = (
    "Content Rewards signed the bot out (or showed a CAPTCHA), so clips can't be submitted automatically. "
    "Ask Claude to fix it."
)
HALT_OTHER_TEXT = (
    "Auto-submit to Content Rewards stopped on a page it did not expect. Until Claude fixes it, you'll get "
    "Submit-by-hand messages instead."
)


def telegram_text(kind: str, detail: str) -> str | None:
    """The message the operator gets for an alert, or None when it is only logged."""
    if kind == CR_AUTOMATION_HALTED:
        head = detail.split(":", 1)[0]
        if head.endswith("(busy)"):
            return None  # another browser session was running: nothing is wrong
        return HALT_TEXT if head.endswith(("(login_prompt)", "(captcha)")) else HALT_OTHER_TEXT
    if kind not in TELEGRAM_KINDS:
        return None
    fixed = TELEGRAM_KINDS[kind]
    return fixed if fixed is not None else detail


_URL_QUERY_RE = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s?#]+)\?[^\s#]*", re.IGNORECASE)


def redact_urls(text: str) -> str:
    """Drop query strings from URLs in `text` (signed links, Dropbox `rlkey`), keeping scheme, host and path."""
    return _URL_QUERY_RE.sub(r"\1?…", text)


def raise_alert(session: Session, kind: str, entity_id: int | str, message: str) -> EventRow:
    """Record an alert for the operator. Flushes; the caller commits. The one implementation every module uses
    (ingest.alerts.alert_operator delegates here); the bot delivers it (review.deliver)."""
    clean = redact_urls(message)
    log.warning("operator alert [%s] %s: %s", kind, entity_id, clean)
    ev = record_event(session, ALERT_ENTITY, entity_id, None, kind, actor="system", detail=clean)
    session.flush()
    return ev
