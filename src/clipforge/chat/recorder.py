"""`cf chat`: record chat of every live streamer of an active campaign, read-only (chat/irc.py).

Every `chat.poll_s` the recorder asks Helix Get Streams which of the watched logins (the `stream_channels` of ACTIVE
campaigns, at most `chat.max_channels`) are live. A new live stream gets a `chat_streams` row and is JOINed (at most
`chat.joins_per_10s`); messages are appended to `data/chat/<login>/<stream_id>.jsonl.gz` (one gzip member per flush,
so a crash loses at most one flush). A stream that is no longer live is PARTed and closed. Spans with no recording
(connection drops, the host sleeping, a recorder restart mid-stream) are stored in `gaps_json` so spike detection
leaves them out. Ended streams are then linked to their archive VOD (`chat/link.py`).

A dropped connection reconnects with backoff (1 s .. 60 s) and rejoins; RECONNECT from Twitch does the same. A
refused anonymous login stops the recorder with an alert and is never retried.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from clipforge import heartbeat
from clipforge.chat import link
from clipforge.chat.irc import (
    LOGIN_RE,
    ChatLine,
    Connection,
    JoinLimiter,
    LoginRefused,
    Reconnect,
    anonymous_nick,
    handle,
    open_tls,
    parse_line,
)
from clipforge.config import Settings
from clipforge.db import CampaignRow, ChatStreamRow, record_event, session_scope
from clipforge.ingest.twitch_helix import HelixClient, HelixError, LiveStream
from clipforge.rank.crowd import games
from clipforge.review import alerts
from clipforge.schemas import CampaignStatus

log = logging.getLogger(__name__)

FLUSH_S = 10.0
SLEEP_GAP_S = 30.0  # a poll that comes this much later than planned means the host slept: a gap
HEARTBEAT_NAME = "chat"  # `cf status` and the worker watch its age
Connect = Callable[[str, int], Awaitable[Connection]]


def watched_logins(session: Session, limit: int) -> list[str]:
    """stream_channels of every ACTIVE campaign (paused, drained and ended campaigns are not recorded)."""
    logins: list[str] = []
    for camp in session.scalars(select(CampaignRow).where(CampaignRow.status == CampaignStatus.ACTIVE)):
        for login in camp.stream_channels or []:
            login = str(login).lower()
            if not LOGIN_RE.fullmatch(login):
                continue  # schemas validates logins; rows written by hand could still hold anything
            if login not in logins:
                logins.append(login)
    return logins[:limit]


@dataclass
class Active:
    row_id: int
    login: str
    stream_id: str
    path: Path
    buffer: list[ChatLine] = field(default_factory=list)


class Recorder:
    def __init__(
        self,
        settings: Settings,
        factory: sessionmaker[Session],
        *,
        helix: HelixClient,
        connect: Connect | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.cfg = settings.app.chat
        self.factory = factory
        self.helix = helix
        self.connect = connect or (lambda host, port: open_tls(host, port))
        self.clock = clock
        self.sleep = sleep
        self.root = settings.data_dir / "chat"
        self.active: dict[str, Active] = {}
        self.conn: Connection | None = None
        self.disconnected_at: float | None = None
        self.last_poll: float | None = None
        self.limiter = JoinLimiter(self.cfg.joins_per_10s, 10.0)
        self.stopped: str | None = None

    # ------------------------------------------------------------------------------------------ streams

    def _gap(self, a: float, b: float) -> None:
        if b - a < 1:
            return
        with session_scope(self.factory) as s:
            for act in self.active.values():
                row = s.get(ChatStreamRow, act.row_id)
                if row is not None:
                    row.gaps_json = [*(row.gaps_json or []), [round(a, 1), round(b, 1)]]

    def _open(self, st: LiveStream) -> Active:
        rel = Path(st.login) / f"{st.stream_id}.jsonl.gz"
        with session_scope(self.factory) as s:
            row = s.scalars(select(ChatStreamRow).where(ChatStreamRow.stream_id == st.stream_id)).first()
            if row is None:
                row = ChatStreamRow(
                    login=st.login, broadcaster_id=st.user_id, stream_id=st.stream_id, title=st.title[:300],
                    started_at=st.started_at, path=str(Path("chat") / rel), gaps_json=[],
                )  # fmt: skip
                s.add(row)
                s.flush()
                record_event(s, "chat_stream", row.id, None, "recording", detail=f"{st.login} live")
                # the start of the stream before we joined is not recorded
                late = self.clock() - st.started_at.timestamp()
                if late > FLUSH_S:
                    row.gaps_json = [[round(st.started_at.timestamp(), 1), round(self.clock(), 1)]]
            else:  # restarted mid-stream: what happened while we were down is a gap
                last = (self.last_poll or self.clock()) if row.ended_at is None else row.ended_at.timestamp()
                row.ended_at = None
                row.gaps_json = [*(row.gaps_json or []), [round(last, 1), round(self.clock(), 1)]]
            row_id = row.id
        (self.root / st.login).mkdir(parents=True, exist_ok=True)
        return Active(row_id=row_id, login=st.login, stream_id=st.stream_id, path=self.root / rel)

    def _note_game(self, act: Active, st: LiveStream, now: float) -> None:
        """Category timeline (streamers by game, 2026-12-08): one entry each time the live category changes."""
        if not st.game_name:
            return
        with session_scope(self.factory) as s:
            row = s.get(ChatStreamRow, act.row_id)
            if row is not None:
                timeline = games.note_game(row.games_json or [], now, st.game_name)
                if timeline != (row.games_json or []):
                    row.games_json = timeline

    def _close(self, act: Active, *, ended: bool) -> None:
        self.flush(act)
        if not ended:
            return
        with session_scope(self.factory) as s:
            row = s.get(ChatStreamRow, act.row_id)
            if row is not None and row.ended_at is None:
                row.ended_at = datetime.fromtimestamp(self.clock(), UTC)
                record_event(s, "chat_stream", row.id, "recording", "ended", detail=f"{row.messages} messages")

    def flush(self, act: Active) -> None:
        if not act.buffer:
            return
        lines, act.buffer = act.buffer, []
        with gzip.open(act.path, "at", encoding="utf-8") as fh:  # a new gzip member per flush
            for ln in lines:
                fh.write(
                    json.dumps({"ts": ln.ts_ms, "u": ln.user_id, "n": ln.login, "m": ln.text}, ensure_ascii=False)
                    + "\n"
                )
        with session_scope(self.factory) as s:
            row = s.get(ChatStreamRow, act.row_id)
            if row is not None:
                row.messages += len(lines)

    def on_line(self, line: ChatLine) -> None:
        act = self.active.get(line.channel)
        if act is not None:
            act.buffer.append(line)

    # ------------------------------------------------------------------------------------------ polling

    async def poll_once(self) -> None:
        now = self.clock()
        if self.last_poll is not None and now - self.last_poll > self.cfg.poll_s + SLEEP_GAP_S:
            self._gap(self.last_poll, now)  # host slept (Docker paused): nothing was received meanwhile
        self.last_poll = now
        with session_scope(self.factory) as s:
            logins = watched_logins(s, self.cfg.max_channels)
        try:
            live = {st.login: st for st in await asyncio.to_thread(self.helix.live_streams, logins)} if logins else {}
        except HelixError as exc:
            log.warning("chat: Get Streams failed: %s", exc)
            return
        for login, act in list(self.active.items()):
            st = live.get(login)
            if st is None or st.stream_id != act.stream_id:
                self._close(act, ended=True)
                del self.active[login]
                if self.conn is not None and st is None:
                    await self.conn.part(login)
        for login, st in live.items():
            if login not in self.active:
                self.active[login] = self._open(st)
                if self.conn is not None:
                    await self.conn.join(login, sleep=self.sleep)
            self._note_game(self.active[login], st, now)
        for act in self.active.values():
            self.flush(act)
        await asyncio.to_thread(self._link)
        self._heartbeat()

    def _link(self) -> None:
        try:
            link.link_ended(self.factory, self.settings, self.helix, now=datetime.fromtimestamp(self.clock(), UTC))
        except HelixError as exc:
            log.warning("chat: VOD lookup failed: %s", exc)

    def _heartbeat(self) -> None:
        heartbeat.beat(self.settings.heartbeat_dir, HEARTBEAT_NAME)
        from clipforge.review.remote import restart_if_requested

        def flush_all() -> None:
            for act in self.active.values():
                self.flush(act)

        try:  # Carson confirmed a restart in Telegram (2026-12-17): save what was recorded, then exit
            restart_if_requested(self.factory, "chat", before_exit=flush_all)
        except Exception:  # noqa: BLE001 - never stop recording over the check
            log.warning("chat: restart check failed", exc_info=True)

    # ------------------------------------------------------------------------------------------ connection

    async def _connect(self) -> Connection:
        conn = await self.connect(self.cfg.host, self.cfg.port)
        conn.limiter = self.limiter
        await conn.login(anonymous_nick())
        for login in self.active:
            await conn.join(login, sleep=self.sleep)
        return conn

    async def _read_loop(self, conn: Connection) -> None:
        while True:
            raw = await conn.read()
            if not raw:
                raise Reconnect("connection closed")
            msg = parse_line(raw.decode("utf-8", errors="replace"))
            if msg is None:
                continue
            line = await handle(conn, msg)
            if line is not None:
                self.on_line(line)

    async def _poll_loop(self) -> None:
        while True:
            await self.poll_once()
            await self.sleep(self.cfg.poll_s)

    def _stop(self, reason: str) -> None:
        self.stopped = reason
        for act in self.active.values():
            self._close(act, ended=False)
        with session_scope(self.factory) as s:
            alerts.raise_alert(s, alerts.CHAT_STOPPED, "chat", f"chat recorder stopped: {reason}")

    async def run(self, *, max_reconnects: int | None = None) -> None:
        """Run until the login is refused (or `max_reconnects` drops, for tests)."""
        backoff = 1.0
        drops = 0
        poller = asyncio.ensure_future(self._poll_loop())
        try:
            while True:
                try:
                    self.conn = await self._connect()
                    if self.disconnected_at is not None:
                        self._gap(self.disconnected_at, self.clock())
                        self.disconnected_at = None
                    backoff = 1.0
                    await self._read_loop(self.conn)
                except LoginRefused as exc:
                    self._stop(str(exc))
                    return
                except (TimeoutError, Reconnect, OSError) as exc:
                    log.info("chat: reconnecting (%s)", exc)
                finally:
                    if self.conn is not None:
                        with contextlib.suppress(Exception):
                            await self.conn.close()
                        self.conn = None
                if self.disconnected_at is None:
                    self.disconnected_at = self.clock()
                drops += 1
                if max_reconnects is not None and drops > max_reconnects:
                    return
                await self.sleep(backoff)
                backoff = min(60.0, backoff * 2)
        finally:
            poller.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await poller
            for act in self.active.values():
                self.flush(act)


def run_chat(settings: Settings) -> None:
    """`cf chat`: run the recorder until stopped. Needs `chat.enabled` and the Twitch app credentials."""
    from clipforge.db import make_engine, make_session_factory
    from clipforge.db.migrate import upgrade

    if not settings.app.chat.enabled:
        # Idle (with a heartbeat for the container health check) instead of exiting, so the compose service does
        # not restart in a loop. The worker's chat_watch only alerts when recording is on.
        log.warning("chat recording is off (chat.enabled: false in config); idling")
        while True:
            heartbeat.beat(settings.heartbeat_dir, HEARTBEAT_NAME)
            time.sleep(300)
    helix = HelixClient.from_settings(settings)
    if helix is None:
        raise SystemExit("cf chat needs TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET (to see who is live)")
    upgrade(settings.database_url)
    engine = make_engine(settings.database_url)
    try:
        recorder = Recorder(settings, make_session_factory(engine), helix=helix)
        log.info("chat recorder starting (read-only, anonymous)")
        asyncio.run(recorder.run())
        if recorder.stopped:
            raise SystemExit(f"chat recorder stopped: {recorder.stopped}")
    finally:
        engine.dispose()
