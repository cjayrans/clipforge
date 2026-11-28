"""Real ffmpeg: the Gemini window cut and the skim proxy (CI and the clipforge image; skipped without ffmpeg)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from clipforge.qa.probe import probe
from clipforge.rank.crowd.media import cut, skim_chunks

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "synthetic_90s.mp4"

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg/ffprobe"
)


def test_window_cut_is_small_480p_with_audio(tmp_path: Path) -> None:
    out = cut(FIXTURE, 10.0, 40.0, tmp_path / "w.mp4", height=480)
    p = probe(out)
    assert abs(p.duration_s - 30.0) < 0.6
    assert p.height == 480
    assert p.audio_streams == 1
    assert out.stat().st_size < 18_000_000


def test_skim_proxy_is_240p_one_fps(tmp_path: Path) -> None:
    a, b = skim_chunks(90.0, 60.0, 10.0)[0]
    out = cut(FIXTURE, a, b, tmp_path / "s.mp4", height=240, fps=1.0)
    p = probe(out)
    assert p.height == 240
    assert p.fps is not None
    assert p.fps <= 1.01
