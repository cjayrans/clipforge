"""Crowd candidates: viewer clips and chat spikes merged by overlap (pure).

Crowd score (0-100) = 100 x (1 - (1 - clips) x (1 - chat)).

- `clips`: the strongest overlapping viewer clip's views relative to this VOD's most viewed clip, raised to
  `crowd.clip_view_exponent` (0.5: a clip with a quarter of the top views is 0.5, one with 1% is 0.1). More clips of
  one moment add a quarter of their own strength each; capped at 1. Clips under `crowd.clip_min_views` never count.
- `chat`: the strongest spike's z-score from `crowd.chat_min_z` (0) to `crowd.chat_full_z` (1), linear, so a spike
  that barely counts as one adds almost nothing.

Either signal alone can carry a moment; both together score highest. The bar is the whole stream: the top view count
comes from every clip of the VOD, also clips outside the parts the campaign can use (2026-12-16: a weak crowd moment
must never score as if it were strong).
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


def clip_strength(clips: Sequence[ViewerClip], *, top_views: int, exponent: float) -> float:
    """0..1 viewer-clip component: (views / top_views) ** exponent of the strongest clip, plus a quarter of each other
    clip's strength (more people clipped the same moment), capped at 1."""
    if not clips or top_views <= 0:
        return 0.0
    rel = sorted((float(min(1.0, max(c.views, 0) / top_views) ** exponent) for c in clips), reverse=True)
    return min(1.0, rel[0] + 0.25 * sum(rel[1:]))


def crowd_score(
    clips: Sequence[ViewerClip], spikes: Sequence[ChatSpike], *, top_views: int, rules: CrowdRules
) -> float:
    c = clip_strength(clips, top_views=top_views, exponent=rules.clip_view_exponent)
    s = max((sp.strength(rules.chat_min_z, rules.chat_full_z) for sp in spikes), default=0.0)
    return round(100.0 * (1.0 - (1.0 - c) * (1.0 - s)), 1)


def merge_crowd(
    clips: Sequence[ViewerClip],
    spikes: Sequence[ChatSpike],
    rules: CrowdRules,
    *,
    duration_s: float,
    exclude: Sequence[tuple[float, float]] = (),
    cap: bool = True,
) -> list[CrowdCandidate]:
    """One candidate per moment the crowd marked, strongest first, at most `rules.max_candidates`. Moments touching an
    `exclude` span (off-game, footage already used) are left out BEFORE the cap, so they never take a slot; the score
    is still relative to every clip of the VOD. `cap=False` returns every moment (for counting)."""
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
    top_views = max((c.views for c in clips), default=0)
    for cand in merged:
        cand.start_s = max(0.0, cand.start_s)
        cand.end_s = min(duration_s, cand.end_s) if duration_s > 0 else cand.end_s
        cand.score = crowd_score(cand.clips, cand.spikes, top_views=top_views, rules=rules)
    merged = [c for c in merged if c.end_s > c.start_s and not touches(c.span, exclude)]
    merged.sort(key=lambda c: (-c.score, c.start_s))
    return merged[: rules.max_candidates] if cap else merged


def touches(span: tuple[float, float], exclude: Sequence[tuple[float, float]]) -> bool:
    return any(overlaps(span, e) > 0 for e in exclude)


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
