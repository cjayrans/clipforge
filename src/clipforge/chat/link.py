"""Link an ended stream's chat recording to its archive VOD, and queue that VOD (finder-v3).

Get Videos `type=archive` for the broadcaster; the archive whose `stream_id` equals the recorded stream's id is its VOD
(https://dev.twitch.tv/docs/api/reference/videos, read 2026-11-27). For each ACTIVE campaign with
`auto_register_vods` that lists the login in `stream_channels`, the VOD URL is registered as a source through
`registry.add_source` (which runs invariant 1's checks: Twitch only with `allow_stream_download`, channel match); the
nightly run then downloads it once VOD processing ends (a still-live VOD is refused at download). Campaigns without
`auto_register_vods` keep the Telegram Add/Dismiss proposal. After `chat.vod_wait_hours` without a VOD the
recording is left unlinked.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge.config import Settings
from clipforge.db import CampaignRow, ChatStreamRow, record_event, session_scope
from clipforge.ingest import registry
from clipforge.ingest.twitch_helix import HelixClient
from clipforge.review import alerts
from clipforge.schemas import CampaignStatus


def campaigns_for(session: Session, login: str) -> list[CampaignRow]:
    rows = session.scalars(
        select(CampaignRow).where(CampaignRow.status == CampaignStatus.ACTIVE, CampaignRow.auto_register_vods.is_(True))
    ).all()
    return [c for c in rows if login.lower() in [str(x).lower() for x in c.stream_channels or []]]


def link_ended(factory: sessionmaker[Session], settings: Settings, helix: HelixClient, *, now: datetime) -> int:
    """Link every ended, unlinked recording whose VOD is now listed. Returns how many VODs were linked."""
    linked = 0
    wait = timedelta(hours=settings.app.chat.vod_wait_hours)
    with session_scope(factory) as s:
        pending = [
            (r.id, r.login, r.broadcaster_id, r.stream_id)
            for r in s.scalars(
                select(ChatStreamRow).where(ChatStreamRow.ended_at.is_not(None), ChatStreamRow.vod_id.is_(None))
            )
            if r.ended_at is not None and now - r.ended_at <= wait
        ]
    for row_id, login, broadcaster_id, stream_id in pending:
        if not broadcaster_id:
            continue
        vod = next((v for v in helix.archive_vods(broadcaster_id) if v.stream_id == stream_id), None)
        if vod is None:
            continue
        with session_scope(factory) as s:
            row = s.get(ChatStreamRow, row_id)
            assert row is not None
            row.vod_id = vod.video_id
            row.linked_at = now
            record_event(s, "chat_stream", row.id, "ended", "linked", detail=f"VOD {vod.video_id}")
            for camp in campaigns_for(s, login):
                sources = registry.add_source(s, settings, camp.id, vod.url)
                for src in sources:
                    src.recorded_at = src.recorded_at or vod.created_at
                if sources and row.source_id is None:
                    row.source_id = sources[0].id
                if sources:
                    alerts.raise_alert(
                        s, alerts.VOD_QUEUED, f"campaign:{camp.id}",
                        f"{login}'s stream ended: VOD {vod.video_id} queued for tonight ({camp.name}, "
                        f"{row.messages} chat messages recorded)",
                    )  # fmt: skip
        linked += 1
    return linked


def purge_old_chat(factory: sessionmaker[Session], settings: Settings, *, now: datetime) -> int:
    """Delete chat logs of streams that ended more than `chat.keep_days` ago (they hold other people's messages and
    ids; once the VOD was ranked the crowd signals are on the candidates). Returns how many files were deleted."""
    cutoff = now - timedelta(days=settings.app.chat.keep_days)
    deleted = 0
    with session_scope(factory) as s:
        rows = s.scalars(
            select(ChatStreamRow).where(
                ChatStreamRow.ended_at.is_not(None), ChatStreamRow.ended_at < cutoff, ChatStreamRow.path != ""
            )
        ).all()
        for row in rows:
            path = settings.data_dir / row.path
            if path.is_file():
                path.unlink()
                deleted += 1
            row.path = ""
            record_event(
                s, "chat_stream", row.id, "ended", "purged", detail=f"older than {settings.app.chat.keep_days} days"
            )
    return deleted
