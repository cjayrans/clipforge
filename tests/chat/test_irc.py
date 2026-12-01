"""Read-only Twitch IRC: parsing, PING/PONG, RECONNECT, refused login, join limits, and never sending chat."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from clipforge.chat.irc import (
    Connection,
    ForbiddenCommand,
    JoinLimiter,
    LoginRefused,
    Reconnect,
    chat_line,
    handle,
    parse_line,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "clipforge" / "chat"

PRIVMSG = (
    "@badge-info=;badges=;color=#FF0000;display-name=Some\\sGuy;emotes=25:0-4;id=abc;tmi-sent-ts=1764000000123;"
    "user-id=4242 :someguy!someguy@someguy.tmi.twitch.tv PRIVMSG #streamer :Kappa that was wild KEKW\r\n"
)


class FakeConn:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def connection(self) -> Connection:
        async def read() -> bytes:
            return b""

        async def write(data: bytes) -> None:
            self.sent.append(data)

        async def close() -> None:
            return None

        return Connection(read=read, write=write, close=close)


def test_privmsg_with_tags() -> None:
    msg = parse_line(PRIVMSG)
    assert msg is not None
    assert msg.command == "PRIVMSG"
    assert msg.tags["display-name"] == "Some Guy"  # \s unescaped
    line = chat_line(msg)
    assert line is not None
    assert (line.channel, line.ts_ms, line.user_id, line.login) == ("streamer", 1764000000123, "4242", "someguy")
    assert line.text == "Kappa that was wild KEKW"


def test_action_and_missing_timestamp() -> None:
    msg = parse_line(":a!a@a.tmi.twitch.tv PRIVMSG #x :\x01ACTION dances\x01")
    assert msg is not None
    line = chat_line(msg, now_ms=5)
    assert line is not None
    assert (line.text, line.ts_ms, line.user_id) == ("dances", 5, "a")


def test_ping_is_answered_reconnect_and_refused_login_raise() -> None:
    fake = FakeConn()
    conn = fake.connection()
    ping = parse_line("PING :tmi.twitch.tv")
    assert ping is not None
    assert asyncio.run(handle(conn, ping)) is None
    assert fake.sent == [b"PONG :tmi.twitch.tv\r\n"]
    rc = parse_line(":tmi.twitch.tv RECONNECT")
    assert rc is not None
    with pytest.raises(Reconnect):
        asyncio.run(handle(conn, rc))
    notice = parse_line(":tmi.twitch.tv NOTICE * :Login authentication failed")
    assert notice is not None
    with pytest.raises(LoginRefused):
        asyncio.run(handle(conn, notice))


def test_login_is_anonymous_and_requests_tags() -> None:
    fake = FakeConn()
    asyncio.run(fake.connection().login("justinfan12345"))
    assert fake.sent == [
        b"CAP REQ :twitch.tv/tags twitch.tv/commands\r\n",
        b"PASS SCHMOOPIIE\r\n",
        b"NICK justinfan12345\r\n",
    ]


def test_the_recorder_can_never_send_a_chat_message() -> None:
    conn = FakeConn().connection()
    for line in ("PRIVMSG #streamer :hello", "privmsg #x :hi", "WHISPER x", "PRIVMSG"):
        with pytest.raises(ForbiddenCommand):
            asyncio.run(conn.send(line))
    # and no code in the chat package builds one
    for path in SRC.rglob("*.py"):
        for n, text in enumerate(path.read_text().splitlines(), 1):
            assert not re.search(r"send\([^)]*PRIVMSG", text), f"{path.name}:{n}"


def test_join_limiter_holds_twenty_per_ten_seconds() -> None:
    now = [0.0]
    lim = JoinLimiter(20, 10.0, clock=lambda: now[0])
    for _ in range(20):
        assert lim.wait_s() == 0
        lim.record()
    assert lim.wait_s() == pytest.approx(10.0)
    now[0] = 9.0
    assert lim.wait_s() == pytest.approx(1.0)
    now[0] = 10.0
    assert lim.wait_s() == 0


def test_join_waits_when_over_the_limit() -> None:
    fake = FakeConn()
    conn = fake.connection()
    now = [0.0]
    conn.limiter = JoinLimiter(2, 10.0, clock=lambda: now[0])
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    async def go() -> None:
        for ch in ("a", "b", "c", "a"):
            await conn.join(ch, sleep=sleep)

    asyncio.run(go())
    assert slept == [10.0]
    assert [x for x in fake.sent if x.startswith(b"JOIN")] == [b"JOIN #a\r\n", b"JOIN #b\r\n", b"JOIN #c\r\n"]


def test_no_line_can_smuggle_a_second_command() -> None:
    """Review S3: a line break or a bad login never reaches the socket."""
    fake = FakeConn()
    conn = fake.connection()
    with pytest.raises(ForbiddenCommand):
        asyncio.run(conn.send("JOIN #x\r\nPRIVMSG #x :hi"))
    with pytest.raises(ForbiddenCommand):
        asyncio.run(conn.join("x\r\nPRIVMSG #x :hi"))
    assert fake.sent == []
