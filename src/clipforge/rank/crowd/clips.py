"""Twitch viewer clips of one VOD (Get Clips, https://dev.twitch.tv/docs/api/reference/clips, read 2026-11-27).

Get Clips is queried by `broadcaster_id` over the VOD's time span (`started_at`/`ended_at`, RFC3339, truncated to the
minute). A clip belongs to this VOD only when its `video_id` is the VOD's id; `vod_offset` is the zero-based second
in the VOD where the clip starts, and is null when the VOD is not available or not created yet (then the clip is
dropped: we cannot place it). `video_id` is an empty string when the video is not available.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from clipforge.ingest.twitch_helix import HelixClient, Vod


@dataclass(frozen=True)
class ViewerClip:
    clip_id: str
    start_s: float
    end_s: float
    views: int
    title: str = ""
    creator: str = ""
    game_id: str = ""  # the Twitch category when the clip was made ("" when not given)

    @property
    def weight(self) -> float:
        """log(1 + views): a 10,000-view clip counts more than a 100-view one, but not 100 times more."""
        return math.log1p(max(self.views, 0))


def match_clips(
    raw: Iterable[dict[str, Any]], vod_id: str, *, duration_s: float | None = None, min_views: int = 0
) -> list[ViewerClip]:
    """Keep the clips of this VOD that can be placed on its timeline, most viewed first. Duplicates (same id) once."""
    out: dict[str, ViewerClip] = {}
    for c in raw:
        if str(c.get("video_id") or "") != str(vod_id):
            continue
        offset = c.get("vod_offset")
        if offset is None or isinstance(offset, bool):
            continue
        try:
            start = float(offset)
            length = float(c.get("duration") or 0.0)
            views = int(c.get("view_count") or 0)
        except (TypeError, ValueError):
            continue
        if start < 0 or length <= 0 or views < min_views:
            continue
        if duration_s is not None and start >= duration_s:
            continue
        end = start + length if duration_s is None else min(start + length, duration_s)
        clip_id = str(c.get("id") or f"{start:.0f}")
        out[clip_id] = ViewerClip(
            clip_id=clip_id,
            start_s=start,
            end_s=end,
            views=views,
            title=str(c.get("title") or "")[:120],
            creator=str(c.get("creator_name") or "")[:40],
            game_id=str(c.get("game_id") or ""),
        )
    return sorted(out.values(), key=lambda v: (-v.views, v.start_s))


def fetch_viewer_clips(helix: HelixClient, vod: Vod, *, min_views: int = 0) -> list[ViewerClip]:
    """Every viewer clip of `vod` (Get Clips by broadcaster over the VOD's span, then matched on video_id)."""
    if not vod.user_id:
        return []
    duration = vod.duration_s or 0.0
    # Clips can be made a little after the stream ends (from the VOD); look a day past the end.
    end = vod.created_at + timedelta(seconds=duration) + timedelta(days=1)
    raw = helix.clips(vod.user_id, vod.created_at - timedelta(minutes=1), end)
    return match_clips(raw, vod.video_id, duration_s=vod.duration_s, min_views=min_views)


def clips_in(clips: Sequence[ViewerClip], start_s: float, end_s: float) -> list[ViewerClip]:
    return [c for c in clips if c.start_s < end_s and c.end_s > start_s]
