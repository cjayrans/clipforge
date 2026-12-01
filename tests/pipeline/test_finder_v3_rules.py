"""finder-v3 pipeline rules: each night prefers a different campaign than the night before, a paused campaign is
never worked on, and a ranked source is never ranked again automatically."""

from __future__ import annotations

import json

from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import SourceRow, session_scope
from clipforge.ingest.models import set_source_status
from clipforge.ingest.registry import set_campaign_status
from clipforge.pipeline import LAST_NIGHT_FLAG, Pipeline, PipelineDeps
from clipforge.review.service import set_flag
from clipforge.schemas import CampaignStatus, SourceStatus
from tests.support.pipeline_fixtures import add_campaign

URL_A = "https://cdn.example.com/a.mp4"
URL_B = "https://cdn.example.com/b.mp4"


def queue(settings: Settings, db: sessionmaker[Session]) -> list[int]:
    return Pipeline(settings, db, PipelineDeps(local_transcriber=None))._work_queue()


def test_last_nights_campaign_goes_last(pipe_settings: Settings, db: sessionmaker[Session]) -> None:
    a, src_a = add_campaign(db, pipe_settings, name="Campaign A", url=URL_A, priority=5)
    b, src_b = add_campaign(db, pipe_settings, name="Campaign B", url=URL_B, priority=1)
    assert queue(pipe_settings, db) == [src_a, src_b]  # priority first
    with session_scope(db) as s:
        set_flag(s, LAST_NIGHT_FLAG, json.dumps([a]))
    assert queue(pipe_settings, db) == [src_b, src_a]  # A was worked on last night


def test_a_paused_campaign_is_never_worked_on(pipe_settings: Settings, db: sessionmaker[Session]) -> None:
    a, _ = add_campaign(db, pipe_settings, name="Campaign A", url=URL_A)
    _, src_b = add_campaign(db, pipe_settings, name="Campaign B", url=URL_B)
    with session_scope(db) as s:
        set_campaign_status(s, pipe_settings, a, CampaignStatus.PAUSED, actor="system", detail="rule gap")
    assert queue(pipe_settings, db) == [src_b]


def test_a_ranked_source_is_never_queued_again(pipe_settings: Settings, db: sessionmaker[Session]) -> None:
    _, src = add_campaign(db, pipe_settings, name="Campaign A", url=URL_A)
    with session_scope(db) as s:
        row = s.get(SourceRow, src)
        assert row is not None
        for status in (SourceStatus.DOWNLOADED, SourceStatus.TRANSCRIBED, SourceStatus.RANKED):
            set_source_status(s, row, status)
    assert queue(pipe_settings, db) == []
