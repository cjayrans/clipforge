"""What was said in the Telegram chat, both ways (2026-12-17).

Carson asked the bot about its own "5 new clips below" message and it had no idea what he meant: nothing kept what the
bot or the worker sent. Every message sent through a `Notifier` (alerts, the morning summary, previews, evening
messages) and every question and answer is now appended to `data/logs/telegram.jsonl`, one JSON object per line
({at, dir in|out, by, kind, id, text}), secrets scrubbed. A file, not the database: the worker sometimes sends while
holding a write on the SQLite file, and a log line must never wait for (or block) that lock. The assistant reads the
tail of it as the recent conversation. Rotated at 2 MB (one `.1` kept).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardMarkup

from clipforge.config import Settings
from clipforge.review.notify import Notifier

log = logging.getLogger(__name__)

FILE = "telegram.jsonl"
MAX_BYTES = 2_000_000
MAX_TEXT = 2000


def log_path(settings: Settings) -> Path:
    return settings.data_dir / "logs" / FILE


def scrub(text: str, settings: Settings) -> str:
    for secret in settings.secrets.secret_values():
        if len(secret) >= 6:
            text = text.replace(secret, "[hidden]")
    return text


def note(
    settings: Settings,
    direction: str,
    text: str,
    *,
    kind: str = "text",
    message_id: int | None = None,
    now: datetime | None = None,
) -> None:
    """Append one line. Never raises: a chat log problem must never stop a message."""
    try:
        path = log_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > MAX_BYTES:
            path.replace(path.with_suffix(".jsonl.1"))
        row = {
            "at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds"),
            "dir": direction,
            "by": os.environ.get("CLIPFORGE_SERVICE", "cli"),
            "kind": kind,
            "id": message_id,
            "text": scrub(text, settings)[:MAX_TEXT],
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        log.warning("chat log: could not record a %s message", direction, exc_info=True)


def recent(settings: Settings, *, now: datetime, hours: float = 48, limit: int = 30) -> list[dict[str, Any]]:
    """The last `limit` lines within `hours`, oldest first."""
    path = log_path(settings)
    rows: list[dict[str, Any]] = []
    for p in (path.with_suffix(".jsonl.1"), path):
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    cutoff = now - timedelta(hours=hours)
    keep = [r for r in rows if _at(r) >= cutoff]
    return keep[-limit:]


def _at(row: dict[str, Any]) -> datetime:
    try:
        return datetime.fromisoformat(str(row.get("at")))
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=UTC)


def render(rows: list[dict[str, Any]], settings: Settings) -> str:
    """Plain lines for the model, Eastern time."""
    out = []
    for r in rows:
        who = "Carson" if r.get("dir") == "in" else "Clipforge"
        kind = " (video caption)" if r.get("kind") == "video" else ""
        when = f"{_at(r).astimezone(settings.app.tz):%a %b %d %H:%M}"
        mid = f" [message {r['id']}]" if r.get("id") else ""
        out.append(f"- {when} {who}{kind}{mid}: {' '.join(str(r.get('text') or '').split())}")
    return "\n".join(out) or "- (nothing in the chat log yet)"


class RecordingNotifier:
    """A `Notifier` that also writes every sent message to the chat log."""

    def __init__(self, inner: Notifier, settings: Settings) -> None:
        self.inner = inner
        self.settings = settings

    async def send_text(self, text: str, keyboard: InlineKeyboardMarkup | None = None) -> int | None:
        mid = await self.inner.send_text(text, keyboard)
        note(self.settings, "out", text, message_id=mid)
        return mid

    async def send_video(self, path: Path, caption: str, keyboard: InlineKeyboardMarkup | None = None) -> int | None:
        mid = await self.inner.send_video(path, caption, keyboard)
        note(self.settings, "out", caption, kind="video", message_id=mid)
        return mid
