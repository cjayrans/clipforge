"""Crowd candidates: viewer clips and chat spikes merged by overlap (pure).

Crowd score (0-100) = 100 x (1 - (1 - clips) x (1 - chat)), where `clips` is the strongest overlapping viewer clip's
log(1 + views) relative to this VOD's most viewed clip (more clips of one moment add up, capped at 1), and `chat` is
the strongest spike's z-score relative to `crowd.chat_full_z`. Either signal alone can carry a moment; both together
score highest. Scores are relative to the VOD (its best crowd moment is near 100).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.spikes import ChatSpike
from clipforge.rank.profile import CrowdRules
from clipforge.schemas import FoundBy


@dataclass
class CrowdCandidate:
    start_s: float
    end_s: float
    clips: list[ViewerClip] = field(default_factory=list)
    spikes: list[ChatSpike] = field(default_factory=list)
    score: float = 0.0
    origin: str = "crowd"  # crowd | skim
    skim_note: str = ""

    @property
    def found_by(self) -> FoundBy:
        if self.origin == "skim":
            return "skim"
        if self.clips and self.spikes:
            return "crowd"
        return "crowd_clips" if self.clips else "chat"

    @property
    def span(self) -> tuple[float, float]:
        return (self.start_s, self.end_s)

    def evidence(self) -> str:
        parts: list[str] = []
        if self.clips:
            top = max(self.clips, key=lambda c: c.views)
            more = f" (+{len(self.clips) - 1} more)" if len(self.clips) > 1 else ""
            title = f' "{top.title}"' if top.title else ""
            parts.append(f"viewer clip {top.views:,} views{title}{more}")
        if self.spikes:
            parts.append(max(self.spikes, key=lambda s: s.z).evidence())
        if self.skim_note:
            parts.append(f"skim: {self.skim_note}")
        return "; ".join(parts) or "none"


def _clip_strength(clips: Sequence[ViewerClip], top_weight: float) -> float:
    if not clips or top_weight <= 0:
        return 0.0
    rel = sorted((c.weight / top_weight for c in clips), reverse=True)
    total = rel[0] + 0.25 * sum(rel[1:])  # extra clips of the same moment add a little
    return min(1.0, total)


def crowd_score(clips: Sequence[ViewerClip], spikes: Sequence[ChatSpike], *, top_weight: float, full_z: float) -> float:
    c = _clip_strength(clips, top_weight)
    s = max((sp.strength(full_z) for sp in spikes), default=0.0)
    return round(100.0 * (1.0 - (1.0 - c) * (1.0 - s)), 1)


def merge_crowd(
    clips: Sequence[ViewerClip], spikes: Sequence[ChatSpike], rules: CrowdRules, *, duration_s: float
) -> list[CrowdCandidate]:
    """One candidate per moment the crowd marked, strongest first, at most `rules.max_candidates`."""
    items: list[tuple[float, float, ViewerClip | None, ChatSpike | None]] = [
        (c.start_s, c.end_s, c, None) for c in clips
    ] + [(s.start_s, s.end_s, None, s) for s in spikes]
    items.sort(key=lambda x: x[0])
    merged: list[CrowdCandidate] = []
    for start, end, clip, spike in items:
        cur = merged[-1] if merged else None
        if (
            cur is not None
            and start <= cur.end_s + rules.merge_gap_s
            and max(end, cur.end_s) - cur.start_s <= rules.max_span_s
        ):
            cur.end_s = max(cur.end_s, end)
        else:
            cur = CrowdCandidate(start_s=start, end_s=end)
            merged.append(cur)
        if clip is not None:
            cur.clips.append(clip)
        if spike is not None:
            cur.spikes.append(spike)
    top_weight = max((c.weight for c in clips), default=0.0)
    for cand in merged:
        cand.start_s = max(0.0, cand.start_s)
        cand.end_s = min(duration_s, cand.end_s) if duration_s > 0 else cand.end_s
        cand.score = crowd_score(cand.clips, cand.spikes, top_weight=top_weight, full_z=rules.chat_full_z)
    merged = [c for c in merged if c.end_s > c.start_s]
    merged.sort(key=lambda c: (-c.score, c.start_s))
    return merged[: rules.max_candidates]


def overlaps(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Overlap as a share of the shorter span."""
    inter = min(a[1], b[1]) - max(a[0], b[0])
    shorter = min(a[1] - a[0], b[1] - b[0])
    return 0.0 if inter <= 0 or shorter <= 0 else inter / shorter


def add_skim(
    crowd: list[CrowdCandidate], proposals: Sequence[tuple[float, float, str]], *, limit: int
) -> list[CrowdCandidate]:
    """Skim proposals the crowd did not already mark (less than half overlap with any crowd candidate)."""
    out = list(crowd)
    added = 0
    for start, end, note in proposals:
        if added >= limit:
            break
        if end <= start or any(overlaps((start, end), c.span) > 0.5 for c in out):
            continue
        out.append(CrowdCandidate(start_s=start, end_s=end, origin="skim", skim_note=note[:160]))
        added += 1
    return out
