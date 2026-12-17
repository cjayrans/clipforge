"""finder-v3 through the nightly run: a campaign whose profile uses the crowd finder is ranked by Gemini watching
the video; the crowd and Gemini results are stored per candidate; no Gemini key fails the stage with an alert."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import CandidateRow, EventRow, SourceRow, session_scope
from clipforge.pipeline import PipelineDeps, run_once
from clipforge.rank.crowd.gemini_client import GeminiClient
from clipforge.schemas import SourceStatus
from tests.pipeline.test_moment_pipeline import groq_json
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.pipeline_fakes import GROQ_URL, SOURCE_URL
from tests.support.pipeline_fixtures import add_campaign


@pytest.fixture
def http() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(GROQ_URL).mock(return_value=httpx.Response(200, json=groq_json()))
        router.get(SOURCE_URL).mock(
            return_value=httpx.Response(
                200, content=b"\x00\x00\x00\x18ftypmp42 fake", headers={"content-type": "video/mp4"}
            )
        )
        router.route(host="api.upload-post.com").mock(return_value=httpx.Response(500))
        yield router


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    if body["model"] == "gemini-3.5-flash-lite":
        return {"moments": [{"start_s": 20, "end_s": 40, "what": "a car flips over a fence", "confidence": 0.9}]}
    return verdict(trigger_s=5, payoff_end_s=20, tight_start_s=5)


def test_crowd_finder_ranks_with_gemini_and_stores_its_verdict(
    pipe_settings: Settings,
    db: sessionmaker[Session],
    deps: PipelineDeps,
    http: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-Twitch source has no crowd evidence, so only the skim finds moments; under the v4 blend (crowd 0.7) they
    can never pass, so this storage test ranks with a 0.4/0.6 blend."""
    from clipforge import pipeline
    from clipforge.rank.profile import BlendRules, load_profile

    def old_blend(name: str) -> Any:
        return load_profile(name).model_copy(update={"blend": BlendRules(crowd=0.4, watched=0.6)})

    monkeypatch.setattr(pipeline, "load_profile", old_blend)
    sdk = FakeSDK(default=_answer)
    gemini = GeminiClient(None, ledger=db, app=pipe_settings.app, sdk=sdk, backoff_s=0, sleep=lambda _s: None)
    runner, cuts = fake_runner()
    add_campaign(db, pipe_settings, moment_profile="gta6-streamer")
    report = run_once(pipe_settings, deps=replace(deps, gemini=gemini, helix=None, crowd_runner=runner))
    assert report.candidates_created >= 1
    assert cuts, "Gemini watched cut windows of the source file"
    with session_scope(db) as s:
        row = s.scalars(select(CandidateRow)).first()
        assert row is not None
        assert row.found_by == "skim"
        assert row.weights_version == "gta6-streamer-v4"
        assert row.watched_score is not None
        assert row.crowd_score == 0.0
        assert row.gemini_json is not None
        assert row.gemini_json["what_happens"]
        ranked = s.scalars(select(EventRow).where(EventRow.entity == "source", EventRow.to_state == "ranked")).first()
        assert ranked is not None
        assert "finder crowd_video" in ranked.detail
        assert "not a Twitch VOD" in ranked.detail


def test_missing_gemini_key_fails_the_stage_and_alerts(
    pipe_settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, http: respx.MockRouter
) -> None:
    add_campaign(db, pipe_settings, moment_profile="gta6-streamer")
    run_once(pipe_settings, deps=replace(deps, helix=None))
    with session_scope(db) as s:
        src = s.scalars(select(SourceRow)).one()
        assert src.status is SourceStatus.TRANSCRIBED  # not ranked; retried next night once the key is set
        alerts = [e.detail for e in s.scalars(select(EventRow).where(EventRow.entity == "alert"))]
    assert any("GEMINI_API_KEY is not set" in a for a in alerts)
