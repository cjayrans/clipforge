"""moments-v2 nightly run: every source is ranked before anything renders, the best candidates across sources render,
copy is written only for those, stale candidates expire, the per-source cap stops one source only."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import Settings
from clipforge.db import CandidateRow, ClipRow, EventRow, SourceRow, session_scope
from clipforge.pipeline import CANDIDATE_TTL, PipelineDeps, run_once
from clipforge.schemas import ClipState, SourceStatus
from tests.pipeline.test_moment_pipeline import good_signals, groq_json
from tests.rank.anthropic_mock import FakeAnthropic, json_text
from tests.rank.moment_fakes import moment_tools
from tests.support.pipeline_fakes import GROQ_URL, SOURCE_URL, copy_payload
from tests.support.pipeline_fixtures import NIGHT, add_campaign
from tests.support.profiles import transcript_finder

SECOND_URL = "https://cdn.example.com/gta6/ep2.mp4"


@pytest.fixture(autouse=True)
def _moments_v2_transcript_ranker(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover the moments-v2 transcript ranker (finder: transcript)."""
    transcript_finder(monkeypatch)


def two_sources_http() -> respx.MockRouter:
    router = respx.mock(assert_all_called=False)
    router.post(GROQ_URL).mock(return_value=httpx.Response(200, json=groq_json()))
    body = b"\x00\x00\x00\x18ftypmp42 fake"
    for url in (SOURCE_URL, SECOND_URL):
        router.get(url).mock(return_value=httpx.Response(200, content=body, headers={"content-type": "video/mp4"}))
    router.route(host="api.upload-post.com").mock(return_value=httpx.Response(500))
    return router


def scored(anthropic: FakeAnthropic, best_source: int) -> None:
    def per(cid: str, s: float, e: float, beat: float) -> dict[str, Any]:
        top = cid.startswith(f"{best_source}:")
        return dict.fromkeys(("hook", "arc", "arousal", "sendability", "clarity", "density"), 10 if top else 6)

    anthropic.default = moment_tools(per_candidate=per, other=lambda body: json_text(copy_payload("A hook")))


