"""finder-v3 orchestration for one VOD: crowd candidates (+ skim) → Gemini watches each → gates and cut → blend →
distinct top N. Persists nothing except cost rows (through the Gemini client). Entry point `find_moments`.

Final score (0-100) = `blend.crowd` x crowd score + `blend.watched` x watched score (profile, versioned by
`weights_version`; re-fitted from `cf report moments`). Candidates whose final score is under `gates.min_score` are
dropped. Overlapping picks (more than half of the shorter) keep the better one.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from clipforge import costs
from clipforge.ingest import watchdog
from clipforge.rank.copy import RankResult
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.crowd import CrowdCandidate, add_skim, merge_crowd, overlaps
from clipforge.rank.crowd.gemini_client import GeminiClient
from clipforge.rank.crowd.media import Runner
from clipforge.rank.crowd.skim import PROMPT_NAME as SKIM_PROMPT
from clipforge.rank.crowd.skim import SkimOutcome, skim_vod
from clipforge.rank.crowd.spikes import ChatMessage, ChatSpike, clean_messages, detect_spikes
from clipforge.rank.crowd.watch import PROMPT_NAME as WATCH_PROMPT
from clipforge.rank.crowd.watch import Watched, watch_candidate
from clipforge.rank.moments import text_in
from clipforge.rank.profile import MomentProfile
from clipforge.rank.prompts import load_prompt, prompt_version_tag
from clipforge.rank.signals import sensitive_hits
from clipforge.schemas import CampaignIn, Candidate, GateResult, MomentScore, Word

MAX_OVERLAP = 0.5


@dataclass
class FinderRun:
    """Everything one run saw, for the RANKED event, the dry-run report and calibration."""

    clips: list[ViewerClip] = field(default_factory=list)
    spikes: list[ChatSpike] = field(default_factory=list)
    crowd: list[CrowdCandidate] = field(default_factory=list)
    skim: SkimOutcome = field(default_factory=SkimOutcome)
    watched: list[Watched] = field(default_factory=list)
    picks: list[Watched] = field(default_factory=list)
    finals: dict[int, float] = field(default_factory=dict)  # id(watched) -> final score
    stopped: str | None = None
    stage_s: dict[str, float] = field(default_factory=dict)
    chat_messages: int = 0
    excluded_used: int = 0

    def final(self, w: Watched) -> float:
        return self.finals.get(id(w), 0.0)

    def dropped_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for w in self.watched:
            if w.dropped:
                gate = w.dropped.split(":", 1)[0]
                counts[gate] = counts.get(gate, 0) + 1
        return counts

    def summary(self, weights_version: str) -> str:
        dropped = ", ".join(f"{k} {v}" for k, v in sorted(self.dropped_counts().items())) or "none"
        parts = [
            f"finder crowd_video ({weights_version})",
            f"{len(self.clips)} viewer clips, {self.chat_messages} chat messages, {len(self.spikes)} chat spikes",
            f"{sum(1 for c in self.crowd if c.origin != 'skim')} crowd + "
            f"{sum(1 for c in self.crowd if c.origin == 'skim')} skim candidates",
            f"{len(self.watched)} watched, dropped: {dropped}",
            f"{len(self.picks)} picked",
        ]
        if self.stopped:
            parts.append(f"stopped early: {self.stopped}")
        if self.skim.failed:
            parts.append(f"{len(self.skim.failed)} skim chunk(s) failed")
        return "; ".join(parts)


def prompt_tag() -> str:
    return prompt_version_tag(load_prompt(WATCH_PROMPT), load_prompt(SKIM_PROMPT))


def blend(crowd: float, watched: float, profile: MomentProfile) -> float:
    return round(profile.blend.crowd * crowd + profile.blend.watched * watched, 1)


def _distinct(ranked: Sequence[Watched], limit: int) -> list[Watched]:
    out: list[Watched] = []
    for w in ranked:
        assert w.cut is not None
        span = (w.cut.start_s, w.cut.end_s)
        if any(overlaps(span, (p.cut.start_s, p.cut.end_s)) > MAX_OVERLAP for p in out if p.cut is not None):
            continue
        out.append(w)
        if len(out) >= limit:
            break
    return out


def to_candidate(
    w: Watched, final: float, *, source_id: int, profile: MomentProfile, words: Sequence[Word], version: str
) -> Candidate:
    assert w.cut is not None
    assert w.verdict is not None
    v = w.verdict
    review = list(v.review_flags)
    hits = sensitive_hits(text_in(words, w.cut.start_s, w.cut.end_s), profile.lexicon.sensitive)
    if hits:  # transcript as evidence only: it adds a "check this" note, never drops a moment
        review.append("sensitive words: " + ", ".join(hits))
    gates = [
        GateResult(name="skip_rules", passed=True, detail=", ".join(w.penalties) or "none"),
        GateResult(name="content", passed=True, detail="trigger and payoff visible"),
        GateResult(name="window", passed=True, detail=w.cut.note or f"{w.cut.length_s:.1f}s"),
        GateResult(name="min_score", passed=True, detail=f"{final:.0f} >= {profile.gates.min_score:g}"),
    ]
    reason = f"{v.what_happens} {v.reason}".strip()
    return Candidate(
        source_id=source_id,
        start_s=w.cut.start_s,
        end_s=w.cut.end_s,
        score=int(round(final)),
        standalone=v.stranger_gets_it_2s,
        brief_ok=True,
        reasons=reason[:400],
        prompt_version=version,
        moment=MomentScore(
            profile=profile.name,
            weights_version=profile.weights_version,
            archetype=v.archetype,
            scores=dict(v.scores),
            weighted=min(100.0, max(0.0, final)),
            reason=reason[:300],
            skip_flags=[p.split(" x", 1)[0] for p in w.penalties if not p.startswith("stranger")],
            review_flags=review,
            gates=gates,
            found_by=w.candidate.found_by,
            crowd_score=w.candidate.score,
            watched_score=w.watched_score,
            crowd_evidence=w.candidate.evidence()[:600],
            gemini=w.gemini_record(),
        ),
    )


def find_moments(
    *,
    client: GeminiClient,
    source_id: int,
    src: Path,
    duration_s: float,
    campaign: CampaignIn,
    profile: MomentProfile,
    clips: Sequence[ViewerClip],
    chat: Sequence[ChatMessage] = (),
    chat_gaps: Sequence[tuple[float, float]] = (),
    bots: Sequence[str] = (),
    words: Sequence[Word] = (),
    exclude: Sequence[tuple[float, float]] = (),
    top_n: int | None = None,
    scratch: Path | None = None,
    runner: Runner = watchdog.run_watched,
) -> tuple[RankResult, FinderRun]:
    run = FinderRun(clips=list(clips), chat_messages=len(chat))
    if scratch is not None:
        scratch.mkdir(parents=True, exist_ok=True)
    version = prompt_tag()
    result = RankResult(prompt_version=version, moment_run=run)
    rules = profile.crowd

    t0 = time.monotonic()
    cleaned = clean_messages(chat, bots=bots, rules=rules)
    run.spikes = detect_spikes(cleaned, duration_s, rules, gaps=chat_gaps)
    crowd = merge_crowd(clips, run.spikes, rules, duration_s=duration_s)
    run.stage_s["crowd"] = time.monotonic() - t0

    t0 = time.monotonic()
    if profile.watch.skim_max_candidates > 0 and client.app.gemini.skim_enabled:
        with costs.stage("skim"):
            run.skim = skim_vod(client, src=src, duration_s=duration_s, profile=profile, scratch=scratch, runner=runner)
        if run.skim.stopped:
            run.stopped = f"skim: {run.skim.stopped}"
        crowd = add_skim(
            crowd, [(p.start_s, p.end_s, p.what) for p in run.skim.proposals], limit=profile.watch.skim_max_candidates
        )
    run.stage_s["skim"] = time.monotonic() - t0

    if exclude:  # footage already used by an approved/published clip is never proposed again
        fresh = [c for c in crowd if not any(overlaps(c.span, e) > 0 for e in exclude)]
        run.excluded_used = len(crowd) - len(fresh)
        crowd = fresh
    run.crowd = crowd
    result.windows_built = len(crowd)

    t0 = time.monotonic()
    prompt = load_prompt(WATCH_PROMPT)
    with costs.stage("watch"):
        for cand in crowd:
            try:
                w = watch_candidate(
                    client, cand, src=src, duration_s=duration_s, campaign=campaign, profile=profile, prompt=prompt,
                    scratch=scratch, runner=runner,
                )  # fmt: skip
            except costs.GeminiCapReached as exc:
                run.stopped = str(exc)
                break
            run.watched.append(w)
            if w.dropped and w.dropped.startswith(("gemini:", "media:")):
                result.failed_batches.append(f"watch {cand.start_s:.0f}s: {w.dropped}")
            if w.watched_score is not None:
                run.finals[id(w)] = blend(cand.score, w.watched_score, profile)
    run.stage_s["watch"] = time.monotonic() - t0

    kept: list[Watched] = []
    for w in run.watched:
        if w.watched_score is None:
            continue
        if run.final(w) < profile.gates.min_score:
            w.dropped = f"min_score: {run.final(w):.0f} < {profile.gates.min_score:g}"
            continue
        kept.append(w)
    kept.sort(key=lambda w: (-run.final(w), -(w.watched_score or 0), w.cut.start_s if w.cut else 0))
    limit = top_n or client.app.pipeline.top_n_per_source
    run.picks = _distinct(kept, limit)
    result.candidates = [
        to_candidate(w, run.final(w), source_id=source_id, profile=profile, words=words, version=version)
        for w in run.picks
    ]
    result.detail_extra = run.summary(profile.weights_version)
    return result, run
