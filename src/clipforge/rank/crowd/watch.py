"""Gemini watches one candidate (video + audio, `watch.context_s` either side) and judges it (prompt
`prompts/watch_moment.md`, JSON forced by a schema built from the moment profile).

Gates, in order: `skip_rules` (a skip flag whose profile rule is `reject` drops it, `penalize` multiplies the score);
`content` (Gemini must see a trigger and a payoff); `window` (rank/crowd/window.py: open on the trigger, end 1.5 s
after the payoff, at most 45 s, tightest self-contained span or drop; for a crowd candidate the cut must also hold
at least `MIN_MARK_OVERLAP` of the marked moment). The watched score is the profile-weighted
rubric (0-100) x penalties (`watch.stranger_penalty` when a stranger would not get it within 2 s). Review flags never
drop a moment; the Telegram preview asks the operator to check it.

Judge and fallback: `gemini.judge_model` judges. After `gemini.fallback_after_overloads` overloaded (503) replies, or
a call that ran out of time, the candidate is judged once more by `gemini.fallback_model` (never a Flash-Lite model)
within the same candidate deadline. `Watched.model` records which model judged it.
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from clipforge import costs
from clipforge.ingest import watchdog
from clipforge.rank.catalogue import catalogue_values
from clipforge.rank.crowd.crowd import CrowdCandidate, overlaps
from clipforge.rank.crowd.gemini_client import CallStats, GeminiClient, GeminiError, GeminiResult, VideoInput
from clipforge.rank.crowd.media import CutTimeout, MediaError, Runner, cut, window_bounds
from clipforge.rank.crowd.window import Cut, Drop, decide_cut
from clipforge.rank.moment_score import weighted_score
from clipforge.rank.profile import MomentProfile
from clipforge.rank.prompts import Prompt, campaign_brief, escape_text, load_prompt
from clipforge.schemas import CampaignIn

WATCH_TIMEOUT = "watch_timeout"  # a drop for running out of time (call, cut, candidate or stage limit)
log = logging.getLogger(__name__)

PROMPT_NAME = "watch_moment"
TEXT_MAX = 300
# The cut must hold the moment the crowd marked (at least this share of the shorter of cut and mark), or Gemini has
# picked something else in the context around it (2026-12-16). Skim candidates have no crowd mark.
MIN_MARK_OVERLAP = 0.25


class WatchVerdict(BaseModel):
    what_happens: str = Field(default="", max_length=TEXT_MAX)
    setup: str = Field(default="", max_length=TEXT_MAX)
    turn: str = Field(default="", max_length=TEXT_MAX)
    visible_reaction: str = Field(default="", max_length=TEXT_MAX)
    payoff: str = Field(default="", max_length=TEXT_MAX)
    has_trigger: bool
    has_payoff: bool
    has_visible_reaction: bool = False
    stranger_gets_it_2s: bool
    trigger_s: float = Field(ge=0)
    payoff_end_s: float = Field(ge=0)
    tight_start_s: float | None = Field(default=None, ge=0)
    archetype: str
    scores: dict[str, int]
    skip_flags: list[str] = Field(default_factory=list)
    review_flags: list[str] = Field(default_factory=list)
    reason: str = Field(default="", max_length=TEXT_MAX)


def _text(n: int = TEXT_MAX) -> dict[str, Any]:
    return {"type": "string", "maxLength": n}


def _ids(ids: list[str]) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string", "enum": ids or ["none"]}}


def watch_schema(profile: MomentProfile) -> dict[str, Any]:
    """The forced output schema (the JSON Schema subset Gemini supports: maxLength is ignored by Gemini and checked
    here instead; enums, required, additionalProperties are enforced)."""
    score = {"type": "integer", "minimum": 0, "maximum": 10}
    return {
        "type": "object",
        "properties": {
            "what_happens": _text(),
            "setup": _text(),
            "turn": _text(),
            "visible_reaction": _text(),
            "payoff": _text(),
            "has_trigger": {"type": "boolean"},
            "has_payoff": {"type": "boolean"},
            "has_visible_reaction": {"type": "boolean"},
            "stranger_gets_it_2s": {"type": "boolean"},
            "trigger_s": {"type": "number", "minimum": 0},
            "payoff_end_s": {"type": "number", "minimum": 0},
            "tight_start_s": {"type": "number", "minimum": 0},
            "archetype": {"type": "string", "enum": profile.archetype_ids},
            "scores": {
                "type": "object",
                "properties": dict.fromkeys(profile.rubric_ids, score),
                "required": profile.rubric_ids,
                "additionalProperties": False,
            },
            "skip_flags": _ids([r.id for r in profile.skip_rules]),
            "review_flags": _ids([r.id for r in profile.review_flags]),
            "reason": _text(),
        },
        "required": [
            "what_happens", "setup", "turn", "visible_reaction", "payoff", "has_trigger", "has_payoff",
            "has_visible_reaction", "stranger_gets_it_2s", "trigger_s", "payoff_end_s", "tight_start_s",
            "archetype", "scores", "skip_flags", "review_flags", "reason",
        ],
        "additionalProperties": False,
    }  # fmt: skip


def _clip_text(raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    for k in ("what_happens", "setup", "turn", "visible_reaction", "payoff", "reason"):
        if isinstance(out.get(k), str):
            out[k] = out[k][:TEXT_MAX]
    return out


def parse_watch(raw: Any, profile: MomentProfile) -> WatchVerdict | None:
    """Validated verdict, or None when Gemini's answer does not fit the schema (scores out of range, unknown ids)."""
    if not isinstance(raw, dict):
        return None
    try:
        v = WatchVerdict.model_validate(_clip_text(raw))
    except ValidationError:
        return None
    if set(v.scores) != set(profile.rubric_ids) or any(not 0 <= x <= 10 for x in v.scores.values()):
        return None
    if v.archetype not in profile.archetype_ids:
        v.archetype = "other"
    known_skip = {r.id for r in profile.skip_rules}
    known_review = {r.id for r in profile.review_flags}
    v.skip_flags = [f for f in dict.fromkeys(v.skip_flags) if f in known_skip]
    v.review_flags = [f for f in dict.fromkeys(v.review_flags) if f in known_review]
    return v


