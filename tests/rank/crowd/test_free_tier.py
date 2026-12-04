"""A Gemini key on the Free Tier (2026-11-30: the source-2 dry run's judge answered "limit: 20 requests per day on
Free Tier"). Free Tier inputs may be used to improve Google's products, so licensed footage must not be sent: the
first reply that names the Free Tier stops all Gemini work for the night and alerts the operator once."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import AppConfig
from clipforge.db import EventRow, make_session_factory, session_scope
from clipforge.db.models import FlagRow, utcnow
from clipforge.rank.crowd.clips import ViewerClip
from clipforge.rank.crowd.finder import find_moments
from clipforge.rank.crowd.gemini_client import GeminiClient, GeminiError, VideoInput, is_free_tier
from clipforge.rank.profile import load_profile
from clipforge.review import alerts
from tests.rank.crowd.fakes import FakeSDK, fake_runner, verdict
from tests.support.factories import campaign_in

PROFILE = load_profile("gta6-streamer")
JUDGE, SKIM = "gemini-3.8-flash", "gemini-3.5-flash-lite"
FREE_TIER_BODY = (
    '{"error":{"message":"Rate limit exceeded for model gemini-3.8-flash (limit: 20 requests per day on Free Tier). '
    'Please retry in 14h27m12s or upgrade your tier at https://ai.dev/rate-limit.","code":"too_many_requests"}}'
)


class RateLimitError(Exception):
    """Shaped like the SDK's 429: the quota reason is only in the reply body."""

    status_code = 429

    def __init__(self, body: str = FREE_TIER_BODY, retry_after: str = "52032") -> None:
        super().__init__("Error code: 429")
        self.response = SimpleNamespace(headers={"retry-after": retry_after}, text=body)


