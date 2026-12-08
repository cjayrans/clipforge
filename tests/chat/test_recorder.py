"""The chat recorder (fake Helix + fake IRC): streams opened and closed, messages stored, gaps recorded, reconnects,
refused login, and an ended stream's VOD linked and queued through invariant 1."""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from clipforge.chat import link
from clipforge.chat.irc import Connection
from clipforge.chat.recorder import Recorder, watched_logins
from clipforge.config import Settings
from clipforge.db import ChatStreamRow, EventRow, SourceRow, make_session_factory, session_scope
from clipforge.ingest.twitch_helix import LiveStream, Vod
from tests.support.factories import Factory

T0 = datetime(2026, 11, 28, 1, 0, tzinfo=UTC)


class FakeHelix:
    def __init__(self) -> None:
        self.live: list[LiveStream] = []
        self.vods: list[Vod] = []

    def live_streams(self, logins: list[str]) -> list[LiveStream]:
        return [s for s in self.live if s.login in logins]

    def archive_vods(self, user_id: str, first: int = 20) -> list[Vod]:
        return list(self.vods)


def stream(login: str = "streamer", sid: str = "s1", started: datetime = T0) -> LiveStream:
    return LiveStream(stream_id=sid, login=login, user_id="77", title="GTA", started_at=started)


