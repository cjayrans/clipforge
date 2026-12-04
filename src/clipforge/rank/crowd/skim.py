"""Low-resolution Gemini skim of the whole VOD (prompt `prompts/skim_moments.md`, `gemini.skim_model`), in
overlapping chunks (`gemini.skim_chunk_s`, `skim_overlap_s`) at `gemini.skim_height` px and `skim_fps`, with audio,
cut keyframes-only (fast) with the next chunk cut while Gemini reads the current one.
It finds quiet visual moments the audience missed; every proposal is watched in full (watch.py) like a crowd
candidate. A chunk that fails is skipped and reported; a Gemini cap stops the skim (what it found is kept).
"""

from __future__ import annotations

import contextlib
import contextvars
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from clipforge import costs
from clipforge.ingest import watchdog
from clipforge.rank.catalogue import catalogue_values
from clipforge.rank.crowd.gemini_client import GeminiClient, GeminiError, VideoInput
from clipforge.rank.crowd.media import MediaError, Runner, cut, skim_chunks
from clipforge.rank.profile import MomentProfile
from clipforge.rank.prompts import Prompt, load_prompt

PROMPT_NAME = "skim_moments"


@dataclass(frozen=True)
class SkimProposal:
    start_s: float
    end_s: float
    what: str
    confidence: float


@dataclass
class SkimOutcome:
    proposals: list[SkimProposal] = field(default_factory=list)
    chunks: int = 0
    failed: list[str] = field(default_factory=list)
    stopped: str | None = None
    stop_scope: str | None = None  # "night" (night cap, Free Tier key) also stops the watch stage
    out_of_time: bool = False  # the finder's skim time share ran out (the rest of the VOD was not skimmed)
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0


def skim_schema(max_items: int) -> dict[str, Any]:
    item = {
        "type": "object",
        "properties": {
            "start_s": {"type": "number", "minimum": 0},
            "end_s": {"type": "number", "minimum": 0},
            "what": {"type": "string"},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        },
        "required": ["start_s", "end_s", "what", "confidence"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"moments": {"type": "array", "items": item, "maxItems": max_items}},
        "required": ["moments"],
        "additionalProperties": False,
    }


def parse_skim(raw: Any, *, offset_s: float, chunk_s: float, max_s: float) -> list[SkimProposal]:
    """Proposals on the VOD timeline; bad items are dropped, long ones are cut to `max_s` around their middle (the
    watch step decides the real cut)."""
    items = raw.get("moments") if isinstance(raw, dict) else None
    out: list[SkimProposal] = []
    for it in items if isinstance(items, list) else []:
        try:
            a, b = float(it["start_s"]), float(it["end_s"])
            conf = float(it.get("confidence", 0.5))
            what = str(it.get("what") or "")[:200]
        except (KeyError, TypeError, ValueError):
            continue
        a, b = max(0.0, a), min(chunk_s, b)
        if b <= a:
            continue
        if b - a > max_s:
            mid = (a + b) / 2
            a, b = mid - max_s / 2, mid + max_s / 2
        out.append(SkimProposal(offset_s + a, offset_s + b, what, max(0.0, min(1.0, conf))))
    return out


def dedupe(proposals: list[SkimProposal]) -> list[SkimProposal]:
    """Chunks overlap, so one moment can be proposed twice: keep the more confident."""
    kept: list[SkimProposal] = []
    for p in sorted(proposals, key=lambda x: -x.confidence):
        if all(
            min(p.end_s, k.end_s) - max(p.start_s, k.start_s) <= 0.5 * min(p.end_s - p.start_s, k.end_s - k.start_s)
            for k in kept
        ):
            kept.append(p)
    return kept


def skim_vod(
    client: GeminiClient,
    *,
    src: Path,
    duration_s: float,
    profile: MomentProfile,
    prompt: Prompt | None = None,
    scratch: Path | None = None,
    runner: Runner = watchdog.run_watched,
    deadline: float | None = None,
) -> SkimOutcome:
    """Chunks are cut keyframes-only, the next one while Gemini reads the current one. `deadline` (client.clock
    time): no chunk is started after it; what was found so far is kept (`out.out_of_time`)."""
    prompt = prompt or load_prompt(PROMPT_NAME)
    g = client.app.gemini
    out = SkimOutcome()
    limit = profile.watch.skim_max_proposals
    if limit <= 0 or not g.skim_enabled:
        return out
    base = catalogue_values(profile)
    chunks = skim_chunks(duration_s, g.skim_chunk_s, g.skim_overlap_s)
    with (
        tempfile.TemporaryDirectory(prefix="skim-", dir=scratch) as tmp,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="skim-cut") as pool,
    ):

        def start_cut(i: int) -> Future[Path]:
            a, b = chunks[i]
            dest = Path(tmp) / f"s{i}.mp4"
            ctx = contextvars.copy_context()  # the watchdog stage applies to the cut thread too
            return pool.submit(
                ctx.run, cut, src, a, b, dest, height=g.skim_height, fps=1.0, runner=runner, keyframes_only=True
            )

        pending: Future[Path] | None = start_cut(0) if chunks else None
        for i, (a, b) in enumerate(chunks):
            assert pending is not None
            fut, pending = pending, None
            if deadline is not None and client.clock() >= deadline:
                out.out_of_time = True
                fut.cancel()
                break
            out.chunks += 1
            try:
                path = fut.result()
            except MediaError as exc:
                out.failed.append(f"{a:.0f}-{b:.0f}s: {exc}")
                if i + 1 < len(chunks):
                    pending = start_cut(i + 1)
                continue
            if i + 1 < len(chunks):
                pending = start_cut(i + 1)
            video = (
                VideoInput(duration_s=b - a, data=path.read_bytes())
                if path.stat().st_size / 1e6 <= g.inline_max_mb
                else client.upload(path, b - a)
            )
            user = prompt.render_user(
                catalogue=base["catalogue"],
                rejects=base["rejects"],
                ranker_notes=base["ranker_notes"],
                chunk_s=f"{b - a:.0f}",
                max_proposals=limit,
                max_s=f"{profile.window.max_s:g}",
            )
            try:
                res = client.generate_json(
                    g.skim_model, video=video, system=prompt.system, prompt=user, schema=skim_schema(limit),
                    fps=g.skim_fps, resolution=g.skim_resolution,
                )  # fmt: skip
            except costs.GeminiCapReached as exc:
                out.stopped = str(exc)
                out.stop_scope = exc.scope
                break
            except GeminiError as exc:
                out.failed.append(f"{a:.0f}-{b:.0f}s: {exc}")
                continue
            finally:
                client.delete(video)
                path.unlink(missing_ok=True)
            out.tokens_in += res.input_tokens
            out.tokens_out += res.output_tokens + res.thought_tokens
            out.seconds += res.seconds
            out.proposals.extend(parse_skim(res.data, offset_s=a, chunk_s=b - a, max_s=profile.window.max_s))
        if pending is not None:
            pending.cancel()
            with contextlib.suppress(BaseException):
                pending.result()
    out.proposals = dedupe(out.proposals)
    return out
