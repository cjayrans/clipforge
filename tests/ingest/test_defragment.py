"""2026-12-14: Twitch VODs saved as fragmented MP4 (218,689 fragments in 22 GB) took about 2 minutes per ffprobe, so
every render timed out on its probe ("23 things went wrong overnight"). A fragmented MP4 is rewritten once as a
plain MP4 right after download."""

from __future__ import annotations

import shutil
import struct
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from clipforge.ingest import disk, media


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def write(path: Path, *boxes: bytes) -> Path:
    path.write_bytes(b"".join(boxes))
    return path


def test_a_fragmented_mp4_is_recognised_from_its_box_headers(tmp_path: Path) -> None:
    frag = write(tmp_path / "f.mp4", box(b"ftyp", b"isom" * 4), box(b"moov", b"x" * 100), box(b"emsg", b"e"),
                 box(b"moof", b"m" * 20), box(b"mdat", b"d" * 500))  # fmt: skip
    assert media.is_fragmented_mp4(frag)


def test_a_plain_mp4_or_other_file_is_not_fragmented(tmp_path: Path) -> None:
    plain = write(tmp_path / "p.mp4", box(b"ftyp", b"isom"), box(b"mdat", b"d" * 500), box(b"moov", b"x" * 50))
    assert not media.is_fragmented_mp4(plain)
    assert not media.is_fragmented_mp4(write(tmp_path / "w.wav", b"RIFF\x00\x00\x00\x00WAVEfmt "))
    assert not media.is_fragmented_mp4(write(tmp_path / "e.mp4", b""))
    assert not media.is_fragmented_mp4(tmp_path / "missing.mp4")
    # a broken box length never loops forever
    assert not media.is_fragmented_mp4(write(tmp_path / "b.mp4", box(b"ftyp"), struct.pack(">I4s", 3, b"junk")))


def test_defragment_rewrites_in_place_with_a_stream_copy(tmp_path: Path) -> None:
    src = write(tmp_path / "11.mp4", box(b"ftyp"), box(b"moov"), box(b"moof"), box(b"mdat", b"d" * 100))
    calls: list[list[str]] = []

    def runner(args: Sequence[str]) -> str:
        calls.append(list(args))
        Path(args[-1]).write_bytes(box(b"ftyp") + box(b"mdat", b"d" * 100) + box(b"moov"))
        return ""

    assert media.defragment(src, runner)
    assert calls[0][0] == "ffmpeg"
    assert "-c" in calls[0]
    assert calls[0][calls[0].index("-c") + 1] == "copy"
    assert calls[0][-1] != str(src)  # never writes over the file it reads
    assert not media.is_fragmented_mp4(src)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["11.mp4"]


def test_defragment_leaves_the_file_when_ffmpeg_fails_or_disk_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = box(b"ftyp") + box(b"moov") + box(b"moof") + box(b"mdat", b"d" * 100)
    src = write(tmp_path / "12.mp4", data)

    def failing(args: Sequence[str]) -> str:
        Path(args[-1]).write_bytes(b"half")
        raise media.MediaToolError("ffmpeg failed")

    with pytest.raises(media.MediaToolError):
        media.defragment(src, failing)
    assert src.read_bytes() == data
    assert sorted(p.name for p in tmp_path.iterdir()) == ["12.mp4"]

    monkeypatch.setattr(disk, "free_bytes", lambda _d: 10)
    assert not media.defragment(src, failing)
    assert src.read_bytes() == data


def test_a_plain_file_is_never_rewritten(tmp_path: Path) -> None:
    src = write(tmp_path / "13.mp4", box(b"ftyp"), box(b"mdat", b"d"), box(b"moov"))

    def runner(args: Sequence[str]) -> str:
        raise AssertionError("ffmpeg must not run")

    assert not media.defragment(src, runner)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_real_fragmented_mp4_becomes_plain_and_keeps_its_length(tmp_path: Path) -> None:
    src = tmp_path / "v.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=6:size=320x240:rate=30", "-f", "lavfi",
         "-i", "sine=duration=6", "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac",
         "-movflags", "frag_keyframe+empty_moov", str(src)],
        check=True,
    )  # fmt: skip
    assert media.is_fragmented_mp4(src)
    before = media.probe(src)
    assert media.defragment(src)
    assert not media.is_fragmented_mp4(src)
    after = media.probe(src)
    assert after.has_audio
    assert after.has_video
    assert abs(after.duration_s - before.duration_s) < 0.2
