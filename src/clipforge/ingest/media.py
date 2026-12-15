"""Small media utilities shared by ingest and transcribe: hashing, ffprobe, and an injectable subprocess runner.

The Mac has no ffmpeg; everything that shells out takes a `runner` so unit tests can fake it. Real-tool tests skip
when `shutil.which("ffprobe")` is None.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

Runner = Callable[[Sequence[str]], str]
"""Run a command, return its stdout; raise MediaToolError on failure."""

HASH_CHUNK = 1 << 20


class MediaToolError(RuntimeError):
    """ffmpeg/ffprobe missing or failed."""


FFPROBE_TIMEOUT_S = 300  # ffprobe reads headers only


def run(args: Sequence[str], *, timeout: float | None = None) -> str:
    """Run a command, return its stdout; raise MediaToolError on failure.

    ffmpeg runs under the stall watchdog (ingest/watchdog.py): retried when it stops making progress for 10 min of
    active time, killed at the enclosing stage's ceiling. Host sleep does not count. Other tools (ffprobe) get a plain
    timeout (`timeout`, default FFPROBE_TIMEOUT_S)."""
    from clipforge.ingest import watchdog

    if args and Path(args[0]).name == "ffmpeg":
        try:
            code, stdout, tail = watchdog.run_watched(args)
        except FileNotFoundError as exc:
            raise MediaToolError(f"{args[0]} is not installed") from exc
        if code != 0:
            raise MediaToolError(f"{args[0]} failed (exit {code}): {tail}")
        return stdout
    limit = timeout if timeout is not None else FFPROBE_TIMEOUT_S
    try:
        proc = subprocess.run(list(args), check=True, capture_output=True, text=True, timeout=limit)
    except FileNotFoundError as exc:
        raise MediaToolError(f"{args[0]} is not installed") from exc
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or "").strip().splitlines()[-3:]
        raise MediaToolError(f"{args[0]} failed (exit {exc.returncode}): {' | '.join(tail)}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaToolError(f"{args[0]} timed out after {limit}s") from exc
    return proc.stdout


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class Probe:
    duration_s: float
    has_audio: bool
    has_video: bool


def ffprobe_args(path: Path | str) -> list[str]:
    return [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type",
        "-of",
        "json",
        str(path),
    ]


def parse_ffprobe(stdout: str) -> Probe:
    """Pure: parse `ffprobe_args` JSON output."""
    try:
        data = json.loads(stdout)
        duration = float(data["format"]["duration"])
    except (ValueError, KeyError, TypeError) as exc:
        raise MediaToolError(f"ffprobe output has no duration: {stdout[:200]!r}") from exc
    kinds = {s.get("codec_type") for s in data.get("streams", [])}
    return Probe(duration_s=duration, has_audio="audio" in kinds, has_video="video" in kinds)


def probe(path: Path | str, runner: Runner = run) -> Probe:
    return parse_ffprobe(runner(ffprobe_args(path)))


# A Twitch VOD saved by yt-dlp is a fragmented MP4: one moof+mdat pair per 2-second segment (2026-12-14: 218,689 of
# them in a 22 GB, 6.4 h file). Every ffprobe/ffmpeg open walks them all (about 2 minutes per open through the Docker
# volume), so each render timed out on its probe. `defragment` rewrites it once as a plain MP4 (one index).
FRAGMENT_SCAN_BOXES = 64


def is_fragmented_mp4(path: Path | str) -> bool:
    """True when the file's top-level MP4 boxes include a `moof` within the first FRAGMENT_SCAN_BOXES boxes. Reads
    only box headers (seeks past each box); False for anything that is not an MP4/MOV."""
    import struct

    p = Path(path)
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            pos = 0
            for _ in range(FRAGMENT_SCAN_BOXES):
                if pos + 8 > size:
                    return False
                fh.seek(pos)
                head = fh.read(16)
                if len(head) < 8:
                    return False
                length, kind = struct.unpack(">I4s", head[:8])
                if kind == b"moof":
                    return True
                if pos == 0 and kind != b"ftyp":
                    return False
                if length == 1:
                    if len(head) < 16:
                        return False
                    length = struct.unpack(">Q", head[8:16])[0]
                elif length == 0:
                    return False  # the last box runs to the end of the file
                if length < 8:
                    return False
                pos += length
    except OSError:
        return False
    return False


def defragment_args(src: Path | str, dest: Path | str) -> list[str]:
    """Copy (no re-encode) the video and audio into a plain MP4; data streams (Twitch timed metadata) are dropped."""
    return ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), "-map", "0:v", "-map", "0:a?", "-dn",
            "-c", "copy", "-f", "mp4", str(dest)]  # fmt: skip


def defragment(path: Path, runner: Runner = run, *, min_free_gb: float = 0.0) -> bool:
    """Rewrite a fragmented MP4 in place as a plain MP4 (atomic replace). Returns True when rewritten; False when it
    was not fragmented or there is not enough free disk for the copy (the file is kept as it is)."""
    if not is_fragmented_mp4(path):
        return False
    from clipforge.ingest import disk

    if disk.free_bytes(path.parent) < path.stat().st_size + min_free_gb * disk.GB:
        return False
    tmp = path.with_name(path.stem + ".defrag" + path.suffix)
    try:
        runner(defragment_args(path, tmp))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return True
