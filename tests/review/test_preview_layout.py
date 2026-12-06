"""Layout lines (feat/reframe) are kept for status/reports; the Telegram preview stays short (2026-12-06)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.review.views import layout_line, preview_caption
from tests.compliance._helpers import manifest
from tests.support.factories import Factory


def test_layout_line_names_the_layout_and_render_time(factory: Factory, session: Session, settings: Settings) -> None:
    clip = factory.clip(layout="stacked", render_s=41.6)
    assert layout_line(clip) == "Layout: stacked (facecam top, gameplay below) | render 42s"
    assert "Layout" not in preview_caption(session, settings, clip)


def test_preview_leaves_layout_reasons_out(
    factory: Factory, session: Session, settings: Settings, tmp_path: Path
) -> None:
    path = tmp_path / "clip_1.mp4"
    m = manifest(
        clip_path=str(path),
        layout="crop",
        layout_reason="stacked: a face is in the facecam box in 20% of 60 sampled frames, needs 60%; "
        "shot 20.0s stationary (salient motion stays in the centre crop)",
    )
    path.with_suffix(".manifest.json").write_text(m.model_dump_json())
    clip = factory.clip(path=str(path), layout="crop", render_s=30.0)
    assert layout_line(clip) == "Layout: crop (9:16 gameplay crop) | render 30s"
    text = preview_caption(session, settings, clip)
    assert "Not used" not in text
    assert "shot 20.0s" not in text


def test_clips_rendered_before_layouts_read_as_fit(factory: Factory, session: Session, settings: Settings) -> None:
    assert layout_line(factory.clip()) == "Layout: fit (whole frame over blur)"