@pytest.fixture
def db(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def campaign(db: sessionmaker[Session]) -> int:
    with session_scope(db) as s:
        row = Factory(s).campaign(
            stream_channels=["streamer"], allow_stream_download=True, auto_register_vods=True, content_kind="game"
        )
        return row.id


class Clock:
    def __init__(self, t: datetime) -> None:
        self.t = t.timestamp()

    def __call__(self) -> float:
        return self.t


def make(settings: Settings, db: sessionmaker[Session], helix: FakeHelix, clock: Clock) -> Recorder:
    async def no_sleep(_s: float) -> None:
        return None

    return Recorder(settings, db, helix=helix, clock=clock, sleep=no_sleep)  # type: ignore[arg-type]


def test_watched_logins_are_active_campaigns_only(db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        f = Factory(s)
        f.campaign(name="A", stream_channels=["one"], allow_stream_download=True)
        f.campaign(name="B", stream_channels=["two"], allow_stream_download=True, status="paused")
        f.campaign(name="C", stream_channels=["ONE", "three"], allow_stream_download=True)
        assert watched_logins(s, 100) == ["one", "three"]


def test_stream_recorded_from_live_to_end(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    helix, clock = FakeHelix(), Clock(T0 + timedelta(seconds=5))
    rec = make(settings, db, helix, clock)
    helix.live = [stream()]
    asyncio.run(rec.poll_once())
    assert "streamer" in rec.active
    from clipforge.chat.irc import ChatLine

    rec.on_line(ChatLine("streamer", 1, "u1", "alice", "KEKW"))
    rec.on_line(ChatLine("other", 2, "u2", "bob", "ignored: not recorded"))
    clock.t += 60
    asyncio.run(rec.poll_once())  # flushes
    rec.on_line(ChatLine("streamer", 3, "u3", "carol", "LUL"))
    helix.live = []
    clock.t += 60
    asyncio.run(rec.poll_once())  # ended: flushed and closed
    with session_scope(db) as s:
        row = s.scalars(select(ChatStreamRow)).one()
        assert row.stream_id == "s1"
        assert row.messages == 2
        assert row.ended_at is not None
        assert row.gaps_json == []  # joined within the first flush window
        path = settings.data_dir / row.path
    with gzip.open(path, "rt") as fh:
        assert [json.loads(x)["m"] for x in fh] == ["KEKW", "LUL"]


def test_joining_late_and_host_sleep_are_gaps(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    helix, clock = FakeHelix(), Clock(T0 + timedelta(minutes=10))
    rec = make(settings, db, helix, clock)
    helix.live = [stream()]
    asyncio.run(rec.poll_once())
    clock.t += 3600  # Mac slept for an hour
    asyncio.run(rec.poll_once())
    with session_scope(db) as s:
        gaps = s.scalars(select(ChatStreamRow)).one().gaps_json
    assert gaps[0] == [T0.timestamp(), (T0 + timedelta(minutes=10)).timestamp()]  # joined 10 min late
    assert gaps[1][1] - gaps[1][0] == pytest.approx(3600, abs=1)


def test_restart_mid_stream_reuses_the_row_with_a_gap(
    settings: Settings, db: sessionmaker[Session], campaign: int
) -> None:
    helix, clock = FakeHelix(), Clock(T0 + timedelta(seconds=5))
    helix.live = [stream()]
    asyncio.run(make(settings, db, helix, clock).poll_once())
    clock.t += 600
    asyncio.run(make(settings, db, helix, clock).poll_once())  # a new process
    with session_scope(db) as s:
        rows = s.scalars(select(ChatStreamRow)).all()
        assert len(rows) == 1
        assert len(rows[0].gaps_json) == 1


def test_reconnects_after_a_drop_rejoins_and_records_the_gap(
    settings: Settings, db: sessionmaker[Session], campaign: int
) -> None:
    helix, clock = FakeHelix(), Clock(T0 + timedelta(seconds=5))
    helix.live = [stream()]
    sent: list[list[bytes]] = []
    lines = [[b"PING :tmi.twitch.tv\r\n", b""], [b""]]

    async def connect(host: str, port: int) -> Connection:
        assert (host, port) == ("irc.chat.twitch.tv", 6697)
        mine: list[bytes] = []
        sent.append(mine)
        queue = lines.pop(0) if lines else [b""]

        async def read() -> bytes:
            await asyncio.sleep(0)
            clock.t += 5
            return queue.pop(0) if queue else b""

        async def write(data: bytes) -> None:
            mine.append(data)

        async def close() -> None:
            return None

        return Connection(read=read, write=write, close=close)

    async def sleep(s: float) -> None:
        clock.t += s  # the backoff takes real time
        await asyncio.sleep(0)

    rec = Recorder(settings, db, helix=helix, connect=connect, clock=clock, sleep=sleep)  # type: ignore[arg-type]

    async def go() -> None:
        await rec.poll_once()
        await rec.run(max_reconnects=1)

    asyncio.run(go())
    assert len(sent) == 2
    assert b"PONG :tmi.twitch.tv\r\n" in sent[0]
    assert all(any(x.startswith(b"NICK justinfan") for x in conn) for conn in sent)
    assert b"JOIN #streamer\r\n" in sent[1], "rejoined after reconnecting"
    assert not any(x.upper().startswith(b"PRIVMSG") for conn in sent for x in conn)
    with session_scope(db) as s:
        assert s.scalars(select(ChatStreamRow)).one().gaps_json, "the disconnected span is a gap"


def test_refused_login_stops_with_an_alert(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    helix, clock = FakeHelix(), Clock(T0)

    async def connect(host: str, port: int) -> Connection:
        queue = [b":tmi.twitch.tv NOTICE * :Login authentication failed\r\n"]

        async def read() -> bytes:
            return queue.pop(0) if queue else b""

        async def write(data: bytes) -> None:
            return None

        async def close() -> None:
            return None

        return Connection(read=read, write=write, close=close)

    rec = Recorder(settings, db, helix=helix, connect=connect, clock=clock)  # type: ignore[arg-type]
    asyncio.run(rec.run())
    assert rec.stopped
    assert "Login authentication failed" in rec.stopped
    with session_scope(db) as s:
        alert = s.scalars(select(EventRow).where(EventRow.entity == "alert", EventRow.to_state == "chat_stopped")).one()
        assert "chat recorder stopped" in alert.detail


def _ended_row(db: sessionmaker[Session], *, ended: datetime, login: str = "streamer") -> int:
    with session_scope(db) as s:
        row = ChatStreamRow(login=login, broadcaster_id="77", stream_id="s1", started_at=T0, ended_at=ended,
                            path="chat/x.jsonl.gz", gaps_json=[], messages=500)  # fmt: skip
        s.add(row)
        s.flush()
        return row.id


def _vod(stream_id: str = "s1") -> Vod:
    return Vod(video_id="2939", url="https://www.twitch.tv/videos/2939", login="streamer", title="t", created_at=T0,
               duration_s=3600, stream_id=stream_id, user_id="77")  # fmt: skip


def test_ended_stream_vod_is_linked_and_queued(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    rid = _ended_row(db, ended=T0 + timedelta(hours=4))
    helix = FakeHelix()
    helix.vods = [_vod("other"), _vod("s1")]
    assert link.link_ended(db, settings, helix, now=T0 + timedelta(hours=4, minutes=5)) == 1  # type: ignore[arg-type]
    with session_scope(db) as s:
        row = s.get(ChatStreamRow, rid)
        assert row is not None
        assert row.vod_id == "2939"
        src = s.scalars(select(SourceRow)).one()
        assert row.source_id == src.id
        assert src.url == "https://www.twitch.tv/videos/2939"
        assert src.campaign_id == campaign
        queued = s.scalars(select(EventRow).where(EventRow.to_state == "vod_queued")).one()
        assert "queued for tonight" in queued.detail


def test_no_vod_yet_or_too_old_leaves_it_unlinked(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    _ended_row(db, ended=T0)
    helix = FakeHelix()
    assert link.link_ended(db, settings, helix, now=T0 + timedelta(minutes=5)) == 0  # type: ignore[arg-type]
    helix.vods = [_vod()]
    assert link.link_ended(db, settings, helix, now=T0 + timedelta(hours=7)) == 0  # type: ignore[arg-type]
    with session_scope(db) as s:
        assert s.scalars(select(SourceRow)).all() == []


def test_campaign_without_auto_register_only_links(settings: Settings, db: sessionmaker[Session]) -> None:
    with session_scope(db) as s:
        Factory(s).campaign(stream_channels=["streamer"], allow_stream_download=True)
    _ended_row(db, ended=T0)
    helix = FakeHelix()
    helix.vods = [_vod()]
    link.link_ended(db, settings, helix, now=T0 + timedelta(minutes=30))  # type: ignore[arg-type]
    with session_scope(db) as s:
        assert s.scalars(select(SourceRow)).all() == []
        assert s.scalars(select(ChatStreamRow)).one().vod_id == "2939"


def test_old_chat_logs_are_deleted(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    """Chat logs hold other people's messages: deleted chat.keep_days after the stream ended."""
    rid = _ended_row(db, ended=T0)
    path = settings.data_dir / "chat/x.jsonl.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    assert link.purge_old_chat(db, settings, now=T0 + timedelta(days=10)) == 0
    assert path.is_file()
    assert link.purge_old_chat(db, settings, now=T0 + timedelta(days=31)) == 1
    assert not path.is_file()
    with session_scope(db) as s:
        row = s.get(ChatStreamRow, rid)
        assert row is not None
        assert row.path == ""


def test_a_linked_vod_source_gets_its_recording_time(
    settings: Settings, db: sessionmaker[Session], campaign: int
) -> None:
    _ended_row(db, ended=T0 + timedelta(hours=4))
    helix = FakeHelix()
    helix.vods = [_vod("s1")]
    link.link_ended(db, settings, helix, now=T0 + timedelta(hours=4, minutes=5))  # type: ignore[arg-type]
    with session_scope(db) as s:
        assert s.scalars(select(SourceRow)).one().recorded_at == T0


# --- streamers by game (2026-12-08) -------------------------------------------------------------------------------


class GameHelix(FakeHelix):
    def __init__(self, clips: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.raw_clips = clips or []

    def game_id(self, name: str) -> str | None:
        return "gta" if name == "Grand Theft Auto VI" else None

    def clips(self, broadcaster_id: str, started_at: datetime, ended_at: datetime, **_: object) -> list[dict[str, Any]]:
        return list(self.raw_clips)


def _game_campaign(db: sessionmaker[Session]) -> int:
    with session_scope(db) as s:
        row = Factory(s).campaign(
            name="Game only", stream_channels=["streamer"], allow_stream_download=True, auto_register_vods=True,
            content_kind="game", twitch_game="Grand Theft Auto VI",
        )  # fmt: skip
        return row.id


def test_the_recorder_keeps_the_category_timeline(settings: Settings, db: sessionmaker[Session], campaign: int) -> None:
    helix, clock = FakeHelix(), Clock(T0 + timedelta(seconds=5))
    rec = make(settings, db, helix, clock)
    for game in ("Just Chatting", "Just Chatting", "Grand Theft Auto VI"):
        helix.live = [LiveStream(stream_id="s1", login="streamer", user_id="77", title="t", started_at=T0,
                                 game_name=game)]  # fmt: skip
        asyncio.run(rec.poll_once())
        clock.t += 60
    with session_scope(db) as s:
        row = s.scalars(select(ChatStreamRow)).one()
        assert [g for _, g in row.games_json] == ["Just Chatting", "Grand Theft Auto VI"]


def test_a_vod_without_the_game_is_not_queued_for_a_game_campaign(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    cid = _game_campaign(db)
    rid = _ended_row(db, ended=T0 + timedelta(hours=1))
    with session_scope(db) as s:
        s.get(ChatStreamRow, rid).games_json = [[T0.timestamp(), "Just Chatting"]]  # type: ignore[union-attr]
    helix = GameHelix()
    helix.vods = [_vod("s1")]
    link.link_ended(db, settings, helix, now=T0 + timedelta(hours=1, minutes=5))  # type: ignore[arg-type]
    with session_scope(db) as s:
        assert s.scalars(select(SourceRow)).all() == []
        why = s.scalars(select(EventRow).where(EventRow.entity_id == cid, EventRow.entity == "campaign")).all()
        assert any("not queued" in (e.detail or "") for e in why)


def test_a_vod_with_the_game_is_queued_by_timeline_or_viewer_clips(
    settings: Settings, db: sessionmaker[Session]
) -> None:
    _game_campaign(db)
    rid = _ended_row(db, ended=T0 + timedelta(hours=1))
    with session_scope(db) as s:
        s.get(ChatStreamRow, rid).games_json = [[T0.timestamp() + 600, "Grand Theft Auto VI"]]  # type: ignore[union-attr]
    helix = GameHelix()
    helix.vods = [_vod("s1")]
    link.link_ended(db, settings, helix, now=T0 + timedelta(hours=1, minutes=5))  # type: ignore[arg-type]
    with session_scope(db) as s:
        assert len(s.scalars(select(SourceRow)).all()) == 1
    # no timeline (not recorded live): viewer clips decide
    clips = [{"id": "c", "video_id": "2939", "vod_offset": 1200, "duration": 30, "view_count": 9, "game_id": "gta"}]
    minutes, how = link.game_minutes(GameHelix(clips), _vod("s1"), "Grand Theft Auto VI", [])  # type: ignore[arg-type]
    assert minutes >= link.MIN_GAME_MINUTES
    assert "viewer clips" in how
    minutes, _ = link.game_minutes(GameHelix([]), _vod("s1"), "Grand Theft Auto VI", [])  # type: ignore[arg-type]
    assert minutes == 0
