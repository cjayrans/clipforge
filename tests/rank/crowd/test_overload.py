"""Gemini under overload (2026-11-30): the source-2 dry run hung 30 hours on a server Retry-After inside the SDK's
own retries. Our retries only, hard limits per call / candidate / watch stage, a fallback judge (never Flash-Lite),
parallel watching that keeps cost attribution and the caps."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import AppConfig, GeminiConfig
from clipforge.db import CostRow, make_session_factory, session_scope
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.crowd import CrowdCandidate
from clipforge.rank.crowd.finder import find_moments
from clipforge.rank.crowd.gemini_client import GeminiClient, GeminiError, VideoInput, retry_after_s
from clipforge.rank.crowd.watch import watch_candidate
from clipforge.rank.profile import load_profile
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.factories import campaign_in

PROFILE = load_profile("gta6-streamer")
JUDGE, FALLBACK, SKIM = "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"


@pytest.fixture
def ledger(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


class Clock:
    """Fake monotonic clock; `sleep` advances it."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


class Overloaded(Exception):
    """Shaped like the SDK's InternalServerError for a 503 "high demand" reply."""

    status_code = 503

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("gemini-3.8-flash is currently experiencing high demand")
        self.response = SimpleNamespace(headers={"retry-after": str(retry_after)} if retry_after is not None else {})


class APITimeoutError(Exception):
    """Named like the SDK's client-side timeout."""


def _app(app: AppConfig, **gemini: Any) -> AppConfig:
    return app.model_copy(update={"gemini": app.gemini.model_copy(update=gemini)})


def _client(sdk: FakeSDK, ledger: sessionmaker[Session], app: AppConfig, clock: Clock | None = None) -> GeminiClient:
    clock = clock or Clock()
    return GeminiClient(None, ledger=ledger, app=app, sdk=sdk, backoff_s=2.0, sleep=clock.sleep, clock=clock)


def _gen(client: GeminiClient, model: str = JUDGE, **kw: Any) -> Any:
    return client.generate_json(model, video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={}, fps=1.0,
                                resolution="low", **kw)  # fmt: skip


def _watch(client: GeminiClient, tmp: Path, start: float = 600, **kw: Any) -> Any:
    runner, _ = fake_runner()
    return watch_candidate(client, CrowdCandidate(start, start + 20, score=50), src=tmp / "v.mp4", duration_s=7200,
                           campaign=campaign_in(), profile=PROFILE, scratch=tmp, runner=runner, **kw)  # fmt: skip


# -- 1. SDK retries off; our retries, capped waits, hard per-call limit ------------------------------------------


