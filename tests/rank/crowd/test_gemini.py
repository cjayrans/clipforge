"""The Gemini client's request shape, costs and caps, and the watch step (fake SDK; never the network)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import AppConfig, Settings
from clipforge.db import CostRow, make_session_factory
from clipforge.rank.crowd.crowd import CrowdCandidate
from clipforge.rank.crowd.gemini_client import (
    MISSING_KEY,
    GeminiClient,
    GeminiError,
    VideoInput,
    estimate_input_tokens,
)
from clipforge.rank.crowd.watch import parse_watch, score_verdict, watch_candidate, watch_schema
from clipforge.rank.profile import load_profile
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.factories import campaign_in

PROFILE = load_profile("gta6-streamer")


@pytest.fixture
def ledger(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def _client(sdk: FakeSDK, ledger: sessionmaker[Session], app: AppConfig) -> GeminiClient:
    return GeminiClient(None, ledger=ledger, app=app, sdk=sdk, backoff_s=0, sleep=lambda _s: None)


def test_missing_key_stops_with_a_message(settings: Settings, ledger: sessionmaker[Session]) -> None:
    with pytest.raises(GeminiError, match="GEMINI_API_KEY is not set"):
        GeminiClient.from_settings(settings, ledger)
    assert "paid" in MISSING_KEY
    assert "Nothing was sent" in MISSING_KEY


def test_request_shape(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    sdk = FakeSDK(default={"ok": True})
    client = _client(sdk, ledger, app_config)
    video = VideoInput(duration_s=90, data=b"mp4bytes")
    client.generate_json(
        "gemini-3.8-flash", video=video, system="sys", prompt="judge", schema={"type": "object"}, fps=1.0,
        resolution="medium",
    )  # fmt: skip
    body = sdk.interactions.calls[0]
    assert body["model"] == "gemini-3.8-flash"
    assert body["system_instruction"] == "sys"
    vid, text = body["input"]
    assert vid == {
        "type": "video",
        "mime_type": "video/mp4",
        "processing": {"type": "static", "fps": 1.0},
        "resolution": "medium",
        "data": base64.b64encode(b"mp4bytes").decode(),
    }
    assert text == {"type": "text", "text": "judge"}
    assert body["response_format"] == {"type": "text", "mime_type": "application/json", "schema": {"type": "object"}}
    assert body["generation_config"] == {
        "thinking_level": "low",
        "max_output_tokens": app_config.gemini.max_output_tokens,
    }
    assert body["store"] is False
    assert "temperature" not in str(body)


def test_usage_is_recorded_as_gemini_costs_with_thinking_as_output(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK(default={"ok": True})
    client = _client(sdk, ledger, app_config)
    with costs.for_source(9, "watch"):
        client.generate_json("gemini-3.8-flash", video=VideoInput(90, data=b"x"), system="s", prompt="p", schema={},
                             fps=1.0, resolution="low")  # fmt: skip
    with ledger() as s:
        rows = s.scalars(select(CostRow)).all()
    assert {(r.service, r.unit_kind, r.units, r.source_id) for r in rows} == {
        ("gemini", "input_tokens", 20_000, 9),
        ("gemini", "output_tokens", 700, 9),  # 400 output + 300 thinking
    }


def test_caps_are_checked_before_anything_is_sent(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    sdk = FakeSDK(default={"ok": True})
    client = _client(sdk, ledger, app_config)
    with ledger() as s, costs.for_source(9, "watch"):
        tokens = 1.99 / 0.75 * 1_000_000
        costs.record(s, app_config, "gemini", "gemini-3.8-flash", tokens, "input_tokens")
        s.commit()
    with costs.for_source(9, "watch"), pytest.raises(costs.GeminiCapReached):
        client.generate_json("gemini-3.8-flash", video=VideoInput(120, data=b"x"), system="s", prompt="p", schema={},
                             fps=1.0, resolution="medium")  # fmt: skip
    assert sdk.interactions.calls == []


def test_incomplete_and_non_json_answers_fail(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    sdk = FakeSDK(default={"ok": True})
    sdk.interactions.status = "incomplete"
    client = _client(sdk, ledger, app_config)
    with pytest.raises(GeminiError, match="incomplete"):
        client.generate_json("gemini-3.8-flash", video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={},
                             fps=1.0, resolution="low")  # fmt: skip


def test_transient_errors_are_retried(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    class Busy(Exception):
        status_code = 503

    sdk = FakeSDK([Busy(), {"ok": True}])
    client = _client(sdk, ledger, app_config)
    res = client.generate_json("gemini-3.8-flash", video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={},
                               fps=1.0, resolution="low")  # fmt: skip
    assert res.data == {"ok": True}
    assert len(sdk.interactions.calls) == 2


class APITimeoutError(Exception):
    """Named like the SDK's client-side timeout (google.genai._interactions_errors.APITimeoutError)."""


