"""Small mp4s for Gemini (ffmpeg through the stall watchdog; pure planning helpers).

A watched window is the candidate with `watch.context_s` either side, cut from the full source file to
`gemini.judge_height` px with its audio (mono AAC). The skim covers the whole VOD in overlapping chunks at
`gemini.skim_height` px and 1 fps (Gemini samples `skim_fps` of that) with audio. Files live in a scratch folder of
the run and are deleted with it; they are licensed campaign footage and go only to the Gemini API (paid tier,
`store=False`), never anywhere else.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from clipforge.ingest import watchdog

Runner = Callable[..., tuple[int, str, str]]  # (args, *, timeout_s=None) like watchdog.run_watched


class MediaError(RuntimeError):
    pass


class CutTimeout(MediaError):
    """The cut ran past its wall-clock limit and ffmpeg was killed."""


def window_bounds(start_s: float, end_s: float, context_s: float, duration_s: float) -> tuple[float, float]:
    """The span Gemini watches: the candidate plus `context_s` either side, inside the VOD."""
    return max(0.0, start_s - context_s), min(duration_s, end_s + context_s) if duration_s > 0 else end_s + context_s


def skim_chunks(duration_s: float, chunk_s: float, overlap_s: float) -> list[tuple[float, float]]:
    """Overlapping chunks covering [0, duration_s]; the last one is never shorter than a quarter chunk (it is
    merged into the one before)."""
    if duration_s <= 0:
        return []
    step = max(1.0, chunk_s - overlap_s)
    out: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_s:
        end = min(duration_s, start + chunk_s)
        out.append((start, end))
        if end >= duration_s:
            break
        start += step
    if len(out) > 1 and out[-1][1] - out[-1][0] < chunk_s / 4:
        last = out.pop()
        out[-1] = (out[-1][0], last[1])
    return out


def cut_args(
    src: Path, start_s: float, end_s: float, out: Path, *, height: int, fps: float | None, keyframes_only: bool = False
) -> list[str]:
    """`keyframes_only` (skim proxies): decode only keyframes (`-skip_frame nokey`; Twitch VODs have one every 2 s,
    matching the skim's 0.5 fps). Measured 2026-12-04 on a 1080p60 VOD: a 20-min chunk in 32 s instead of 179 s."""
    vf = f"scale=-2:{height}" + (f",fps={fps:g}" if fps else "")
    fast = ["-skip_frame", "nokey"] if keyframes_only else []
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *fast,
        "-ss", f"{start_s:.3f}", "-i", str(src), "-t", f"{max(0.1, end_s - start_s):.3f}",
        "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
        "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "48k", "-ac", "1",
        "-movflags", "+faststart", str(out),
    ]  # fmt: skip


def cut(
    src: Path,
    start_s: float,
    end_s: float,
    out: Path,
    *,
    height: int,
    fps: float | None = None,
    runner: Runner = watchdog.run_watched,
    timeout_s: float | None = None,
    keyframes_only: bool = False,
) -> Path:
    """`timeout_s`: hard wall-clock limit for ffmpeg (killed past it, CutTimeout)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    args = cut_args(src, start_s, end_s, out, height=height, fps=fps, keyframes_only=keyframes_only)
    try:
        code, _, err = runner(args) if timeout_s is None else runner(args, timeout_s=timeout_s)
    except watchdog.StepDeadline as exc:
        raise CutTimeout(f"timeout: cutting {start_s:.1f}-{end_s:.1f}s passed {timeout_s:.0f}s") from exc
    if code != 0 or not out.is_file() or out.stat().st_size == 0:
        raise MediaError(f"ffmpeg could not cut {start_s:.1f}-{end_s:.1f}s: {err.strip()[-200:]}")
    return out
