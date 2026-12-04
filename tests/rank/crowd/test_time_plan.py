"""The finder plans its time inside the enclosing watchdog stage (4 Dec 2026: a 3.71 h VOD used the whole 60 min rank
ceiling, the kill threw away every watched candidate). Skim cuts decode keyframes only."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import AppConfig
from clipforge.db import make_session_factory
from clipforge.ingest import watchdog
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.finder import COPY_RESERVE_S, find_moments
from clipforge.rank.crowd.gemini_client import GeminiClient
from clipforge.rank.crowd.media import cut_args
from clipforge.rank.crowd.watch import WATCH_TIMEOUT
from clipforge.rank.profile import load_profile
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.factories import campaign_in

PROFILE = load_profile("gta6-streamer")
CLIPS = [ViewerClip("c1", 1000, 1030, 900, "big crash"), ViewerClip("c2", 2000, 2030, 20)]


@pytest.fixture
def ledger(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    if body["model"] == "gemini-3.5-flash-lite":
        return {"moments": [{"start_s": 300, "end_s": 320, "what": "car glitches into the sky", "confidence": 0.8}]}
    return verdict(scores=dict.fromkeys(PROFILE.rubric_ids, 8))


class StepClock:
    """Monotonic clock that moves `step` seconds on every read (each read stands for work being done)."""

    def __init__(self, step: float) -> None:
        self.t, self.step = 1000.0, step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


def _serial(app: AppConfig) -> AppConfig:
    return app.model_copy(update={"gemini": app.gemini.model_copy(update={"watch_parallel": 1})})


def _client(ledger: sessionmaker[Session], app: AppConfig, clock: Any = None) -> GeminiClient:
    kw: dict[str, Any] = {"clock": clock} if clock is not None else {}
    return GeminiClient(None, ledger=ledger, app=app, sdk=FakeSDK(default=_answer), backoff_s=0,
                        sleep=lambda _s: None, **kw)  # fmt: skip


def _find(client: GeminiClient, tmp: Path, runner: Any, duration_s: float = 3000.0) -> Any:
    return find_moments(
        client=client, source_id=1, src=tmp / "vod.mp4", duration_s=duration_s, campaign=campaign_in(),
        profile=PROFILE, clips=CLIPS, scratch=tmp, runner=runner,
    )  # fmt: skip


def test_skim_cuts_decode_keyframes_only_and_watch_cuts_do_not(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    runner, calls = fake_runner()
    _find(_client(ledger, app_config), tmp_path, runner)
    skims = [c for c in calls if "scale=-2:240,fps=1" in c]
    watches = [c for c in calls if c not in skims]
    assert skims
    assert watches
    for c in skims:
        assert c[c.index("-skip_frame") + 1] == "nokey"
        assert c.index("-skip_frame") < c.index("-i")
    assert all("-skip_frame" not in c for c in watches)
    assert "-skip_frame" not in cut_args(Path("a"), 0, 1, Path("b"), height=480, fps=None)


def test_no_time_left_in_the_stage_ends_with_nothing_watched_instead_of_a_kill(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    runner, calls = fake_runner()
    with watchdog.stage("rank", ceiling_s=COPY_RESERVE_S):  # nothing left after the copy reserve
        result, run = _find(_client(ledger, app_config), tmp_path, runner)
    assert run.skim.out_of_time
    assert run.skim.chunks == 0
    assert result.candidates == []
    assert all((w.dropped or "").startswith(WATCH_TIMEOUT) for w in run.watched)
    assert "skim stopped for time" in result.detail_extra


def test_a_long_vod_keeps_the_picks_watched_before_time_ran_out(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    """The client clock moves 60 s per read; the stage leaves the finder 30 min. The skim stops after its share,
    watching stops at the plan's end, and the moments already watched are returned (no StageTimeout)."""
    runner, _ = fake_runner()
    app = _serial(app_config)
    with watchdog.stage("rank", ceiling_s=COPY_RESERVE_S + 1800):
        result, run = _find(_client(ledger, app, StepClock(60.0)), tmp_path, runner, duration_s=4 * 3600.0)
    assert run.skim.out_of_time
    assert 0 < run.skim.chunks < 13
    assert result.candidates  # picks from what was watched in time
    assert any((w.dropped or "").startswith(WATCH_TIMEOUT) for w in run.watched)


def test_a_stage_timeout_inside_watching_drops_the_candidate_and_keeps_the_others(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    base, _ = fake_runner()
    seen: list[str] = []

    def runner(args: Sequence[str], *, timeout_s: float | None = None) -> tuple[int, str, str]:
        if "scale=-2:240,fps=1" not in args:  # a watch cut
            seen.append("watch")
            if len(seen) == 2:
                raise watchdog.StageTimeout("stage rank used its 75 min ceiling of active time")
        return base(args, timeout_s=timeout_s)

    app = _serial(app_config)
    result, run = _find(_client(ledger, app), tmp_path, runner)
    assert run.stopped
    assert run.stopped.startswith("time:")
    assert len(result.candidates) == 1
    assert sum(1 for w in run.watched if (w.dropped or "").startswith(WATCH_TIMEOUT)) == 1


def test_the_skim_runs_only_when_the_crowd_is_thin(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    runner, calls = fake_runner()
    many = [ViewerClip(f"c{i}", 200 + i * 300, 230 + i * 300, 100 + i, "crash") for i in range(6)]
    client = _client(ledger, app_config)
    result, run = find_moments(
        client=client, source_id=1, src=tmp_path / "vod.mp4", duration_s=3000.0, campaign=campaign_in(),
        profile=PROFILE, clips=many, scratch=tmp_path, runner=runner,
    )  # fmt: skip
    assert run.skim.chunks == 0
    assert not any("scale=-2:240,fps=1" in c for c in calls)
    assert "no skim (enough crowd candidates)" in result.detail_extra
    _, thin = _find(_client(ledger, app_config), tmp_path, fake_runner()[0])  # 2 viewer clips: fallback skim
    assert thin.skim.chunks == 3
