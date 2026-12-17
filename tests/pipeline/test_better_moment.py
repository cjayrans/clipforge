"""Better moment (bot button, 2026-12-16): reject a weak clip and render a DIFFERENT moment of the same VOD. The new
clip needs its own approval (COMPLIANCE #5); a moment already shown is never offered again."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import Settings
from clipforge.db import (
    ApprovalRow,
    CampaignRow,
    CandidateRow,
    ClipRow,
    CostRow,
    EventRow,
    SourceRow,
    session_scope,
    transition,
)
from clipforge.ingest.registry import set_campaign_status
from clipforge.pipeline import (
    NIGHT_RUNNING_FLAG,
    NIGHT_RUNNING_STALE,
    Pipeline,
    PipelineDeps,
    RerenderRefused,
    ReviewHookRunner,
    begin_better_moment,
    finish_better_moment,
    run_once,
    shown_windows,
)
from clipforge.rank.moment_score import overlaps_any
from clipforge.review import alerts
from clipforge.review.service import get_flag, render_stamp, set_flag
from clipforge.schemas import ApprovalDecision, CampaignStatus, ClipState, RejectReason
from tests.pipeline.test_run_once import with_app
from tests.rank.anthropic_mock import FakeAnthropic
from tests.support.pipeline_fixtures import Clock, add_campaign


@pytest.fixture
def one_clip(
    pipe_settings: Settings,
    db: sessionmaker[Session],
    deps: PipelineDeps,
    mocked_http: respx.MockRouter,
    clock: Clock,
) -> tuple[Settings, int]:
    """One nightly run that renders a single clip and leaves the other candidates unrendered."""
    settings = with_app(pipe_settings, "pipeline", nightly_candidate_target=1)
    add_campaign(db, settings)
    report = run_once(settings, deps=deps)
    assert report.ready == 1
    assert report.candidates_created > 1
    with session_scope(db) as s:
        clip = s.scalars(select(ClipRow).where(ClipRow.state == ClipState.PENDING_REVIEW)).one()
        clip_id = clip.id
    # The talk fixture's two windows overlap each other (12-70 s, 64-90 s), so add two stored moments that share no
    # footage with the rendered one or with each other (as the crowd finder's moments usually are).
    source_id = _source_id(db, clip_id)
    _add_candidate(db, source_id, LOWER, score=12)
    _add_candidate(db, source_id, HIGHER, score=15)
    clock.now += timedelta(minutes=30)  # Carson watches the preview later
    return settings, clip_id


LOWER = (14.0, 36.0)
HIGHER = (38.0, 62.0)


def _add_candidate(db: sessionmaker[Session], source_id: int, window: tuple[float, float], *, score: int) -> int:
    with session_scope(db) as s:
        row = CandidateRow(
            source_id=source_id, start_s=window[0], end_s=window[1], score=score, standalone=True, brief_ok=True,
            reasons="stored moment", prompt_version="test",
        )  # fmt: skip
        s.add(row)
        s.flush()
        return row.id


def _expire_stored(db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        for cand in s.scalars(select(CandidateRow).where(CandidateRow.state == ClipState.CANDIDATE)):
            transition(s, cand, ClipState.EXPIRED, detail="test: nothing stored")


def _stamp(db: sessionmaker[Session], clip_id: int) -> int:
    with session_scope(db) as s:
        clip = s.get(ClipRow, clip_id)
        assert clip is not None
        return render_stamp(clip.rendered_at)


def _window(db: sessionmaker[Session], clip_id: int) -> tuple[float, float]:
    with session_scope(db) as s:
        clip = s.get(ClipRow, clip_id)
        assert clip is not None
        cand = s.get(CandidateRow, clip.candidate_id)
        assert cand is not None
        return cand.start_s, cand.end_s


def _source_id(db: sessionmaker[Session], clip_id: int) -> int:
    with session_scope(db) as s:
        clip = s.get(ClipRow, clip_id)
        assert clip is not None
        cand = s.get(CandidateRow, clip.candidate_id)
        assert cand is not None
        return cand.source_id


def _new_clips(db: sessionmaker[Session], old: int) -> list[ClipRow]:
    with session_scope(db) as s:
        return list(s.scalars(select(ClipRow).where(ClipRow.id != old)))


def _better(settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, clip_id: int) -> str:
    job = begin_better_moment(settings, db, clip_id, _stamp(db, clip_id), deps.clock())
    return finish_better_moment(settings, db, job, deps)


def _alert_texts(db: sessionmaker[Session], kind: str) -> list[str]:
    with session_scope(db) as s:
        rows = s.scalars(select(EventRow).where(EventRow.entity == alerts.ALERT_ENTITY, EventRow.to_state == kind))
        return [r.detail or "" for r in rows]


def test_takes_the_best_stored_moment_that_was_not_shown(
    one_clip: tuple[Settings, int],
    db: sessionmaker[Session],
    deps: PipelineDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, old = one_clip
    old_window = _window(db, old)

    def no_search(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a stored moment needs no new search")

    monkeypatch.setattr(Pipeline, "_rank", no_search)
    message = _better(settings, db, deps, old)

    assert "replaced by clip" in message
    assert "already found" in message
    with session_scope(db) as s:
        old_clip = s.get(ClipRow, old)
        assert old_clip is not None
        assert old_clip.state is ClipState.REJECTED
        decisions = s.scalars(select(ApprovalRow).where(ApprovalRow.clip_id == old)).all()
        assert [(a.decision, a.reason) for a in decisions] == [(ApprovalDecision.REJECT, RejectReason.BORING)]
    [new] = _new_clips(db, old)
    # The 18-point 12-70 s candidate shares footage with the rejected clip, so the best unshown one is HIGHER.
    assert _window(db, new.id) == HIGHER
    assert new.state is ClipState.PENDING_REVIEW
    assert not overlaps_any(_window(db, new.id), [old_window])  # different footage, not the same moment again
    with session_scope(db) as s:  # COMPLIANCE #5: the new clip is never approved for Carson
        assert s.scalars(select(ApprovalRow).where(ApprovalRow.clip_id == new.id)).all() == []


def test_never_offers_a_moment_overlapping_one_already_shown(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps
) -> None:
    settings, old = one_clip
    start, end = _window(db, old)
    with session_scope(db) as s:  # a top-scoring candidate on (almost) the same footage as the rejected clip
        clip = s.get(ClipRow, old)
        assert clip is not None
        twin = CandidateRow(
            source_id=_source_id(db, old), start_s=start + 1.0, end_s=end + 1.0, score=100, standalone=True,
            brief_ok=True, reasons="same moment, shifted", hook="Same thing again", prompt_version="test",
        )  # fmt: skip
        s.add(twin)
        s.flush()
        twin_id = twin.id

    _better(settings, db, deps, old)

    [new] = _new_clips(db, old)
    assert new.candidate_id != twin_id
    assert _window(db, new.id) == HIGHER
    with session_scope(db) as s:
        twin_row = s.get(CandidateRow, twin_id)
        assert twin_row is not None
        assert twin_row.state is ClipState.CANDIDATE


def test_two_taps_in_a_row_never_repeat_a_moment(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, clock: Clock
) -> None:
    settings, first = one_clip
    _better(settings, db, deps, first)
    [second] = _new_clips(db, first)
    clock.now += timedelta(minutes=10)
    _better(settings, db, deps, second.id)
    with session_scope(db) as s:
        windows = shown_windows(s, _source_id(db, first))
    assert len(windows) == 3
    for i, w in enumerate(windows):
        assert not overlaps_any(w, windows[:i] + windows[i + 1 :])


def test_searches_the_stream_again_when_no_stored_moment_is_left(
    one_clip: tuple[Settings, int],
    db: sessionmaker[Session],
    deps: PipelineDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, old = one_clip
    old_window = _window(db, old)
    _expire_stored(db)
    seen: list[Any] = []

    def search(self: Pipeline, source_id: int, extra_exclude: Any = (), *, rerank: bool = False) -> None:
        seen.append((list(extra_exclude), rerank))
        _add_candidate(db, source_id, (0.0, 12.0), score=11)  # the finder found a moment nobody saw yet

    monkeypatch.setattr(Pipeline, "_rank", search)
    message = _better(settings, db, deps, old)

    assert seen == [([old_window], True)]  # the search skipped what Carson already saw
    assert "after searching the stream again" in message
    [new] = _new_clips(db, old)
    assert new.state is ClipState.PENDING_REVIEW
    assert _window(db, new.id) == (0.0, 12.0)


def test_re_rank_skips_extra_windows_and_leaves_the_source_alone(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    """The real `_rank(rerank=True)`: the excluded footage never comes back, the source stays RANKED, no alert."""
    settings, old = one_clip
    source_id = _source_id(db, old)
    with session_scope(db) as s:
        before = len(s.scalars(select(CandidateRow)).all())
    calls = len(anthropic.requests)

    Pipeline(settings, db, deps)._rank(source_id, [(0.0, 1000.0)], rerank=True)

    assert len(anthropic.requests) > calls  # it really searched again
    with session_scope(db) as s:
        assert len(s.scalars(select(CandidateRow)).all()) == before  # everything found was excluded
        src = s.get(SourceRow, source_id)
        assert src is not None
        assert src.status.value == "ranked"
    assert _alert_texts(db, alerts.RANK_EMPTY) == []

    Pipeline(settings, db, deps)._rank(source_id, [(0.0, 1.0)], rerank=True)
    with session_scope(db) as s:
        assert len(s.scalars(select(CandidateRow)).all()) > before


def test_nothing_found_alerts_in_plain_words(
    one_clip: tuple[Settings, int],
    db: sessionmaker[Session],
    deps: PipelineDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, old = one_clip
    old_window = _window(db, old)
    _expire_stored(db)
    seen: list[Any] = []

    def empty_rank(self: Pipeline, source_id: int, extra_exclude: Any = (), *, rerank: bool = False) -> None:
        seen.append((list(extra_exclude), rerank))

    monkeypatch.setattr(Pipeline, "_rank", empty_rank)
    message = _better(settings, db, deps, old)

    assert seen == [([old_window], True)]  # the search skipped what Carson already saw
    assert "no other good moment" in message
    assert _new_clips(db, old) == []
    with session_scope(db) as s:
        clip = s.get(ClipRow, old)
        assert clip is not None
        assert clip.state is ClipState.REJECTED
    [text] = _alert_texts(db, alerts.BETTER_MOMENT_FAILED)
    assert "stays rejected" in text
    assert alerts.telegram_text(alerts.BETTER_MOMENT_FAILED, text) == text


def test_spend_cap_is_reported_not_raised(
    one_clip: tuple[Settings, int],
    db: sessionmaker[Session],
    deps: PipelineDeps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, old = one_clip
    _expire_stored(db)
    source_id = _source_id(db, old)

    def capped(self: Pipeline, *args: Any, **kwargs: Any) -> None:
        raise costs.SourceSpendCapReached(source_id, 2.0, 2.0)

    monkeypatch.setattr(Pipeline, "_rank", capped)
    assert "spend limit" in _better(settings, db, deps, old)
    assert _new_clips(db, old) == []


def test_stale_button_changes_nothing(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps
) -> None:
    settings, old = one_clip
    with pytest.raises(RerenderRefused, match="re-rendered after this message"):
        begin_better_moment(settings, db, old, _stamp(db, old) - 60, deps.clock())
    with session_scope(db) as s:
        clip = s.get(ClipRow, old)
        assert clip is not None
        assert clip.state is ClipState.PENDING_REVIEW
        assert s.scalars(select(ApprovalRow)).all() == []


def test_missing_footage_is_refused_before_rejecting(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps
) -> None:
    settings, old = one_clip
    with session_scope(db) as s:
        src = s.get(SourceRow, _source_id(db, old))
        assert src is not None
        assert src.local_path
        Path(src.local_path).unlink()
    with pytest.raises(RerenderRefused, match="no longer on disk"):
        begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())
    with session_scope(db) as s:
        clip = s.get(ClipRow, old)
        assert clip is not None
        assert clip.state is ClipState.PENDING_REVIEW


async def test_runner_answers_at_once_and_renders_in_the_background(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps
) -> None:
    settings, old = one_clip
    runner = ReviewHookRunner(settings, db, deps)
    reply = await runner.better_moment(old, _stamp(db, old))
    assert reply.startswith(f"Rejected clip {old}.")
    await asyncio.gather(*runner.tasks)
    [new] = _new_clips(db, old)
    assert new.state is ClipState.PENDING_REVIEW
    # A second tap on the same (now rejected) preview is refused and changes nothing.
    assert "not waiting for review" in await runner.better_moment(old, _stamp(db, old))
    assert len(_new_clips(db, old)) == 1


# -- compliance review (2026-12-16): paused campaigns (#13), spend caps (#12), Gemini night cap across processes (#17)


def _campaign_id(db: sessionmaker[Session], clip_id: int) -> int:
    with session_scope(db) as s:
        src = s.get(SourceRow, _source_id(db, clip_id))
        assert src is not None
        return src.campaign_id


def _pause_campaign(db: sessionmaker[Session], settings: Settings, clip_id: int) -> None:
    with session_scope(db) as s:
        set_campaign_status(s, settings, _campaign_id(db, clip_id), CampaignStatus.PAUSED, detail="test")


def _unchanged(db: sessionmaker[Session], clip_id: int) -> None:
    with session_scope(db) as s:
        clip = s.get(ClipRow, clip_id)
        assert clip is not None
        assert clip.state is ClipState.PENDING_REVIEW
        assert s.scalars(select(ApprovalRow)).all() == []


def test_paused_campaign_is_refused_before_rejecting(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps
) -> None:
    settings, old = one_clip
    with session_scope(db) as s:  # status only (`cf campaign pause` would also expire the clip)
        camp = s.get(CampaignRow, _campaign_id(db, old))
        assert camp is not None
        camp.status = CampaignStatus.PAUSED
    with pytest.raises(RerenderRefused, match="paused"):
        begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())
    _unchanged(db, old)


def test_campaign_paused_while_waiting_costs_nothing(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    settings, old = one_clip
    _expire_stored(db)  # the job would have to search (paid) without the check
    job = begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())
    _pause_campaign(db, settings, old)
    calls = len(anthropic.requests)

    message = finish_better_moment(settings, db, job, deps)

    assert "campaign is paused" in message
    assert len(anthropic.requests) == calls
    assert _new_clips(db, old) == []
    assert len(_alert_texts(db, alerts.BETTER_MOMENT_FAILED)) == 1


def test_source_at_its_spend_cap_is_not_searched_again(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    """The real `_rank` behind the real guard: a source at `per_source_cap_usd` sends no request at all."""
    settings, old = one_clip
    _expire_stored(db)
    with session_scope(db) as s:
        s.add(CostRow(service="anthropic", model="test", units=1.0, unit_kind="call",
                      usd=settings.app.per_source_cap_usd, source_id=_source_id(db, old), stage="rank"))  # fmt: skip
    calls = len(anthropic.requests)

    message = _better(settings, db, deps, old)

    assert "spend limit" in message
    assert len(anthropic.requests) == calls
    assert _new_clips(db, old) == []
    assert len(_alert_texts(db, alerts.BETTER_MOMENT_FAILED)) == 1


def test_paused_spending_is_refused_before_rejecting(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps
) -> None:
    settings, old = one_clip
    with session_scope(db) as s:
        costs.pause(s, "test: monthly cap")
    with pytest.raises(RerenderRefused, match="spending is paused"):
        begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())
    _unchanged(db, old)


def test_no_re_search_while_the_nightly_run_holds_gemini(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, clock: Clock
) -> None:
    settings, old = one_clip
    _expire_stored(db)
    with session_scope(db) as s:
        set_flag(s, NIGHT_RUNNING_FLAG, (clock.now - timedelta(minutes=20)).isoformat())
    with pytest.raises(RerenderRefused, match="nightly run is busy"):
        begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())
    _unchanged(db, old)

    with session_scope(db) as s:  # a crashed run's flag goes stale and stops blocking
        set_flag(s, NIGHT_RUNNING_FLAG, (clock.now - NIGHT_RUNNING_STALE - timedelta(minutes=1)).isoformat())
    begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())


def test_stored_moment_is_still_used_while_the_nightly_run_holds_gemini(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, clock: Clock
) -> None:
    settings, old = one_clip
    with session_scope(db) as s:
        set_flag(s, NIGHT_RUNNING_FLAG, clock.now.isoformat())
    assert "already found" in _better(settings, db, deps, old)


def test_night_started_after_the_tap_blocks_the_re_search(
    one_clip: tuple[Settings, int], db: sessionmaker[Session], deps: PipelineDeps, anthropic: FakeAnthropic
) -> None:
    settings, old = one_clip
    _expire_stored(db)
    job = begin_better_moment(settings, db, old, _stamp(db, old), deps.clock())
    with session_scope(db) as s:
        set_flag(s, NIGHT_RUNNING_FLAG, deps.clock().isoformat())
    calls = len(anthropic.requests)
    assert "nightly run started" in finish_better_moment(settings, db, job, deps)
    assert len(anthropic.requests) == calls


def test_nightly_run_clears_its_flag(
    pipe_settings: Settings, db: sessionmaker[Session], deps: PipelineDeps, mocked_http: respx.MockRouter
) -> None:
    add_campaign(db, pipe_settings)
    run_once(pipe_settings, deps=deps)
    with session_scope(db) as s:
        assert get_flag(s, NIGHT_RUNNING_FLAG) is None