def test_a_call_still_failing_after_the_retries_is_a_gemini_error(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([APITimeoutError(), APITimeoutError(), APITimeoutError()])
    client = _client(sdk, ledger, app_config)
    with pytest.raises(GeminiError, match="after 3 attempt"):
        client.generate_json("gemini-3.8-flash", video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={},
                             fps=1.0, resolution="low")  # fmt: skip
    assert len(sdk.interactions.calls) == 3


def test_a_timed_out_watch_drops_only_that_candidate(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    # source-2 dry run (28 Nov): three client timeouts on one window escaped and ended the whole run. Now the judge's
    # timeouts send it to the fallback once; when that times out too, only this candidate is dropped.
    sdk = FakeSDK([APITimeoutError()] * 6 + [verdict()])
    client = _client(sdk, ledger, app_config)
    runner, _ = fake_runner()
    first = watch_candidate(client, CrowdCandidate(600, 620, score=50), src=tmp_path / "v.mp4", duration_s=7200,
                            campaign=campaign_in(), profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert first.dropped is not None
    assert first.dropped.startswith("gemini:")
    assert "timeout" in first.dropped
    assert first.fallback == "gemini-3.8-flash: timed out"
    assert [c["model"] for c in sdk.interactions.calls] == ["gemini-3.8-flash"] * 3 + ["gemini-3.6-flash"] * 3
    second = watch_candidate(client, CrowdCandidate(900, 920, score=50), src=tmp_path / "v.mp4", duration_s=7200,
                             campaign=campaign_in(), profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert second.dropped is None
    assert second.model == "gemini-3.8-flash"


def test_cap_stops_are_not_wrapped(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    sdk = FakeSDK([costs.GeminiCapReached("night", 3.9, 0.2, 4.0)])
    client = _client(sdk, ledger, app_config)
    with pytest.raises(costs.GeminiCapReached):
        client.generate_json("gemini-3.8-flash", video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={},
                             fps=1.0, resolution="low")  # fmt: skip


def test_estimate_uses_documented_token_rates() -> None:
    # 100 s at 1 fps, medium: 100 x 70 video + 100 x 25 audio + prompt
    est = estimate_input_tokens(100, fps=1.0, resolution="medium", prompt_chars=0)
    assert 9_500 <= est <= 9_600
    assert estimate_input_tokens(100, fps=1.0, resolution="high", prompt_chars=0) > 30_000


def test_schema_comes_from_the_profile() -> None:
    schema = watch_schema(PROFILE)
    props = schema["properties"]
    assert props["archetype"]["enum"] == PROFILE.archetype_ids
    assert set(props["scores"]["required"]) == set(PROFILE.rubric_ids)
    assert set(props["skip_flags"]["items"]["enum"]) == {r.id for r in PROFILE.skip_rules}
    assert set(props["review_flags"]["items"]["enum"]) == {r.id for r in PROFILE.review_flags}
    assert schema["additionalProperties"] is False


def test_verdict_gates() -> None:
    good = parse_watch(verdict(), PROFILE)
    assert good is not None
    score, _, reason = score_verdict(good, PROFILE)
    assert reason is None
    assert score is not None
    assert score > 70
    cutscene = parse_watch(verdict(skip_flags=["cutscene"]), PROFILE)
    assert cutscene is not None
    assert score_verdict(cutscene, PROFILE)[2] == "skip_rules: cutscene"
    no_payoff = parse_watch(verdict(has_payoff=False), PROFILE)
    assert no_payoff is not None
    assert "no visible payoff" in (score_verdict(no_payoff, PROFILE)[2] or "")
    confusing = parse_watch(verdict(stranger_gets_it_2s=False), PROFILE)
    assert confusing is not None
    c_score = score_verdict(confusing, PROFILE)[0]
    assert c_score == pytest.approx(score * PROFILE.watch.stranger_penalty, abs=0.2)
    assert parse_watch(verdict(scores={"hook": 11}), PROFILE) is None
    unknown = parse_watch(verdict(archetype="dance", skip_flags=["nope"]), PROFILE)
    assert unknown is not None
    assert unknown.archetype == "other"
    assert unknown.skip_flags == []


def test_watch_candidate_cuts_the_window_and_maps_times_to_the_vod(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([verdict(trigger_s=28, payoff_end_s=44)])
    client = _client(sdk, ledger, app_config)
    runner, calls = fake_runner()
    cand = CrowdCandidate(start_s=600, end_s=620, score=80)
    w = watch_candidate(client, cand, src=tmp_path / "vod.mp4", duration_s=7200, campaign=campaign_in(),
                        profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    args = calls[0]
    assert args[args.index("-ss") + 1] == "570.000"  # 30 s of context before
    assert args[args.index("-t") + 1] == "80.000"  # 20 s candidate + 30 s each side
    assert w.cut is not None
    assert (w.cut.start_s, w.cut.end_s) == (598.0, 615.5)
    assert w.watched_score is not None
    assert w.dropped is None
    prompt = sdk.interactions.calls[0]["input"][1]["text"]
    assert "around 30-50 s" in prompt  # the crowd mark, relative to the watched video


def test_big_windows_go_through_the_files_api_and_are_deleted(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([verdict()])
    client = _client(sdk, ledger, app_config)
    runner, _ = fake_runner(size=int(app_config.gemini.inline_max_mb * 1e6) + 10)
    watch_candidate(client, CrowdCandidate(600, 620, score=50), src=tmp_path / "v.mp4", duration_s=7200,
                    campaign=campaign_in(), profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert sdk.files.uploaded
    assert sdk.files.deleted == ["files/1"]
    assert "uri" in sdk.interactions.calls[0]["input"][0]


def test_campaign_max_clip_length_is_respected(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([verdict(trigger_s=30, payoff_end_s=60, tight_start_s=30)])
    client = _client(sdk, ledger, app_config)
    runner, _ = fake_runner()
    capped = campaign_in(max_clip_s=25)
    w = watch_candidate(client, CrowdCandidate(600, 630, score=50), src=tmp_path / "v.mp4", duration_s=7200,
                        campaign=capped, profile=PROFILE, scratch=tmp_path, runner=runner)  # fmt: skip
    assert w.cut is None
    assert (w.dropped or "").startswith("window:")
