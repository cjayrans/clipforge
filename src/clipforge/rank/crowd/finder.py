"""finder-v3 orchestration for one VOD: crowd candidates (+ skim) → Gemini watches each → gates and cut → blend →
distinct top N. Persists nothing except cost rows (through the Gemini client). Entry point `find_moments`.

Final score (0-100) = `blend.crowd` x crowd score + `blend.watched` x watched score (profile, versioned by
`weights_version`; re-fitted from `cf report moments`). A skim moment has no crowd evidence (the skim runs only when
the VOD has too little crowd data), so its final score is the watched score alone (Carson 2026-12-17). Candidates whose
final score is under `min_score` (the higher of config and profile bars) are dropped. Overlapping picks (more than
half of the shorter) keep the better one.

Watching runs `gemini.watch_parallel` candidates at a time (each in a copy of the context, so cost rows keep their
source and stage). Each candidate ends by `gemini.candidate_limit_s`, and the whole stage by
`gemini.watch_stage_limit_s` or the time left in the enclosing watchdog stage (less `COPY_RESERVE_S`), whichever
comes first: a candidate not started (or cut short) by then is dropped as `watch_timeout`, logged, and the run
finishes with what it has. The skim gets at most `SKIM_SHARE` of that time. One stuck call never holds a night, and
the stage ceiling never kills a finder run that has picks.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from clipforge import costs
from clipforge.ingest import watchdog
from clipforge.rank.copy import RankResult
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.crowd import CrowdCandidate, add_skim, merge_crowd, overlaps, touches
from clipforge.rank.crowd.gemini_client import GeminiClient
from clipforge.rank.crowd.media import Runner
from clipforge.rank.crowd.skim import PROMPT_NAME as SKIM_PROMPT
from clipforge.rank.crowd.skim import SkimOutcome, skim_vod
from clipforge.rank.crowd.spikes import ChatMessage, ChatSpike, clean_messages, detect_spikes
from clipforge.rank.crowd.watch import PROMPT_NAME as WATCH_PROMPT
from clipforge.rank.crowd.watch import WATCH_TIMEOUT, Watched, watch_candidate
from clipforge.rank.moments import text_in
from clipforge.rank.profile import MomentProfile
from clipforge.rank.prompts import Prompt, load_prompt, prompt_version_tag
from clipforge.rank.signals import sensitive_hits
from clipforge.schemas import CampaignIn, Candidate, GateResult, MomentScore, Word

MAX_OVERLAP = 0.5
# Time plan inside the enclosing watchdog stage (rank, then source): the finder ends with what it has instead of being
# killed at the ceiling (a kill threw away every watched candidate, 4 Dec 2026). COPY_RESERVE_S is left for the copy
# stage and saving; the skim gets at most SKIM_SHARE of the rest, watching gets what remains.
COPY_RESERVE_S = 300.0
SKIM_SHARE = 0.35

log = logging.getLogger(__name__)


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
        if self.skim.chunks == 0 and not self.skim.out_of_time and not self.stopped:
            parts.append("no skim (enough crowd candidates)")
        if self.skim.out_of_time:
            parts.append(f"skim stopped for time after {self.skim.chunks} chunk(s)")
        return "; ".join(parts)


def min_score(configured: float, profile_bar: float) -> float:
    """The bar a watched moment's final score must reach: the higher of config `gemini.min_score` and the profile's."""
    return max(configured, profile_bar)


def prompt_tag() -> str:
    return prompt_version_tag(load_prompt(WATCH_PROMPT), load_prompt(SKIM_PROMPT))


def blend(crowd: float, watched: float, profile: MomentProfile, *, origin: str = "crowd") -> float:
    """The final score. `origin` "skim": no crowd data behind the moment, so Gemini alone decides."""
    if origin == "skim":
        return round(watched, 1)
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
        GateResult(name="min_score", passed=True, detail=f"{final:.0f} >= gate"),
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


def _watch_all(
    client: GeminiClient,
    crowd: Sequence[CrowdCandidate],
    run: FinderRun,
    *,
    src: Path,
    duration_s: float,
    campaign: CampaignIn,
    profile: MomentProfile,
    prompt: Prompt,
    scratch: Path | None,
    runner: Runner,
    end: float | None = None,
) -> list[Watched]:
    """Watch every candidate, `gemini.watch_parallel` at a time, within the stage limit. A Gemini cap stops the
    candidates not yet started (`run.stopped`); spend caps and the watchdog stop everything and propagate."""
    g = client.app.gemini
    stage_end = client.clock() + g.watch_stage_limit_s
    if end is not None:
        stage_end = min(stage_end, end)
    stop = threading.Event()

    def one(cand: CrowdCandidate) -> Watched | None:
        if stop.is_set():
            return None
        now = client.clock()
        if now >= stage_end - 1.0:
            return Watched(candidate=cand, dropped=f"{WATCH_TIMEOUT}: watch stage limit reached before it started")
        try:
            return watch_candidate(
                client, cand, src=src, duration_s=duration_s, campaign=campaign, profile=profile, prompt=prompt,
                scratch=scratch, runner=runner, deadline=min(now + g.candidate_limit_s, stage_end),
            )  # fmt: skip
        except costs.GeminiCapReached as exc:
            stop.set()
            run.stopped = str(exc)
            return None
        except watchdog.StageTimeout as exc:  # safety net: the time plan should end the stage before the ceiling
            stop.set()
            run.stopped = f"time: {exc}"
            return Watched(candidate=cand, dropped=f"{WATCH_TIMEOUT}: {exc}")
        except BaseException:
            stop.set()
            raise

    out: list[Watched] = []
    with ThreadPoolExecutor(max_workers=g.watch_parallel, thread_name_prefix="watch") as pool:
        futures: list[Future[Watched | None]] = [
            pool.submit(contextvars.copy_context().run, one, cand) for cand in crowd
        ]
        try:
            for fut in futures:
                w = fut.result()
                if w is not None:
                    out.append(w)
        except BaseException:
            for f in futures:
                f.cancel()
            raise
    return out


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
    # Off-game and used footage leave before the max_candidates cap, so they never take a slot (2026-12-16).
    crowd = merge_crowd(clips, run.spikes, rules, duration_s=duration_s, exclude=exclude)
    if exclude:
        everything = merge_crowd(clips, run.spikes, rules, duration_s=duration_s, cap=False)
        run.excluded_used = sum(1 for c in everything if touches(c.span, exclude))
    run.stage_s["crowd"] = time.monotonic() - t0

    begin = client.clock()
    budget = max(0.0, watchdog.remaining()[0] - COPY_RESERVE_S)
    finder_end = begin + budget

    t0 = time.monotonic()
    stopped_tonight = client.stopped_tonight()
    if stopped_tonight:
        run.stopped = stopped_tonight
        log.warning("crowd finder: Gemini is stopped for tonight: %s", stopped_tonight)
    elif (
        profile.watch.skim_max_candidates > 0
        and client.app.gemini.skim_enabled
        and (client.app.gemini.skim_fallback_below == 0 or len(crowd) < client.app.gemini.skim_fallback_below)
    ):  # fallback only: the crowd is the signal; the skim runs when it is too thin
        with costs.stage("skim"):
            run.skim = skim_vod(client, src=src, duration_s=duration_s, profile=profile, scratch=scratch, runner=runner,
                                deadline=begin + SKIM_SHARE * budget)  # fmt: skip
        if run.skim.stopped:
            run.stopped = f"skim: {run.skim.stopped}"
        elif run.skim.out_of_time:
            log.warning("skim: time share used after %d chunk(s); the rest of the VOD is not skimmed", run.skim.chunks)
        proposals = [
            (p.start_s, p.end_s, p.what) for p in run.skim.proposals if not touches((p.start_s, p.end_s), exclude)
        ]
        crowd = add_skim(crowd, proposals, limit=profile.watch.skim_max_candidates)
    run.stage_s["skim"] = time.monotonic() - t0
    run.crowd = crowd
    result.windows_built = len(crowd)

    t0 = time.monotonic()
    prompt = load_prompt(WATCH_PROMPT)
    if stopped_tonight or run.skim.stop_scope == "night":  # Gemini stopped for tonight (night cap, Free Tier)
        log.warning("watch: skipped, %s", run.stopped)
        watched: list[Watched] = []
    else:
        with costs.stage("watch"):
            watched = _watch_all(client, crowd, run, src=src, duration_s=duration_s, campaign=campaign, profile=profile,
                                 prompt=prompt, scratch=scratch, runner=runner, end=finder_end)  # fmt: skip
    for w in watched:
        run.watched.append(w)
        if w.dropped and w.dropped.startswith(("gemini:", "media:", WATCH_TIMEOUT)):
            result.failed_batches.append(f"watch {w.candidate.start_s:.0f}s: {w.dropped}")
        if w.watched_score is not None:
            run.finals[id(w)] = blend(w.candidate.score, w.watched_score, profile, origin=w.candidate.origin)
    timed_out = sum(1 for w in watched if (w.dropped or "").startswith(WATCH_TIMEOUT))
    if timed_out:
        log.warning("watch: %d of %d candidates dropped as %s", timed_out, len(crowd), WATCH_TIMEOUT)
    run.stage_s["watch"] = time.monotonic() - t0

    kept: list[Watched] = []
    bar = min_score(client.app.gemini.min_score, profile.gates.min_score)
    for w in run.watched:
        if w.watched_score is None:
            continue
        if run.final(w) < bar:
            w.dropped = f"min_score: {run.final(w):.0f} < {bar:g}"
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
