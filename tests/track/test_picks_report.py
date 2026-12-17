"""Why a clip was picked (2026-12-16): the preview's score line, `cf report picks` and `cf source crowd-replay`."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import ChatStreamRow
from clipforge.db.transitions import transition
from clipforge.ingest.models import set_source_status
from clipforge.rank.crowd.replay import crowd_replay
from clipforge.review.views import preview_caption, why_line
from clipforge.schemas import ClipState, SourceStatus
from clipforge.track.picks_report import report_picks, vod_time
from tests.support.factories import Factory

EVIDENCE = 'viewer clip 3,412 views "he flew" (+2 more); chat x6.2 baseline (z 7.1, 212 chatters), 140 laugh'


def _crowd_candidate(factory: Factory, **kw: object) -> object:
    data: dict[str, object] = {
        "score": 84,
        "crowd_score": 87.0,
        "watched_score": 80.0,
        "found_by": "crowd",
        "crowd_json": {"evidence": EVIDENCE},
        "gemini_json": {"what_happens": "His car launches off a ramp into a helicopter."},
        "start_s": 7425.0,
        "end_s": 7450.0,
    }
    data.update(kw)
    return factory.candidate(**data)


def _review(session: Session, clip: object, *states: ClipState) -> None:
    for st in states:
        transition(session, clip, st)  # type: ignore[arg-type]


def test_preview_says_why_the_clip_was_picked(factory: Factory, session: Session, settings: Settings) -> None:
    cand = _crowd_candidate(factory, hook="Wait for it")
    clip = factory.clip(cand)
    text = preview_caption(session, settings, clip)
    assert f"Score 84 · crowd 87 · Gemini 80 — {EVIDENCE}" in text
    assert text.index("Score 84") < text.index("Approve = post it")
    plain = factory.clip(factory.candidate(hook="talk"))
    assert "Score" not in preview_caption(session, settings, plain)  # no crowd data: no line


def test_why_line_is_kept_short(factory: Factory) -> None:
    cand = _crowd_candidate(factory, crowd_json={"evidence": "x" * 1000}, watched_score=None)
    line = why_line(cand)  # type: ignore[arg-type]
    assert line.startswith("Score 84 · crowd 87 — x")
    assert len(line) == 300
    assert line.endswith("…")


def test_why_line_for_a_moment_without_crowd_data(factory: Factory) -> None:
    cand = _crowd_candidate(factory, score=82, crowd_score=0.0, watched_score=82.0, found_by="skim",
                            crowd_json={"evidence": "none"})  # fmt: skip
    assert why_line(cand) == "Score 82 · no crowd data · Gemini 82"  # type: ignore[arg-type]


def test_report_lists_the_run_each_pick_and_approved_vs_rejected(
    factory: Factory, session: Session, settings: Settings
) -> None:
    src = factory.source(url="https://www.twitch.tv/videos/123", duration_s=14000.0)
    set_source_status(
        session, src, SourceStatus.RANKED, detail="finder crowd_video (gta6-streamer-v4); 12 viewer clips"
    )
    good = _crowd_candidate(factory, source=src)
    weak = _crowd_candidate(factory, source=src, score=76, crowd_score=41.0, watched_score=95.0, start_s=100.0,
                            end_s=125.0, crowd_json={"evidence": "viewer clip 12 views"})  # fmt: skip
    _review(session, factory.clip(good), ClipState.PENDING_REVIEW, ClipState.APPROVED)
    _review(session, factory.clip(weak), ClipState.PENDING_REVIEW, ClipState.REJECTED)
    session.flush()

    text = report_picks(session, settings, "3d")
    assert "finder crowd_video (gta6-streamer-v4); 12 viewer clips" in text
    assert f"#{good.id} [approved] score 84 · crowd 87 · Gemini 80 · found by crowd · 2:03:45-2:04:10 (25s)" in text  # type: ignore[attr-defined]
    assert f"#{weak.id} [rejected] score 76 · crowd 41 · Gemini 95" in text  # type: ignore[attr-defined]
    assert "Gemini saw: His car launches" in text
    assert "approved  n=1   final  84 · crowd  87 · Gemini  80" in text
    assert "rejected  n=1   final  76 · crowd  41 · Gemini  95" in text
    assert "no candidates" in report_picks(session, settings, "3d", source_id=999)


def test_vod_time() -> None:
    assert vod_time(7425.4) == "2:03:45"
    assert vod_time(59) == "0:00:59"


def test_crowd_replay_lists_the_chat_spike_and_what_was_picked_there(
    factory: Factory, session: Session, settings: Settings, tmp_path: Path
) -> None:
    camp = factory.campaign(moment_profile="gta6-streamer")
    src = factory.source(camp, url="https://www.twitch.tv/videos/555", duration_s=3000.0)
    start = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
    path = tmp_path / "chat.jsonl.gz"
    rows = [{"ts": (start.timestamp() + t + k) * 1000, "u": f"u{(t + k) % 30}", "m": "hi"}
            for t in range(0, 3000, 10) for k in range(3)]  # fmt: skip
    rows += [{"ts": (start.timestamp() + 1500 + i * 0.2) * 1000, "u": f"b{i}", "m": "KEKW"} for i in range(60)]
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows))
    session.add(ChatStreamRow(login="s", broadcaster_id="1", stream_id="x", started_at=start, path=str(path),
                              messages=len(rows), vod_id="555", source_id=src.id))  # fmt: skip
    picked = _crowd_candidate(factory, source=src, start_s=1480.0, end_s=1500.0, crowd_score=55.0)
    session.flush()

    text = crowd_replay(session, settings, src.id, helix=None)
    assert "no Twitch credentials: viewer clips skipped" in text
    assert "1 chat spikes" in text
    gate = max(settings.app.gemini.min_score, 40.0)  # the higher of config and the profile's gates.min_score
    assert (
        f"a moment needs crowd >= {(gate - 40) / 0.6:.0f} to pass min_score {gate:g} (even with Gemini at 100)" in text
    )
    assert " 1. 0:24:" in text
    assert f"picked before: #{picked.id} crowd 55 → candidate" in text  # type: ignore[attr-defined]