@dataclass
class Watched:
    candidate: CrowdCandidate
    verdict: WatchVerdict | None = None
    cut: Cut | None = None
    dropped: str | None = None  # gate name: reason
    watched_score: float | None = None
    penalties: list[str] = field(default_factory=list)
    offset_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    estimate_tokens: int = 0
    seconds: float = 0.0
    model: str | None = None  # the model that judged it (judge or fallback); None when no answer came back
    fallback: str | None = None  # why the fallback model was asked, when it was
    calls: CallStats = field(default_factory=CallStats)
    wall_s: float = 0.0

    def gemini_record(self) -> dict[str, Any]:
        v = self.verdict
        rec: dict[str, Any] = {
            "model_window": [round(self.offset_s, 1)],
            "judge_model": self.model,
            "fallback": self.fallback,
            "attempts": self.calls.attempts,
            "overloads": self.calls.overloads,
            "timeouts": self.calls.timeouts,
            "dropped": self.dropped,
            "penalties": self.penalties,
        }
        if v is not None:
            rec.update(v.model_dump(exclude={"scores"}))
            rec["scores"] = dict(v.scores)
        if self.cut is not None:
            rec["cut_note"] = self.cut.note
        return rec


def score_verdict(v: WatchVerdict, profile: MomentProfile) -> tuple[float | None, list[str], str | None]:
    """(watched score 0-100 or None when dropped, penalties applied, drop reason)."""
    penalty = 1.0
    applied: list[str] = []
    for flag in v.skip_flags:
        rule = profile.skip_rule(flag)
        if rule is None:
            continue
        if rule.action == "reject":
            return None, applied, f"skip_rules: {flag}"
        penalty *= rule.penalty
        applied.append(f"{flag} x{rule.penalty:g}")
    if not (v.has_trigger and v.has_payoff):
        missing = [n for n, ok in (("trigger", v.has_trigger), ("payoff", v.has_payoff)) if not ok]
        return None, applied, f"content: no visible {' or '.join(missing)}"
    if not v.stranger_gets_it_2s:
        penalty *= profile.watch.stranger_penalty
        applied.append(f"stranger would not get it x{profile.watch.stranger_penalty:g}")
    return weighted_score(v.scores, profile, penalty), applied, None


