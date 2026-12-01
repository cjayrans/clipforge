"""Fakes for the crowd finder: a Gemini SDK stand-in (records every request body; never touches the network) and an
ffmpeg runner that writes a small file instead of cutting video."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

Answer = dict[str, Any] | Exception | Callable[[dict[str, Any]], dict[str, Any]]


class FakeInteractions:
    def __init__(self, answers: list[Answer] | None = None, *, default: Answer | None = None) -> None:
        self.answers = list(answers or [])
        self.default = default
        self.calls: list[dict[str, Any]] = []
        self.status = "completed"
        self.usage = (20_000, 400, 300)

    def create(self, **body: Any) -> Any:
        self.calls.append(body)
        ans = self.answers.pop(0) if self.answers else self.default
        if ans is None:
            raise AssertionError("FakeInteractions: no answer left")
        if isinstance(ans, Exception):
            raise ans
        data = ans(body) if callable(ans) else ans
        tin, tout, tthought = self.usage
        return SimpleNamespace(
            status=self.status,
            output_text=json.dumps(data),
            usage=SimpleNamespace(total_input_tokens=tin, total_output_tokens=tout, total_thought_tokens=tthought),
        )


class FakeFiles:
    def __init__(self) -> None:
        self.uploaded: list[str] = []
        self.deleted: list[str] = []

    def upload(self, *, file: str, config: Any = None) -> Any:
        self.uploaded.append(file)
        return SimpleNamespace(name=f"files/{len(self.uploaded)}", uri=f"https://g/files/{len(self.uploaded)}",
                               state=SimpleNamespace(name="ACTIVE"))  # fmt: skip

    def get(self, *, name: str) -> Any:
        return SimpleNamespace(name=name, uri=f"https://g/{name}", state=SimpleNamespace(name="ACTIVE"))

    def delete(self, *, name: str) -> None:
        self.deleted.append(name)


class FakeSDK:
    def __init__(self, answers: list[Answer] | None = None, *, default: Answer | None = None) -> None:
        self.interactions = FakeInteractions(answers, default=default)
        self.files = FakeFiles()
        self.models = SimpleNamespace(count_tokens=lambda **kw: SimpleNamespace(total_tokens=12_345))


def fake_runner(size: int = 2048) -> tuple[Callable[..., tuple[int, str, str]], list[list[str]]]:
    calls: list[list[str]] = []

    def run(args: Sequence[str], *, timeout_s: float | None = None) -> tuple[int, str, str]:
        calls.append(list(args))
        Path(args[-1]).write_bytes(b"\0" * size)
        return 0, "", ""

    return run, calls


def verdict(**over: Any) -> dict[str, Any]:
    """A good Gemini watch verdict (times relative to the watched window)."""
    base: dict[str, Any] = {
        "what_happens": "He steals a car and it explodes at once.",
        "setup": "walks to a car",
        "turn": "car blows up",
        "visible_reaction": "screams",
        "payoff": "ragdolls across the street",
        "has_trigger": True,
        "has_payoff": True,
        "has_visible_reaction": True,
        "stranger_gets_it_2s": True,
        "trigger_s": 30.0,
        "payoff_end_s": 48.0,
        "tight_start_s": 30.0,
        "archetype": "chaos",
        "scores": {"hook": 8, "arc": 7, "arousal": 8, "sendability": 7, "clarity": 8, "density": 7},
        "skip_flags": [],
        "review_flags": [],
        "reason": "Instant chaos a stranger gets.",
    }
    base.update(over)
    return base
