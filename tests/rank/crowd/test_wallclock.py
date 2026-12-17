"""Strict wall-clock limits (2026-11-30: in the Tier 1 source-2 run one candidate took 456 s against a 360 s limit).
The SDK's HTTP timeout restarts with every chunk received and the window cut had no limit at all. Now every
Gemini call ends by its limit on the wall clock, the cut is killed at the candidate's deadline, and a reply that
arrives after we stopped waiting is still recorded as cost."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import AppConfig
from clipforge.db import CostRow, make_session_factory, session_scope
from clipforge.ingest import watchdog
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.crowd import CrowdCandidate, merge_crowd
from clipforge.rank.crowd.gemini_client import GeminiClient, GeminiError, VideoInput
from clipforge.rank.crowd.media import CutTimeout, cut
from clipforge.rank.crowd.watch import watch_candidate
from clipforge.rank.profile import load_profile
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.factories import campaign_in

PROFILE = load_profile("gta6-streamer")
JUDGE = "gemini-3.8-flash"


@pytest.fixture
def ledger(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def _app(app: AppConfig, **gemini: Any) -> AppConfig:
    return app.model_copy(update={"gemini": app.gemini.model_copy(update=gemini)})


def _gemini_rows(ledger: sessionmaker[Session]) -> int:
    with session_scope(ledger) as s:
        return int(s.scalar(select(func.count()).select_from(CostRow).where(CostRow.service == "gemini")) or 0)


def _cand() -> CrowdCandidate:
    return merge_crowd([ViewerClip("c", 600.0, 630.0, 80)], [], PROFILE.crowd, duration_s=3000.0)[0]


def test_a_call_that_keeps_running_ends_on_the_wall_clock_and_its_late_reply_is_recorded(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    release = threading.Event()

    def slow(_body: dict[str, Any]) -> dict[str, Any]:
        release.wait(10)  # a reply trickling in: the SDK's per-read timeout never fires
        return {"ok": True}

    app = _app(app_config, call_limit_s=1.5)
    client = GeminiClient(None, ledger=ledger, app=app, sdk=FakeSDK(default=slow), max_attempts=1)
    t0 = time.monotonic()
    with pytest.raises(GeminiError, match="timeout"):
        client.generate_json(JUDGE, video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={}, fps=1.0,
                             resolution="low")  # fmt: skip
    assert time.monotonic() - t0 < 3.0
    assert client._inflight_usd > 0  # still counted by the caps: it may yet be billed
    assert _gemini_rows(ledger) == 0
    release.set()
    for _ in range(100):
        if client._inflight_usd == 0 and _gemini_rows(ledger) == 2:
            break
        time.sleep(0.05)
    assert _gemini_rows(ledger) == 2  # input + output of the late reply
    assert client._inflight_usd == pytest.approx(0.0)


def test_an_upload_that_finishes_late_is_deleted(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    release = threading.Event()
    sdk = FakeSDK()
    real_upload = sdk.files.upload

    def slow_upload(**kw: Any) -> Any:
        release.wait(10)
        return real_upload(**kw)

    sdk.files.upload = slow_upload  # type: ignore[method-assign]
    client = GeminiClient(None, ledger=ledger, app=_app(app_config, call_limit_s=1.5), sdk=sdk, max_attempts=1)
    with pytest.raises(GeminiError, match="timeout"):
        client.upload(Path("/tmp/w.mp4"), 60.0)
    release.set()
    for _ in range(100):
        if sdk.files.deleted:
            break
        time.sleep(0.05)
    assert sdk.files.deleted == ["files/1"]


def test_run_watched_kills_a_command_at_its_wall_clock_limit() -> None:
    t0 = time.monotonic()
    with pytest.raises(watchdog.StepDeadline):
        watchdog.run_watched([sys.executable, "-c", "import time; time.sleep(30)"], timeout_s=0.5, poll_s=0.1)
    assert time.monotonic() - t0 < 3.0


def test_a_cut_past_its_limit_is_a_cut_timeout(tmp_path: Path) -> None:
    def runner(_args: Any, *, timeout_s: float | None = None) -> tuple[int, str, str]:
        assert timeout_s == 5.0
        raise watchdog.StepDeadline("ffmpeg killed: its 5s limit passed")

    with pytest.raises(CutTimeout, match="timeout"):
        cut(tmp_path / "v.mp4", 0, 10, tmp_path / "w.mp4", height=480, runner=runner, timeout_s=5.0)


def test_the_cut_gets_what_is_left_of_the_candidate_deadline_and_a_slow_cut_is_a_watch_timeout(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    seen: list[float | None] = []

    def runner(_args: Any, *, timeout_s: float | None = None) -> tuple[int, str, str]:
        seen.append(timeout_s)
        raise watchdog.StepDeadline("ffmpeg killed")

    sdk = FakeSDK(default=verdict())
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=sdk)
    deadline = client.clock() + 200.0
    w = watch_candidate(client, _cand(), src=tmp_path / "v.mp4", duration_s=3000.0, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner, deadline=deadline)  # fmt: skip
    assert seen
    assert seen[0] is not None
    assert 195.0 < seen[0] <= 200.0
    assert (w.dropped or "").startswith("watch_timeout: timeout: cutting")
    assert sdk.interactions.calls == []


def test_no_cut_starts_when_the_candidate_has_no_time_left(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    runner, cuts = fake_runner()
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=FakeSDK(default=verdict()))
    w = watch_candidate(client, _cand(), src=tmp_path / "v.mp4", duration_s=3000.0, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner, deadline=client.clock() + 0.5)  # fmt: skip
    assert cuts == []
    assert (w.dropped or "").startswith("watch_timeout: no time left")


def test_a_whole_candidate_ends_by_its_limit_on_the_wall_clock(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    """Cut, then a call that never answers: the candidate ends within its limit, not the SDK's."""
    release = threading.Event()

    def slow(_body: dict[str, Any]) -> dict[str, Any]:
        release.wait(10)
        return verdict()

    runner, _ = fake_runner()
    app = _app(app_config, call_limit_s=600.0, fallback_model=None)
    client = GeminiClient(None, ledger=ledger, app=app, sdk=FakeSDK(default=slow), max_attempts=1)
    t0 = time.monotonic()
    w = watch_candidate(client, _cand(), src=tmp_path / "v.mp4", duration_s=3000.0, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner, deadline=client.clock() + 2.0)  # fmt: skip
    release.set()
    assert time.monotonic() - t0 < 3.5
    assert w.wall_s < 3.0
    assert (w.dropped or "").startswith("watch_timeout")