def test_the_sdk_is_built_without_its_own_retries(
    monkeypatch: pytest.MonkeyPatch, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    from google import genai

    seen: dict[str, Any] = {}
    monkeypatch.setattr(genai, "Client", lambda **kw: seen.update(kw) or SimpleNamespace())
    GeminiClient("k", ledger=ledger, app=app_config)
    opts = seen["http_options"]
    assert opts.retry_options.attempts == 1  # google-genai: "0 and 1 both mean no retries"
    assert opts.timeout == 120_000


def test_each_attempt_gets_the_time_left_and_the_call_ends_by_its_limit(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    clock = Clock()

    def slow(body: dict[str, Any]) -> dict[str, Any]:
        clock.t += body["timeout"]  # the attempt uses all the time it was given
        raise APITimeoutError()

    sdk = FakeSDK(default=slow)
    client = _client(sdk, ledger, app_config, clock)
    start = clock.t
    with pytest.raises(GeminiError, match="timeout"):
        _gen(client)
    assert sdk.interactions.calls[0]["timeout"] == 120.0
    assert clock.t - start <= 120.0  # waits included: never past the hard limit


def test_a_server_retry_after_over_60s_is_never_honoured(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    clock = Clock()
    sdk = FakeSDK([Overloaded(retry_after=3600), {"ok": True}])
    client = _client(sdk, ledger, app_config, clock)
    with pytest.raises(GeminiError, match="server asked to wait 3600s"):
        _gen(client)
    assert clock.slept == []
    assert len(sdk.interactions.calls) == 1


def test_a_short_retry_after_is_honoured_and_backoff_is_capped(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    clock = Clock()
    sdk = FakeSDK([Overloaded(retry_after=7), {"ok": True}])
    assert _gen(_client(sdk, ledger, app_config, clock)).data == {"ok": True}
    assert clock.slept == [7.0]

    clock2 = Clock()
    busy = type("Busy", (Exception,), {"status_code": 500})
    app = _app(app_config, backoff_max_s=3.0)
    sdk2 = FakeSDK([busy(), busy(), {"ok": True}])
    assert _gen(_client(sdk2, ledger, app, clock2)).data == {"ok": True}
    assert clock2.slept == [2.0, 3.0]  # 2 s, then 4 s capped at 3 s
    assert len(sdk2.interactions.calls) == 3  # at most 3 attempts


def test_retry_after_parsing() -> None:
    assert retry_after_s(Overloaded(retry_after=12)) == 12.0
    ms = SimpleNamespace(response=SimpleNamespace(headers={"retry-after-ms": "1500"}))
    assert retry_after_s(ms) == 1.5  # type: ignore[arg-type]
    date = SimpleNamespace(response=SimpleNamespace(headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}))
    assert retry_after_s(date) is None  # type: ignore[arg-type]
    assert retry_after_s(ValueError()) is None


def test_a_candidate_never_runs_past_its_limit(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    clock = Clock()

    def slow(body: dict[str, Any]) -> dict[str, Any]:
        clock.t += body["timeout"]
        raise APITimeoutError()

    sdk = FakeSDK(default=slow)
    client = _client(sdk, ledger, app_config, clock)
    start = clock.t
    w = _watch(client, tmp_path)
    assert clock.t - start <= 360.0  # judge (120 s) + fallback (120 s), inside the 6-minute candidate limit
    assert w.dropped is not None
    assert w.dropped.startswith(("gemini:", "watch_timeout:"))
    assert "timeout" in w.dropped

    clock.t = 5000.0
    w2 = _watch(client, tmp_path, deadline=5000.0 + 100)  # less than a call limit left: the call is cut to fit
    assert clock.t <= 5100.0
    assert w2.dropped is not None
    assert w2.dropped.startswith("watch_timeout:")


# -- 3. fallback judge ----------------------------------------------------------------------------------------


def test_two_overloaded_replies_send_the_candidate_to_the_fallback_model(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([Overloaded(), Overloaded(), verdict()])
    w = _watch(_client(sdk, ledger, app_config), tmp_path)
    assert [c["model"] for c in sdk.interactions.calls] == [JUDGE, JUDGE, FALLBACK]
    assert w.dropped is None
    assert w.model == FALLBACK
    assert w.fallback == f"{JUDGE}: 2 overloaded replies"
    rec = w.gemini_record()
    assert rec["judge_model"] == FALLBACK
    assert rec["overloads"] == 2


def test_one_overload_then_success_stays_on_the_judge(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([Overloaded(), verdict()])
    w = _watch(_client(sdk, ledger, app_config), tmp_path)
    assert w.model == JUDGE
    assert w.fallback is None


def test_a_quota_429_or_bad_request_does_not_fall_back(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    bad = type("BadRequestError", (Exception,), {"status_code": 400})
    sdk = FakeSDK([bad()])
    w = _watch(_client(sdk, ledger, app_config), tmp_path)
    assert [c["model"] for c in sdk.interactions.calls] == [JUDGE]
    assert w.dropped is not None
    assert w.dropped.startswith("gemini:")


def test_no_priced_fallback_means_no_fallback(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    prices = {k: v for k, v in app_config.prices.items() if k != FALLBACK}
    app = app_config.model_copy(update={"prices": prices})
    sdk = FakeSDK([Overloaded(), Overloaded(), Overloaded()])
    w = _watch(_client(sdk, ledger, app), tmp_path)
    assert {c["model"] for c in sdk.interactions.calls} == {JUDGE}
    assert w.dropped is not None


@pytest.mark.parametrize("field", ["judge_model", "fallback_model"])
def test_flash_lite_never_judges(field: str) -> None:
    with pytest.raises(ValidationError, match="only skim"):
        GeminiConfig(**{field: "gemini-3.5-flash-lite"})
    with pytest.raises(ValidationError, match="must differ"):
        GeminiConfig(judge_model=JUDGE, fallback_model=JUDGE)


def test_the_fallback_counts_against_the_per_vod_cap(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    with session_scope(ledger) as s:  # this VOD has nearly used its $2
        s.add(CostRow(service="gemini", model=JUDGE, units=1, unit_kind="input_tokens", usd=1.999, source_id=7))
    sdk = FakeSDK([Overloaded(), Overloaded(), verdict()])
    with costs.for_source(7, "watch"), pytest.raises(costs.GeminiCapReached):
        _watch(_client(sdk, ledger, app_config), tmp_path)
    assert sdk.interactions.calls == []


# -- 2 + 4. parallel watching, attribution, in-flight cap, stage limit -----------------------------------------


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    if body["model"] == SKIM:
        return {"moments": []}
    return verdict()


def _clips(n: int) -> list[ViewerClip]:
    return [ViewerClip(f"c{i}", 200.0 * i + 100, 200.0 * i + 130, 50 + i) for i in range(n)]


def test_watch_calls_run_in_parallel_up_to_the_limit_and_keep_their_source(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    lock = threading.Lock()
    active = {"now": 0, "max": 0}

    def answer(body: dict[str, Any]) -> dict[str, Any]:
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.05)
        with lock:
            active["now"] -= 1
        return _answer(body)

    app = _app(app_config, watch_parallel=3, skim_enabled=False)
    sdk = FakeSDK(default=answer)
    client = GeminiClient(None, ledger=ledger, app=app, sdk=sdk, backoff_s=0, sleep=lambda _s: None)
    runner, _ = fake_runner()
    with costs.for_source(42, "rank"):
        result, run = find_moments(client=client, source_id=42, src=tmp_path / "v.mp4", duration_s=3000.0,
                                   campaign=campaign_in(), profile=PROFILE, clips=_clips(9), scratch=tmp_path,
                                   runner=runner)  # fmt: skip
    assert active["max"] == 3
    assert len(run.watched) == 9
    with session_scope(ledger) as s:
        rows = s.scalars(select(CostRow).where(CostRow.service == "gemini")).all()
        assert len(rows) == 18  # input + output per call
        assert {(r.source_id, r.stage) for r in rows} == {(42, "watch")}


def test_parallel_calls_cannot_pass_the_cap_together(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    client = _client(FakeSDK([{"ok": True}]), ledger, app_config)
    client._inflight_usd = 1.999  # other watch calls in flight, not yet recorded
    with costs.for_source(3, "watch"), pytest.raises(costs.GeminiCapReached):
        _gen(client)


def test_the_watch_stage_stops_at_its_limit_and_drops_the_rest_as_watch_timeout(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()

    def answer(body: dict[str, Any]) -> dict[str, Any]:
        if body["model"] != SKIM:
            clock.t += 100  # each watch takes 100 s; the stage limit is 250 s
        return _answer(body)

    app = _app(app_config, watch_parallel=1, watch_stage_limit_s=250.0, skim_enabled=False)
    sdk = FakeSDK(default=answer)
    client = GeminiClient(None, ledger=ledger, app=app, sdk=sdk, backoff_s=0, sleep=clock.sleep, clock=clock)
    runner, _ = fake_runner()
    with caplog.at_level("WARNING"):
        result, run = find_moments(client=client, source_id=1, src=tmp_path / "v.mp4", duration_s=3000.0,
                                   campaign=campaign_in(), profile=PROFILE, clips=_clips(6), scratch=tmp_path,
                                   runner=runner)  # fmt: skip
    timed_out = [w for w in run.watched if (w.dropped or "").startswith("watch_timeout")]
    assert len(run.watched) == 6
    assert len(timed_out) >= 3
    assert len(sdk.interactions.calls) <= 3
    assert run.dropped_counts()["watch_timeout"] == len(timed_out)
    assert "dropped as watch_timeout" in caplog.text
    assert result.candidates  # the run finishes with what it has
