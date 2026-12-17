"""The crowd finder end to end with a fake Gemini: crowd + skim candidates, watched, blended, distinct top N."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import AppConfig
from clipforge.db import make_session_factory
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.finder import blend, find_moments
from clipforge.rank.crowd.gemini_client import GeminiClient
from clipforge.rank.crowd.spikes import ChatMessage
from clipforge.rank.profile import BlendRules, load_profile
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.factories import campaign_in

PROFILE = load_profile("gta6-streamer")


@pytest.fixture
def ledger(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    """Skim calls get one quiet proposal; watch calls a verdict whose quality follows the crowd mark."""
    text = body["input"][1]["text"]
    if body["model"] == "gemini-3.5-flash-lite":
        return {"moments": [{"start_s": 300, "end_s": 320, "what": "car glitches into the sky", "confidence": 0.8}]}
    good = "viewer clip" in text or "skim:" in text
    return verdict(scores=dict.fromkeys(PROFILE.rubric_ids, 8 if good else 5))


def _run(ledger: sessionmaker[Session], app: AppConfig, tmp: Path, **kw: Any) -> Any:
    sdk = FakeSDK(default=_answer)
    client = GeminiClient(None, ledger=ledger, app=app, sdk=sdk, backoff_s=0, sleep=lambda _s: None)
    runner, _ = fake_runner()
    args: dict[str, Any] = {
        "client": client, "source_id": 1, "src": tmp / "vod.mp4", "duration_s": 3000.0, "campaign": campaign_in(),
        "profile": PROFILE, "clips": [ViewerClip("c1", 1000, 1030, 900, "big crash"), ViewerClip("c2", 2000, 2030, 20)],
        "scratch": tmp, "runner": runner,
    }  # fmt: skip
    args.update(kw)
    result, run = find_moments(**args)
    return result, run, sdk


OLD_BLEND = PROFILE.model_copy(update={"blend": BlendRules(crowd=0.4, watched=0.6)})


def test_crowd_and_skim_candidates_are_watched_blended_and_ranked(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    """Mechanics (watch, blend, distinct top N) under the old 0.4/0.6 blend; a skim moment is scored on Gemini alone."""
    result, run, sdk = _run(ledger, app_config, tmp_path, profile=OLD_BLEND)
    found = [c.moment.found_by for c in result.candidates if c.moment]
    assert "crowd_clips" in found
    assert "skim" in found
    top = result.candidates[0]
    assert top.moment is not None
    assert top.moment.crowd_score == 100.0
    assert top.moment.watched_score is not None
    assert top.score == round(blend(top.moment.crowd_score, top.moment.watched_score, OLD_BLEND))
    assert top.moment.weights_version == "gta6-streamer-v4"
    assert top.prompt_version == "watch_moment@1+skim_moments@1"
    assert "viewer clip 900 views" in top.moment.crowd_evidence
    assert top.moment.gemini
    assert top.moment.gemini["what_happens"]
    skim = next(c for c in result.candidates if c.moment and c.moment.found_by == "skim")
    assert skim.moment is not None
    assert skim.moment.crowd_score == 0.0
    assert skim.moment.watched_score is not None
    assert skim.score == round(skim.moment.watched_score)  # no crowd data: Gemini alone
    assert "finder crowd_video" in result.detail_extra
    models = [c["model"] for c in sdk.interactions.calls]
    assert models.count("gemini-3.5-flash-lite") == run.skim.chunks == 3  # 3000 s in 20-min chunks


def test_a_moment_without_crowd_evidence_is_judged_on_gemini_alone(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    """2026-12-17 (Carson): no or too little crowd data, so the skim ran: its moments are judged on Gemini alone
    against the same bar (75), not blended with a crowd score of 0."""
    app = app_config.model_copy(update={"gemini": app_config.gemini.model_copy(update={"min_score": 75})})
    result, run, _ = _run(ledger, app, tmp_path)
    skim = next(c for c in result.candidates if c.moment and c.moment.found_by == "skim")
    assert skim.moment is not None
    assert skim.moment.watched_score is not None
    assert skim.score == round(skim.moment.watched_score) >= 75
    assert blend(0.0, 70.0, PROFILE, origin="skim") == 70.0  # under 75: dropped
    assert blend(0.0, 80.0, PROFILE) == 32.0  # a crowd moment still blends (0.6 / 0.4)
    assert blend(100.0, 70.0, PROFILE) == 88.0


def test_transcript_never_finds_or_gates_a_moment(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    """No crowd evidence, skim off: nothing is found, however much transcript there is."""
    profile = PROFILE.model_copy(update={"watch": PROFILE.watch.model_copy(update={"skim_max_candidates": 0})})
    from clipforge.schemas import Word

    words = [Word(text="OH MY GOD", start_s=t, end_s=t + 1) for t in range(0, 3000, 5)]
    result, run, sdk = _run(ledger, app_config, tmp_path, clips=[], profile=profile, words=words)
    assert result.candidates == []
    assert sdk.interactions.calls == []


def test_chat_spikes_find_moments_without_viewer_clips(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    chat = [ChatMessage(t_s=t + k, user=f"u{(t + k) % 30}", text="hi") for t in range(0, 3000, 10) for k in range(3)]
    chat += [ChatMessage(t_s=1500 + i * 0.2, user=f"b{i}", text="KEKW") for i in range(40)]
    profile = PROFILE.model_copy(update={"watch": PROFILE.watch.model_copy(update={"skim_max_candidates": 0})})
    result, run, _ = _run(ledger, app_config, tmp_path, clips=[], chat=chat, profile=profile)
    assert run.spikes
    assert run.crowd[0].found_by == "chat"
    assert result.candidates
    assert result.candidates[0].moment
    assert result.candidates[0].moment.found_by == "chat"
    assert result.candidates[0].start_s < 1500  # chat lags: the moment is before the spike


def test_used_footage_is_excluded(tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    result, run, _ = _run(ledger, app_config, tmp_path, exclude=[(990.0, 1040.0)])
    assert run.excluded_used >= 1
    assert all(not (c.start_s < 1040 and c.end_s > 990) for c in result.candidates)


def test_gemini_cap_stops_watching_and_keeps_what_was_judged(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    calls = {"n": 0}

    def answer(body: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] > 1:  # the second watch passes the cap: simulate by spending it
            raise costs.GeminiCapReached("vod", 2.0, 0.1, 2.0)
        return verdict()

    sdk = FakeSDK(default=answer)
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=sdk, backoff_s=0, sleep=lambda _s: None)
    runner, _ = fake_runner()
    profile = PROFILE.model_copy(update={"watch": PROFILE.watch.model_copy(update={"skim_max_candidates": 0})})
    result, run = find_moments(
        client=client, source_id=1, src=tmp_path / "v.mp4", duration_s=3000, campaign=campaign_in(), profile=profile,
        clips=[ViewerClip("a", 100, 130, 50), ViewerClip("b", 900, 930, 40)], scratch=tmp_path, runner=runner,
    )  # fmt: skip
    assert run.stopped
    assert "vod cap" in run.stopped
    assert len(result.candidates) == 1


def test_min_score_gate_runs_on_the_blend(tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    """Watched 10/100 everywhere: the 1,000-view moment survives on its crowd score (0.6 x 100 + 0.4 x 10 = 64), the
    1-view one does not (crowd (1/1000) ** 0.5 = 3: 0.6 x 3 + 0.4 x 10 = 6 < 40)."""
    sdk = FakeSDK(default=verdict(scores=dict.fromkeys(PROFILE.rubric_ids, 1)))
    client = GeminiClient(None, ledger=ledger, app=app_config, sdk=sdk, backoff_s=0, sleep=lambda _s: None)
    runner, _ = fake_runner()
    profile = PROFILE.model_copy(update={"watch": PROFILE.watch.model_copy(update={"skim_max_candidates": 0})})
    result, run = find_moments(
        client=client, source_id=1, src=tmp_path / "v.mp4", duration_s=3000, campaign=campaign_in(), profile=profile,
        clips=[ViewerClip("big", 100, 130, 1000), ViewerClip("tiny", 900, 930, 1)], scratch=tmp_path, runner=runner,
    )  # fmt: skip
    assert [c.score for c in result.candidates] == [64]
    tiny = next(w for w in run.watched if w.candidate.start_s == 900)
    assert tiny.dropped == "min_score: 6 < 40"


def test_config_min_score_raises_the_bar_never_lowers_it() -> None:
    from clipforge.rank.crowd.finder import min_score

    assert min_score(0, 40) == 40  # default: the profile's bar
    assert min_score(75, 40) == 75  # Carson's higher bar wins
    assert min_score(30, 40) == 40  # config can never lower the profile's bar