# --- 2026-12-16: the cut must hold the moment the crowd marked ---------------------------------------------------


def test_a_cut_away_from_the_crowd_mark_is_dropped(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    """The window is 570-660 s (mark 600-630 s plus 30 s context). Gemini picks 0-20 s of it (570-591.5 s on the
    VOD): something else in the context, not what chat or viewers reacted to."""
    runner, _ = fake_runner()
    sdk = FakeSDK(default=verdict(trigger_s=0.0, payoff_end_s=20.0, tight_start_s=0.0))
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=sdk)
    w = watch_candidate(client, _cand(), src=tmp_path / "v.mp4", duration_s=3000.0, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert (w.dropped or "").startswith("window: cut misses the crowd moment")
    assert w.watched_score is None


def test_a_cut_on_the_crowd_mark_is_kept_and_skim_moments_have_no_mark(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    runner, _ = fake_runner()
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=FakeSDK(default=verdict()))
    w = watch_candidate(client, _cand(), src=tmp_path / "v.mp4", duration_s=3000.0, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert w.dropped is None
    assert w.cut is not None
    off = FakeSDK(default=verdict(trigger_s=0.0, payoff_end_s=20.0, tight_start_s=0.0))
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=off)
    skim = CrowdCandidate(600.0, 630.0, origin="skim", skim_note="quiet glitch")
    w = watch_candidate(client, skim, src=tmp_path / "v.mp4", duration_s=3000.0, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert w.dropped is None