def render_prompt(
    prompt: Prompt,
    profile: MomentProfile,
    campaign: CampaignIn,
    cand: CrowdCandidate,
    *,
    offset_s: float,
    video_s: float,
    max_s: float,
) -> str:
    values = catalogue_values(profile)
    values.update(
        campaign_brief=campaign_brief(campaign),
        video_s=f"{video_s:.0f}",
        mark_from_s=f"{max(0.0, cand.start_s - offset_s):.0f}",
        mark_to_s=f"{max(0.0, cand.end_s - offset_s):.0f}",
        evidence=escape_text(cand.evidence()),
        max_s=f"{max_s:g}",
        post_payoff_s=f"{profile.watch.post_payoff_s:g}",
    )
    return prompt.render_user(**values)


def length_limits(profile: MomentProfile, campaign: CampaignIn) -> tuple[float, float]:
    lo = max(profile.window.min_s, campaign.min_clip_s or 0.0)
    hi = min(profile.window.max_s, campaign.max_clip_s or profile.window.max_s)
    return lo, hi


def watch_candidate(
    client: GeminiClient,
    cand: CrowdCandidate,
    *,
    src: Path,
    duration_s: float,
    campaign: CampaignIn,
    profile: MomentProfile,
    prompt: Prompt | None = None,
    scratch: Path | None = None,
    runner: Runner = watchdog.run_watched,
    deadline: float | None = None,
) -> Watched:
    """Cut the window, ask Gemini (fallback model on overload), apply the gates and the cut rules. Everything ends
    by `deadline` (monotonic; default `gemini.candidate_limit_s` from now). Gemini cap errors propagate (they stop
    the finder); any other failure drops just this candidate with the reason."""
    t_start = client.clock()
    deadline = deadline if deadline is not None else t_start + client.app.gemini.candidate_limit_s
    w = _watch(client, cand, src=src, duration_s=duration_s, campaign=campaign, profile=profile, prompt=prompt,
               scratch=scratch, runner=runner, deadline=deadline)  # fmt: skip
    w.wall_s = client.clock() - t_start
    if w.dropped:
        log.info("watch %.0f-%.0fs dropped: %s", cand.start_s, cand.end_s, w.dropped)
    return w


def _judge(
    client: GeminiClient, w: Watched, video: VideoInput, system: str, user: str, schema: dict[str, Any], deadline: float
) -> GeminiResult:
    """The judge, then (on overload or a timed-out call) the fallback model once, within the candidate deadline."""
    g = client.app.gemini
    fallback = client.fallback_model
    kw: dict[str, Any] = {"video": video, "system": system, "prompt": user, "schema": schema, "fps": g.judge_fps,
                              "resolution": g.judge_resolution, "deadline": deadline, "stats": w.calls}  # fmt: skip
    try:
        return client.generate_json(
            g.judge_model, **kw, stop_after_overloads=g.fallback_after_overloads if fallback else None
        )
    except GeminiError as exc:
        overloaded = w.calls.overloads >= g.fallback_after_overloads
        if fallback is None or not (overloaded or w.calls.timeouts):
            raise
        if client.clock() >= deadline - 1.0:
            raise GeminiError(f"timeout: candidate limit reached before the fallback ({exc})") from exc
        w.fallback = (
            f"{g.judge_model}: {w.calls.overloads} overloaded repl{'y' if w.calls.overloads == 1 else 'ies'}"
            if overloaded
            else f"{g.judge_model}: timed out"
        )
        log.warning("watch: %s; asking %s", w.fallback, fallback)
        return client.generate_json(fallback, **kw)


