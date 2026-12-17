"""Crowd inputs of one source: the VOD's viewer clips (Helix) and our chat recording linked to it (chat_streams).

Only Twitch VOD sources have either; any other source gets none, so only the skim finds moments there. A missing
Helix client (no TWITCH_CLIENT_ID/SECRET) or a failed lookup is recorded in `notes`, never fatal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from clipforge.db import ChatStreamRow
from clipforge.ingest.twitch_helix import HelixClient, HelixError, Vod
from clipforge.rank.crowd import games
from clipforge.rank.crowd.clips import ViewerClip, fetch_viewer_clips
from clipforge.rank.crowd.spikes import ChatMessage, load_chat

VOD_URL_RE = re.compile(r"twitch\.tv/(?:[^/]+/)?videos?/(\d+)", re.I)


def twitch_video_id(url: str) -> str | None:
    m = VOD_URL_RE.search(url)
    return m.group(1) if m else None


@dataclass
class CrowdInputs:
    vod: Vod | None = None
    clips: list[ViewerClip] = field(default_factory=list)
    chat: list[ChatMessage] = field(default_factory=list)
    gaps: list[tuple[float, float]] = field(default_factory=list)
    chat_stream_id: int | None = None
    notes: list[str] = field(default_factory=list)


def chat_for(session: Session, source_id: int, video_id: str | None) -> ChatStreamRow | None:
    conds = [ChatStreamRow.source_id == source_id]
    if video_id:
        conds.append(ChatStreamRow.vod_id == video_id)
    return session.scalars(select(ChatStreamRow).where(or_(*conds)).order_by(ChatStreamRow.id.desc())).first()


def gaps_on_vod(raw: object, origin: datetime) -> list[tuple[float, float]]:
    """`chat_streams.gaps_json` holds [start, end] epoch seconds; returns VOD seconds."""
    out: list[tuple[float, float]] = []
    for g in raw if isinstance(raw, list) else []:
        try:
            a, b = float(g[0]) - origin.timestamp(), float(g[1]) - origin.timestamp()
        except (TypeError, ValueError, IndexError):
            continue
        if b > a:
            out.append((max(0.0, a), b))
    return out


def gather(
    session: Session, *, source_id: int, url: str, helix: HelixClient | None, min_views: int, data_dir: Path
) -> CrowdInputs:
    out = CrowdInputs()
    video_id = twitch_video_id(url)
    if video_id is None:
        out.notes.append("not a Twitch VOD: no viewer clips or chat")
        return out
    if helix is None:
        out.notes.append("no Twitch credentials: viewer clips skipped")
    else:
        try:
            out.vod = helix.video(video_id)
            if out.vod is None:
                out.notes.append(f"VOD {video_id} not found on Twitch: viewer clips skipped")
            else:
                out.clips = fetch_viewer_clips(helix, out.vod, min_views=min_views)
        except HelixError as exc:
            out.notes.append(f"viewer clips failed: {exc}")
    row = chat_for(session, source_id, video_id)
    if row is None:
        out.notes.append("no chat recording for this VOD")
        return out
    origin = out.vod.created_at if out.vod is not None else row.started_at
    path = Path(row.path) if Path(row.path).is_absolute() else data_dir / row.path
    if not path.is_file():
        out.notes.append(f"chat recording {row.id} file missing")
        return out
    out.chat = load_chat(path, origin)
    out.gaps = gaps_on_vod(row.gaps_json, origin)
    out.chat_stream_id = row.id
    return out


def off_game_for(
    game: str, helix: HelixClient | None, inputs: CrowdInputs, timeline: list[Any], duration: float
) -> tuple[list[tuple[float, float]] | None, str]:
    """Spans of the VOD outside `game`, or None when none of it was the game (or nothing says which)."""
    game_id = None
    if not timeline and helix is not None:
        try:
            game_id = helix.game_id(game)
        except HelixError as exc:
            return None, f"{game}: category lookup failed ({exc})"
    origin = inputs.vod.created_at.timestamp() if inputs.vod is not None else None
    spans, how = games.game_spans(
        game=game, game_id=game_id, duration_s=duration, timeline=timeline, origin_ts=origin, clips=inputs.clips
    )
    if not spans:
        return None, how
    return games.off_game(spans, duration), how
