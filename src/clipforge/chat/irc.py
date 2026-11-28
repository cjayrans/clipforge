"""Read-only Twitch chat over IRC with TLS (irc.chat.twitch.tv:6697).

Verified 2026-11-27 at https://dev.twitch.tv/docs/chat/irc and https://dev.twitch.tv/docs/chat (Chat & Chatbots
overview): TLS host/port; `CAP REQ :twitch.tv/tags twitch.tv/commands` (tags needs commands); PRIVMSG tags include
`tmi-sent-ts` (UNIX ms), `user-id`, `display-name`, `id`; the server sends `PING :tmi.twitch.tv` and closes the
connection without a `PONG`; `RECONNECT` means reconnect and rejoin; JOIN limit 20 attempts per 10 s per user;
100 concurrent channels per user. Not in the docs: the anonymous login. The docs describe a user token with chat:read;
the long-standing read-only `justinfan<digits>` nickname (any PASS) is unofficial. If Twitch refuses it
(`Login authentication failed`), `LoginRefused` stops the recorder and the operator is alerted; nothing retries it.

This client can only send PASS, NICK, CAP, JOIN, PART and PONG (`ALLOWED_COMMANDS`); anything else raises, so it can
never post in a chat (COMPLIANCE invariant 8: no engagement automation).
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import ssl
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

ALLOWED_COMMANDS = frozenset({"PASS", "NICK", "CAP", "JOIN", "PART", "PONG"})
LOGIN_RE = re.compile(r"[a-z0-9_]{1,25}")
LOGIN_REFUSED_NOTICES = ("Login authentication failed", "Improperly formatted auth")


class LoginRefused(RuntimeError):
    """Twitch refused the anonymous login. Not retried: the operator decides (see module docstring)."""


class ForbiddenCommand(RuntimeError):
    pass


@dataclass(frozen=True)
class IrcMessage:
    tags: dict[str, str]
    prefix: str
    command: str
    params: list[str]

    @property
    def trailing(self) -> str:
        return self.params[-1] if self.params else ""


_TAG_UNESCAPE = {"\\:": ";", "\\s": " ", "\\\\": "\\", "\\r": "\r", "\\n": "\n"}


def _unescape(value: str) -> str:
    out, i = [], 0
    while i < len(value):
        two = value[i : i + 2]
        if two in _TAG_UNESCAPE:
            out.append(_TAG_UNESCAPE[two])
            i += 2
        elif value[i] == "\\":
            i += 1
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def parse_line(line: str) -> IrcMessage | None:
    """IRCv3 message: [@tags] [:prefix] COMMAND params [:trailing]. None for an empty or malformed line."""
    line = line.rstrip("\r\n")
    if not line:
        return None
    tags: dict[str, str] = {}
    rest = line
    if rest.startswith("@"):
        raw, _, rest = rest[1:].partition(" ")
        for item in raw.split(";"):
            k, _, v = item.partition("=")
            if k:
                tags[k] = _unescape(v)
    prefix = ""
    rest = rest.lstrip(" ")
    if rest.startswith(":"):
        prefix, _, rest = rest[1:].partition(" ")
    trailing = None
    if " :" in rest:
        rest, _, trailing = rest.partition(" :")
    elif rest.startswith(":"):
        trailing, rest = rest[1:], ""
    parts = rest.split()
    if not parts:
        return None
    params = parts[1:] + ([trailing] if trailing is not None else [])
    return IrcMessage(tags=tags, prefix=prefix, command=parts[0].upper(), params=params)


@dataclass(frozen=True)
class ChatLine:
    channel: str  # login, lower case, without '#'
    ts_ms: int
    user_id: str
    login: str
    text: str


def chat_line(msg: IrcMessage, *, now_ms: int | None = None) -> ChatLine | None:
    """A PRIVMSG as a ChatLine (time from `tmi-sent-ts`, else now)."""
    if msg.command != "PRIVMSG" or len(msg.params) < 2:
        return None
    channel = msg.params[0].lstrip("#").lower()
    try:
        ts = int(msg.tags.get("tmi-sent-ts") or (now_ms if now_ms is not None else time.time() * 1000))
    except ValueError:
        ts = int(now_ms if now_ms is not None else time.time() * 1000)
    login = msg.prefix.split("!", 1)[0].lower() if msg.prefix else ""
    user_id = msg.tags.get("user-id") or login
    text = msg.trailing
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):  # /me
        text = text[8:-1]
    return ChatLine(channel=channel, ts_ms=ts, user_id=user_id, login=login, text=text[:500])


class JoinLimiter:
    """At most `limit` JOINs in any `window_s` seconds (Twitch: 20 per 10 s for a normal user)."""

    def __init__(self, limit: int = 20, window_s: float = 10.0, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self.clock = clock
        self.sent: deque[float] = deque()

    def wait_s(self) -> float:
        """Seconds to wait before the next JOIN may be sent (0 = now)."""
        now = self.clock()
        while self.sent and now - self.sent[0] >= self.window_s:
            self.sent.popleft()
        if len(self.sent) < self.limit:
            return 0.0
        return self.window_s - (now - self.sent[0])

    def record(self) -> None:
        self.sent.append(self.clock())


def anonymous_nick(rng: random.Random | None = None) -> str:
    return f"justinfan{(rng or random.Random()).randint(10000, 99999)}"


Reader = Callable[[], Awaitable[bytes]]
Writer = Callable[[bytes], Awaitable[None]]


@dataclass
class Connection:
    """One logged-in IRC connection. `read_line`/`write` are injectable so tests never open a socket."""

    read: Reader
    write: Writer
    close: Callable[[], Awaitable[None]]
    joined: set[str] = field(default_factory=set)
    limiter: JoinLimiter = field(default_factory=JoinLimiter)

    async def send(self, line: str) -> None:
        if "\r" in line or "\n" in line or "\x00" in line:
            raise ForbiddenCommand("a line break inside a command could smuggle a second command")
        command = line.split(" ", 1)[0].upper()
        if command not in ALLOWED_COMMANDS:
            raise ForbiddenCommand(f"the chat recorder never sends {command}")
        await self.write((line + "\r\n").encode("utf-8"))

    async def login(self, nick: str) -> None:
        await self.send("CAP REQ :twitch.tv/tags twitch.tv/commands")
        await self.send("PASS SCHMOOPIIE")  # ignored for justinfan logins
        await self.send(f"NICK {nick}")

    async def join(self, channel: str, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        channel = channel.lower()
        if not LOGIN_RE.fullmatch(channel):
            raise ForbiddenCommand(f"not a Twitch login: {channel!r}")
        if channel in self.joined:
            return
        while (wait := self.limiter.wait_s()) > 0:
            await sleep(wait)
        self.limiter.record()
        await self.send(f"JOIN #{channel}")
        self.joined.add(channel)

    async def part(self, channel: str) -> None:
        channel = channel.lower()
        if channel in self.joined:
            await self.send(f"PART #{channel}")
            self.joined.discard(channel)


async def open_tls(host: str, port: int, *, timeout_s: float = 20.0) -> Connection:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=ssl.create_default_context(), server_hostname=host), timeout_s
    )

    async def read() -> bytes:
        return await reader.readline()

    async def write(data: bytes) -> None:
        writer.write(data)
        await writer.drain()

    async def close() -> None:
        writer.close()
        with contextlib.suppress(OSError, ssl.SSLError):
            await writer.wait_closed()

    return Connection(read=read, write=write, close=close)


class Reconnect(Exception):
    """The server asked us to reconnect (RECONNECT) or closed the connection."""


async def handle(conn: Connection, msg: IrcMessage) -> ChatLine | None:
    """React to one server message: PONG a PING, raise on RECONNECT or a refused login, return chat lines."""
    if msg.command == "PING":
        await conn.send(f"PONG :{msg.trailing or 'tmi.twitch.tv'}")
        return None
    if msg.command == "RECONNECT":
        raise Reconnect("server asked to reconnect")
    if msg.command == "NOTICE" and any(n in msg.trailing for n in LOGIN_REFUSED_NOTICES):
        raise LoginRefused(f"Twitch refused the anonymous chat login: {msg.trailing}")
    return chat_line(msg)
