"""Which parts of a stream were the campaign's game (pure). Streamers by game, 2026-12-08.

A streamer campaign pays for clips of every stream, but the account posts one game (`CampaignIn.twitch_game`). Two
sources say what was live when:

1. The category timeline the chat recorder writes while the stream is live (Get Streams `game_name` at every poll,
   `ChatStreamRow.games_json`, [[unix_ts, name], ...] appended when it changes). A category holds from its poll until
   the next entry; before the first entry it is unknown (not counted as the game).
2. Viewer clips (Get Clips `game_id`): around each clip of the game, up to `pad_s` either side, cut halfway to the
   nearest clip of another category.

Spans are VOD seconds [start, end). Anything outside them is "off game" and is never proposed as a moment.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from clipforge.rank.crowd.clips import ViewerClip

CLIP_PAD_S = 300.0  # around a viewer clip of the game, at most 5 minutes either side


def same_game(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def note_game(timeline: Sequence[Any], ts: float, game: str) -> list[list[Any]]:
    """The timeline with `game` appended at `ts` when it differs from the last entry (a copy; never mutates)."""
    out = [list(x) for x in timeline if isinstance(x, (list, tuple)) and len(x) == 2]
    if out and str(out[-1][1]) == game:
        return out
    return [*out, [round(float(ts), 1), game]]


def merge(spans: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted((a, b) for a, b in spans if b > a):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def spans_from_timeline(
    timeline: Sequence[Any], game: str, *, origin_ts: float, duration_s: float
) -> list[tuple[float, float]]:
    """VOD spans where `game` was the live category. `origin_ts` is the VOD's start (unix seconds)."""
    pts = sorted((float(x[0]), str(x[1])) for x in timeline if isinstance(x, (list, tuple)) and len(x) == 2)
    out: list[tuple[float, float]] = []
    for i, (ts, name) in enumerate(pts):
        if not same_game(name, game):
            continue
        end_ts = pts[i + 1][0] if i + 1 < len(pts) else origin_ts + duration_s
        a = max(0.0, ts - origin_ts)
        b = min(duration_s, end_ts - origin_ts)
        if b > a:
            out.append((a, b))
    return merge(out)


def spans_from_clips(
    clips: Sequence[ViewerClip], game_id: str, *, duration_s: float, pad_s: float = CLIP_PAD_S
) -> list[tuple[float, float]]:
    """VOD spans around viewer clips of `game_id`, cut halfway to the nearest clip of another category. Clips with no
    category say nothing either way."""
    known = sorted((c for c in clips if c.game_id), key=lambda c: c.start_s)
    out: list[tuple[float, float]] = []
    for i, c in enumerate(known):
        if c.game_id != game_id:
            continue
        a, b = c.start_s - pad_s, c.end_s + pad_s
        before = next((o for o in reversed(known[:i]) if o.game_id != game_id), None)
        after = next((o for o in known[i + 1 :] if o.game_id != game_id), None)
        if before is not None:
            a = max(a, (before.end_s + c.start_s) / 2)
        if after is not None:
            b = min(b, (c.end_s + after.start_s) / 2)
        out.append((max(0.0, a), min(duration_s, b)))
    return merge(out)


def off_game(spans: Sequence[tuple[float, float]], duration_s: float) -> list[tuple[float, float]]:
    """The complement of `spans` in [0, duration_s)."""
    out: list[tuple[float, float]] = []
    pos = 0.0
    for a, b in merge(spans):
        if a > pos:
            out.append((pos, a))
        pos = max(pos, b)
    if pos < duration_s:
        out.append((pos, duration_s))
    return out


def game_spans(
    *,
    game: str,
    game_id: str | None,
    duration_s: float,
    timeline: Sequence[Any] = (),
    origin_ts: float | None = None,
    clips: Sequence[ViewerClip] = (),
) -> tuple[list[tuple[float, float]], str]:
    """Where the game was live, and how that was decided (for the source's notes). The recorded timeline wins when
    there is one; else viewer clips; else nothing is known and nothing counts as the game."""
    if timeline and origin_ts is not None:
        spans = spans_from_timeline(timeline, game, origin_ts=origin_ts, duration_s=duration_s)
        return spans, f"{game}: {sum(b - a for a, b in spans) / 60:.0f} min by the recorded category"
    if game_id and any(c.game_id for c in clips):
        spans = spans_from_clips(clips, game_id, duration_s=duration_s)
        return spans, f"{game}: {sum(b - a for a, b in spans) / 60:.0f} min around viewer clips of it"
    return [], f"{game}: no category data for this stream"