def _watch(
    client: GeminiClient,
    cand: CrowdCandidate,
    *,
    src: Path,
    duration_s: float,
    campaign: CampaignIn,
    profile: MomentProfile,
    prompt: Prompt | None,
    scratch: Path | None,
    runner: Runner,
    deadline: float,
) -> Watched:
    prompt = prompt or load_prompt(PROMPT_NAME)
    g = client.app.gemini
    a, b = window_bounds(cand.start_s, cand.end_s, profile.watch.context_s, duration_s)
    w = Watched(candidate=cand, offset_s=a)
    lo, hi = length_limits(profile, campaign)
    with tempfile.TemporaryDirectory(prefix="watch-", dir=scratch) as tmp:
        left = deadline - client.clock()
        if left < 1.0:
            w.dropped = f"{WATCH_TIMEOUT}: no time left to cut the window"
            return w
        try:
            path = cut(src, a, b, Path(tmp) / "w.mp4", height=g.judge_height, runner=runner, timeout_s=left)
        except CutTimeout as exc:
            w.dropped = f"{WATCH_TIMEOUT}: {exc}"
            return w
        except MediaError as exc:
            w.dropped = f"media: {exc}"
            return w
        size_mb = path.stat().st_size / 1e6
        video: VideoInput | None = None
        try:
            video = (
                VideoInput(duration_s=b - a, data=path.read_bytes())
                if size_mb <= g.inline_max_mb
                else client.upload(path, b - a, deadline=deadline)
            )
            user = render_prompt(prompt, profile, campaign, cand, offset_s=a, video_s=b - a, max_s=hi)
            res = _judge(client, w, video, prompt.system, user, watch_schema(profile), deadline)
        except (costs.GeminiCapReached, costs.SpendCapReached, costs.SourceSpendCapReached, watchdog.WatchdogError):
            raise
        except GeminiError as exc:
            msg = str(exc)
            w.dropped = f"{WATCH_TIMEOUT}: {msg}" if "timeout" in msg.lower() and client.clock() >= deadline - 1.0 \
                else f"gemini: {msg}"  # fmt: skip
            return w
        finally:
            if video is not None:
                client.delete(video)
    w.model = res.model
    w.tokens_in, w.tokens_out, w.estimate_tokens, w.seconds = (
        res.input_tokens,
        res.output_tokens + res.thought_tokens,
        res.estimate_tokens,
        res.seconds,
    )
    v = parse_watch(res.data, profile)
    if v is None:
        w.dropped = "gemini: answer did not fit the schema"
        return w
    w.verdict = v
    score, w.penalties, reason = score_verdict(v, profile)
    if reason is not None:
        w.dropped = reason
        return w
    decision = decide_cut(
        trigger_s=v.trigger_s, payoff_end_s=v.payoff_end_s, tight_start_s=v.tight_start_s, offset_s=a,
        media_end_s=duration_s, min_s=lo, max_s=hi, post_payoff_s=profile.watch.post_payoff_s,
    )  # fmt: skip
    if isinstance(decision, Drop):
        w.dropped = f"window: {decision.reason}"
        return w
    if cand.origin != "skim" and overlaps((decision.start_s, decision.end_s), cand.span) < MIN_MARK_OVERLAP:
        w.dropped = (
            f"window: cut misses the crowd moment ({decision.start_s:.0f}-{decision.end_s:.0f}s vs "
            f"{cand.start_s:.0f}-{cand.end_s:.0f}s)"
        )
        return w
    w.cut = decision
    w.watched_score = score
    return w