def test_sources_compete_and_copy_is_only_for_rendered_clips(
    pipe_settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    with two_sources_http():
        add_campaign(db, pipe_settings, moment_profile="gta6-streamer", name="First")
        _, second = add_campaign(db, pipe_settings, moment_profile="gta6-streamer", name="Second", url=SECOND_URL)
        scored(anthropic, best_source=second)
        report = run_once(pipe_settings, deps=replace(deps, moment_signals=good_signals()))  # no frames: no vision
    assert report.ranked == 2  # the first source did not fill the night on its own
    assert report.copy_written == report.rendered > 0
    sonnet = [r for r in anthropic.requests if not r.get("tools")]
    assert len(sonnet) == report.copy_written
    with session_scope(db) as s:
        first_clip = s.scalars(select(ClipRow).order_by(ClipRow.id)).first()
        cand = s.get(CandidateRow, first_clip.candidate_id)
        assert cand.source_id == second  # the best candidate overall rendered first
        ranked = [e.id for e in s.scalars(select(EventRow).where(EventRow.entity == "source",
                                                                 EventRow.to_state == "ranked"))]  # fmt: skip
        first_render = s.scalars(select(EventRow).where(EventRow.entity == "clip").order_by(EventRow.id)).first()
        assert max(ranked) < first_render.id  # Phase A (rank all) before Phase B (render)
        unrendered = s.scalars(select(CandidateRow).where(CandidateRow.state == ClipState.CANDIDATE)).all()
        assert all(c.hook is None for c in unrendered)  # no Sonnet spend on candidates nobody reviews
    assert any("source" in line and "spend $" in line for line in report.source_stats)


def test_candidates_expire_three_days_after_ranking(
    pipe_settings: Settings,
    db: sessionmaker[Session],
    deps: PipelineDeps,
    anthropic: FakeAnthropic,
    clock: Any,
) -> None:
    with two_sources_http():
        add_campaign(db, pipe_settings, moment_profile="gta6-streamer")
        anthropic.default = moment_tools(other=lambda body: json_text(copy_payload("A hook")))
        run_once(pipe_settings, deps=replace(deps, moment_signals=good_signals()))
    with session_scope(db) as s:
        cand = CandidateRow(
            source_id=s.scalars(select(SourceRow)).first().id, start_s=1, end_s=20, score=50, standalone=True,
            brief_ok=True, reasons="old", prompt_version="x", created_at=NIGHT - CANDIDATE_TTL - timedelta(hours=1),
        )  # fmt: skip
        s.add(cand)
        s.flush()
        old_id = cand.id
    clock.now = NIGHT + timedelta(minutes=5)
    report = run_once(pipe_settings, deps=replace(deps, moment_signals=good_signals()))
    assert report.expired_stale >= 1
    with session_scope(db) as s:
        assert s.get(CandidateRow, old_id).state is ClipState.EXPIRED


def test_per_source_cap_fails_that_source_and_the_run_goes_on(
    pipe_settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    with two_sources_http():
        _, first = add_campaign(db, pipe_settings, moment_profile="gta6-streamer", name="First")
        _, second = add_campaign(db, pipe_settings, moment_profile="gta6-streamer", name="Second", url=SECOND_URL)
        # the first source already cost its whole cap (e.g. a retried night)
        with session_scope(db) as s, costs.for_source(first, "transcribe"):
            costs.record(s, pipe_settings.app, "groq", "whisper-large-v3-turbo", 3600 * 80, "audio_seconds")  # $3.20
        anthropic.default = moment_tools(other=lambda body: json_text(copy_payload("A hook")))
        report = run_once(pipe_settings, deps=replace(deps, moment_signals=good_signals()))
    assert report.paused is None
    with session_scope(db) as s:
        a, b = s.get(SourceRow, first), s.get(SourceRow, second)
        assert a.status is SourceStatus.FAILED
        assert a.fail_reason == "source_spend_cap"
        assert b.status is SourceStatus.RANKED
        alert = s.scalars(select(EventRow).where(EventRow.to_state == "source_spend_cap")).one()
        assert "per_source_cap_usd" in alert.detail
        tagged = s.scalars(select(costs.CostRow).where(costs.CostRow.source_id == second)).all()
        assert {r.stage for r in tagged} >= {"transcribe", "content", "score"}


def test_per_source_cap_at_copy_time_skips_the_candidate_not_the_source(
    pipe_settings: Settings,
    db: sessionmaker[Session],
    deps: PipelineDeps,
    anthropic: FakeAnthropic,
    monkeypatch: Any,
) -> None:
    from clipforge.pipeline import Pipeline

    original = Pipeline._write_copy

    def spend_then_copy(self, cand_id, inputs):  # the source reached its cap between ranking and copy
        with session_scope(self.factory) as s, costs.for_source(inputs.source_id, "other"):
            costs.record(s, self.app, "groq", "whisper-large-v3-turbo", 3600 * 80, "audio_seconds")  # $3.20
        return original(self, cand_id, inputs)

    monkeypatch.setattr(Pipeline, "_write_copy", spend_then_copy)
    with two_sources_http():
        _, source_id = add_campaign(db, pipe_settings, moment_profile="gta6-streamer")
        anthropic.default = moment_tools(other=lambda body: json_text(copy_payload("A hook")))
        report = run_once(pipe_settings, deps=replace(deps, moment_signals=good_signals()))
    assert report.rendered == 0
    assert report.paused is None
    assert not [r for r in anthropic.requests if not r.get("tools")]  # no Sonnet call
    with session_scope(db) as s:
        assert s.get(SourceRow, source_id).status is SourceStatus.RANKED  # not failed
        cands = s.scalars(select(CandidateRow)).all()
        assert cands
        assert all(c.state is ClipState.CANDIDATE for c in cands)  # skipped; they expire after 3 days
        alerts = s.scalars(select(EventRow).where(EventRow.to_state == "source_spend_cap")).all()
        assert len(alerts) == 1  # one alert per source per run


def test_a_stage_timeout_fails_the_source_and_the_night_goes_on(
    pipe_settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    from clipforge.ingest import watchdog

    class StuckTranscriber:
        provider, model = "groq", "whisper-large-v3-turbo"
        calls = 0

        def transcribe_chunk(self, path, duration_s):
            StuckTranscriber.calls += 1
            raise watchdog.StageTimeout("stage transcribe used its 15 min ceiling of active time")

    with two_sources_http():
        _, first = add_campaign(db, pipe_settings, moment_profile="gta6-streamer", name="First")
        _, second = add_campaign(db, pipe_settings, moment_profile="gta6-streamer", name="Second", url=SECOND_URL)
        anthropic.default = moment_tools(other=lambda body: json_text(copy_payload("A hook")))
        report = run_once(
            pipe_settings, deps=replace(deps, moment_signals=good_signals(), transcriber=StuckTranscriber())
        )
    assert report.sources_seen == 2  # the second source was still tried
    with session_scope(db) as s:
        for sid in (first, second):
            src = s.get(SourceRow, sid)
            assert src.status is SourceStatus.FAILED
            assert src.fail_reason == "stage_timeout"
        alerts = s.scalars(select(EventRow).where(EventRow.to_state == "pipeline_stage_failed")).all()
        assert len(alerts) == 2
        assert all("cf source retry" in a.detail for a in alerts)


def test_out_of_credit_at_copy_time_ends_the_night_with_one_alert(
    pipe_settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    """2026-12-11/12: the Anthropic account was out of credit; each candidate failed with its own alert (24 a night,
    "26 things went wrong"). Now the first refusal ends the night: one plain alert, no pause, candidates kept."""
    from tests.rank.anthropic_mock import error

    no_credit = "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing."
    with two_sources_http():
        _, source_id = add_campaign(db, pipe_settings, moment_profile="gta6-streamer")
        anthropic.default = moment_tools(other=lambda body: error(400, "invalid_request_error", no_credit))
        report = run_once(pipe_settings, deps=replace(deps, moment_signals=good_signals()))
    assert report.rendered == 0
    assert report.paused is None
    assert report.no_credit
    assert len([r for r in anthropic.requests if not r.get("tools")]) == 1  # one Sonnet call, then none
    with session_scope(db) as s:
        kinds = [e.to_state for e in s.scalars(select(EventRow).where(EventRow.entity == "alert"))]
        assert kinds.count("anthropic_no_credit") == 1
        assert "pipeline_stage_failed" not in kinds
        assert "pipeline_empty" not in kinds
        assert costs.is_paused(s) is None
        cands = s.scalars(select(CandidateRow)).all()
        assert len(cands) > 1
        assert all(c.state is ClipState.CANDIDATE for c in cands)  # tried again the next night
