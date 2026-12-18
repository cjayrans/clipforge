"""`cf source facecam` (feat/reframe): stored result, re-detection, campaign override, debug images."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.db import EventRow
from clipforge.ingest.registry import RegistryError, source_facecam
from clipforge.qa.probe import ProbeResult
from clipforge.render.facecam import FacecamDetection
from clipforge.schemas import PxBox
from tests.support.factories import Factory

SRC = ProbeResult(
    duration_s=3600.0, size_bytes=1, width=1920, height=1080, fps=30.0, video_codec="h264", audio_codec="aac",
    audio_streams=1, video_streams=1,
)  # fmt: skip
FOUND = FacecamDetection(
    status="found", src_w=1920, src_h=1080, hits=31, samples=40,
    box=PxBox(x=1400, y=700, w=444, h=264), face=PxBox(x=1572, y=764, w=100, h=110), gameplay=40,
    variation=14.2,
)  # fmt: skip


def _source(factory: Factory, tmp_path: Path, **campaign: Any) -> Any:
    media = tmp_path / "vod.mp4"
    media.write_bytes(b"x")
    return factory.source(factory.campaign(content_kind="game", **campaign), local_path=str(media))


def _grab(path: Path, t: float, w: int, h: int) -> Any:
    return np.zeros((h, w, 3), dtype=np.uint8)


def test_detects_once_stores_and_audits(factory: Factory, session: Session, tmp_path: Path) -> None:
    src = _source(factory, tmp_path)
    calls: list[Path] = []

    def detect(path: Path, windows: list[tuple[float, float]]) -> FacecamDetection:
        calls.append(path)
        return FOUND

    assert source_facecam(session, None, src.id, detect_fn=detect, probe_fn=lambda p: SRC) == FOUND
    assert source_facecam(session, None, src.id, detect_fn=detect, probe_fn=lambda p: SRC) == FOUND
    assert len(calls) == 1  # stored after the first run
    source_facecam(session, None, src.id, redetect=True, detect_fn=detect, probe_fn=lambda p: SRC)
    assert len(calls) == 2
    events = session.scalars(select(EventRow).where(EventRow.entity == "source", EventRow.actor == "operator")).all()
    assert len(events) == 2
    assert src.facecam_json["box"] == {"x": 1400, "y": 700, "w": 444, "h": 264}


def test_detection_that_cannot_run_is_an_error(factory: Factory, session: Session, tmp_path: Path) -> None:
    src = _source(factory, tmp_path)
    with pytest.raises(RegistryError, match="could not run"):
        source_facecam(session, None, src.id, detect_fn=lambda p, w: None, probe_fn=lambda p: SRC)
    assert src.facecam_json is None


def test_debug_images(factory: Factory, session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = _source(factory, tmp_path)
    out = tmp_path / "out" / "facecam.jpg"
    out.parent.mkdir()
    source_facecam(
        session, None, src.id, debug_image=out, detect_fn=lambda p, w: FOUND, probe_fn=lambda p: SRC, grab=_grab
    )
    assert out.is_file()
    assert (out.parent / "facecam_stacked.jpg").is_file()
    printed = " ".join(capsys.readouterr().out.split())  # rich wraps long lines
    assert (
        "facecam x 1400, y 700, 444x264 px of 1920x1080 (face in 31 of 40 gameplay frames; "
        "40 gameplay / 0 full-screen camera of 40 sampled frames, variation 14.2)"
    ) in printed


def test_campaign_box_wins_over_detection(factory: Factory, session: Session, tmp_path: Path) -> None:
    box = {"x_pct": 75, "y_pct": 65, "w_pct": 23, "h_pct": 24}
    src = _source(factory, tmp_path, facecam_box=box)

    def detect(path: Path, windows: list[tuple[float, float]]) -> FacecamDetection:
        raise AssertionError("detection must not run when the campaign sets facecam_box")

    assert source_facecam(session, None, src.id, detect_fn=detect, probe_fn=lambda p: SRC) is None


def test_missing_media_is_refused(factory: Factory, session: Session) -> None:
    src = factory.source(factory.campaign(content_kind="game"), local_path="/nope/vod.mp4")
    with pytest.raises(RegistryError, match="not on disk"):
        source_facecam(session, None, src.id, detect_fn=lambda p, w: FOUND, probe_fn=lambda p: SRC)


def test_no_store_shows_without_saving(factory: Factory, session: Session, tmp_path: Path) -> None:
    src = _source(factory, tmp_path)
    seen: list[list[tuple[float, float]]] = []
    factory.candidate(src, start_s=100.0, end_s=130.0)

    def detect(path: Path, windows: list[tuple[float, float]]) -> FacecamDetection:
        seen.append(windows)
        return FOUND

    assert source_facecam(session, None, src.id, store=False, detect_fn=detect, probe_fn=lambda p: SRC) == FOUND
    assert src.facecam_json is None
    assert seen == [[(100.0, 130.0)]]  # sampled inside the source's clip windows


# --- per-clip decision (--candidate / --window), 2026-12-18 ----------------------------------------------------


def _camera(path: Path, start: float, end: float, w: int, h: int) -> Any:
    from clipforge.render.facecam import ClipFacecamDecision, ClusterInfo
    from clipforge.render.reframe import FaceBox

    face = FaceBox(x=830, y=447, w=191, h=191, score=0.95)
    curtain = ClusterInfo("camera", PxBox(x=147, y=103, w=211, h=211), 12, 0.59, 4.7, "score 0.59 under 0.75")
    return ClipFacecamDecision(
        kind="camera_shot", frames=12, requested=12, src_h=h, face=PxBox(x=830, y=447, w=191, h=191),
        members=tuple((start + i, face) for i in range(9)), camera_share=0.75, variation=14.1, hits=9,
        clusters=(curtain,), debug_t=start,
    )  # fmt: skip


def test_candidate_window_shows_the_per_clip_decision_and_stores_nothing(
    factory: Factory, session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = _source(factory, tmp_path, layout="stacked")
    cand = factory.candidate(src, start_s=31996.5 - 31000, end_s=32039.0 - 31000)
    calls: list[tuple[float, float]] = []

    def clip_fn(path: Path, start: float, end: float, w: int, h: int) -> Any:
        calls.append((start, end))
        return _camera(path, start, end, w, h)

    out = tmp_path / "c80.jpg"
    d = source_facecam(
        session, None, src.id, candidate_id=cand.id, clip_fn=clip_fn, probe_fn=lambda p: SRC, grab=_grab,
        debug_image=out,
    )  # fmt: skip
    assert d is not None
    assert calls == [(996.5, 1039.0)]
    assert src.facecam_json is None  # nothing stored
    assert not session.scalars(select(EventRow).where(EventRow.entity == "source")).all()
    text = capsys.readouterr().out
    assert "decision: camera_shot: full-screen camera shot -> face crop" in text
    assert "score 0.59 under 0.75" in text
    assert "campaign layout stacked: crop that follows the streamer's face" in text
    assert out.exists()
    assert (tmp_path / "c80_facecrop.jpg").exists()


def test_a_candidate_of_another_source_is_refused(factory: Factory, session: Session, tmp_path: Path) -> None:
    src = _source(factory, tmp_path)
    other = factory.candidate()
    with pytest.raises(RegistryError, match="is not a candidate of source"):
        source_facecam(session, None, src.id, candidate_id=other.id, clip_fn=_camera, probe_fn=lambda p: SRC)


def test_a_window_works_too_and_a_campaign_box_is_checked_instead(
    factory: Factory, session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from clipforge.render.facecam import Presence

    src = _source(factory, tmp_path)
    assert source_facecam(session, None, src.id, window=(10.0, 22.0), clip_fn=_camera, probe_fn=lambda p: SRC)
    boxed = _source(factory, tmp_path, facecam_box={"x_pct": 72, "y_pct": 64, "w_pct": 25, "h_pct": 26})
    seen: list[PxBox] = []

    def presence(path: Path, box: PxBox, start: float, end: float) -> Presence:
        seen.append(box)
        return Presence(ratio=0.9, samples=24, face=PxBox(x=10, y=10, w=80, h=80), variation=12.0)

    def never(*a: Any) -> Any:
        raise AssertionError("per-clip detection must not run with a campaign box")

    assert source_facecam(
        session, None, boxed.id, window=(10.0, 22.0), clip_fn=never, presence_fn=presence, probe_fn=lambda p: SRC
    ) is None  # fmt: skip
    assert len(seen) == 1
    assert "sets facecam_box" in capsys.readouterr().out