@pytest.fixture
def ledger(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


def _client(sdk: FakeSDK, ledger: sessionmaker[Session], app: AppConfig) -> GeminiClient:
    return GeminiClient(None, ledger=ledger, app=app, sdk=sdk, backoff_s=0, sleep=lambda _s: None)


def _gen(client: GeminiClient, model: str = JUDGE) -> Any:
    return client.generate_json(model, video=VideoInput(10, data=b"x"), system="s", prompt="p", schema={}, fps=1.0,
                                resolution="low")  # fmt: skip


def _alerts(ledger: sessionmaker[Session]) -> list[EventRow]:
    with session_scope(ledger) as s:
        rows = s.scalars(select(EventRow).where(EventRow.to_state == alerts.GEMINI_FREE_TIER)).all()
        s.expunge_all()
        return list(rows)


def _answer(body: dict[str, Any]) -> dict[str, Any]:
    return {"moments": []} if body["model"] == SKIM else verdict()


def _clips(n: int) -> list[ViewerClip]:
    return [ViewerClip(f"c{i}", 200.0 * i + 100, 200.0 * i + 130, 50 + i) for i in range(n)]


def test_free_tier_is_read_from_the_reply_body() -> None:
    assert is_free_tier(RateLimitError())
    assert not is_free_tier(RateLimitError(body='{"error":{"message":"Resource exhausted (tokens per minute)"}}'))


def test_a_free_tier_reply_stops_at_once_flags_tonight_and_alerts(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([RateLimitError()])
    client = _client(sdk, ledger, app_config)
    with pytest.raises(costs.GeminiFreeTier) as info:
        _gen(client)
    assert len(sdk.interactions.calls) == 1  # never retried
    assert info.value.scope == "night"
    assert "Free Tier" in str(info.value)
    with session_scope(ledger) as s:
        flag = s.get(FlagRow, costs.GEMINI_FREE_TIER_FLAG)
        assert flag is not None
        assert flag.value == costs.night_key(utcnow(), app_config.tz)
    sent = _alerts(ledger)
    assert len(sent) == 1
    assert "Enable billing" in sent[0].detail


def test_after_a_free_tier_reply_no_gemini_call_is_sent_tonight_and_no_second_alert(
    ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([RateLimitError()], default={"ok": True})
    client = _client(sdk, ledger, app_config)
    with pytest.raises(costs.GeminiFreeTier):
        _gen(client)
    for model in (JUDGE, SKIM):
        with pytest.raises(costs.GeminiFreeTier):
            _gen(client, model)
    assert len(sdk.interactions.calls) == 1
    assert client.stopped_tonight() is not None
    assert len(_alerts(ledger)) == 1


def test_the_stop_lasts_only_for_that_night(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    yesterday = costs.night_key(utcnow() - timedelta(days=1), app_config.tz)
    with session_scope(ledger) as s:
        s.add(FlagRow(key=costs.GEMINI_FREE_TIER_FLAG, value=yesterday))
    sdk = FakeSDK(default={"ok": True})
    client = _client(sdk, ledger, app_config)
    assert client.stopped_tonight() is None
    assert _gen(client).data == {"ok": True}


def test_other_429s_stay_ordinary_drops(ledger: sessionmaker[Session], app_config: AppConfig) -> None:
    other = RateLimitError(body='{"error":{"message":"Resource exhausted"}}', retry_after="5000")
    client = _client(FakeSDK([other]), ledger, app_config)
    with pytest.raises(GeminiError):
        _gen(client)
    with session_scope(ledger) as s:
        assert s.get(FlagRow, costs.GEMINI_FREE_TIER_FLAG) is None
    assert _alerts(ledger) == []


def test_free_tier_in_the_skim_skips_the_watch_stage(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    sdk = FakeSDK([RateLimitError()], default=_answer)
    always_skim = app_config.model_copy(
        update={"gemini": app_config.gemini.model_copy(update={"skim_fallback_below": 0})}
    )
    client = _client(sdk, ledger, always_skim)
    runner, _ = fake_runner()
    result, run = find_moments(client=client, source_id=1, src=tmp_path / "v.mp4", duration_s=3000.0,
                               campaign=campaign_in(), profile=PROFILE, clips=_clips(5), scratch=tmp_path,
                               runner=runner)  # fmt: skip
    assert len(sdk.interactions.calls) == 1  # the skim's first chunk; nothing after it
    assert run.watched == []
    assert run.stopped is not None
    assert "Free Tier" in run.stopped
    assert result.candidates == []
    assert len(_alerts(ledger)) == 1


def test_free_tier_in_the_watch_stops_the_rest_with_one_alert(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    app = app_config.model_copy(update={"gemini": app_config.gemini.model_copy(update={"skim_enabled": False})})
    sdk = FakeSDK(default=RateLimitError())
    client = _client(sdk, ledger, app)
    runner, _ = fake_runner()
    _, run = find_moments(client=client, source_id=1, src=tmp_path / "v.mp4", duration_s=3000.0,
                          campaign=campaign_in(), profile=PROFILE, clips=_clips(12), scratch=tmp_path,
                          runner=runner)  # fmt: skip
    assert run.stopped is not None
    assert "Free Tier" in run.stopped
    assert len(sdk.interactions.calls) <= app.gemini.watch_parallel  # only the calls already in flight
    assert not [w for w in run.watched if w.verdict is not None]
    assert len(_alerts(ledger)) == 1


def test_a_later_source_tonight_does_no_media_work_and_sends_nothing(
    tmp_path: Path, ledger: sessionmaker[Session], app_config: AppConfig
) -> None:
    with session_scope(ledger) as s:
        costs.mark_gemini_free_tier(s, app_config)
    sdk = FakeSDK(default=_answer)
    client = _client(sdk, ledger, app_config)
    runner, cuts = fake_runner()
    result, run = find_moments(client=client, source_id=2, src=tmp_path / "v.mp4", duration_s=3000.0,
                               campaign=campaign_in(), profile=PROFILE, clips=_clips(5), scratch=tmp_path,
                               runner=runner)  # fmt: skip
    assert sdk.interactions.calls == []
    assert cuts == []  # no proxy or window was cut
    assert run.stopped is not None
    assert "Free Tier" in run.stopped
    assert result.candidates == []
