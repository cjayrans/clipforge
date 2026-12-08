"""Rule extraction leaves room for long briefs (2026-12-06: briefs of 20-30 rules ran past 8000 output tokens)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from clipforge.discover import rules


class FakeClient:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    def json_output(self, **kwargs: Any) -> SimpleNamespace:
        self.kwargs = kwargs
        return SimpleNamespace(
            data={"campaign_kind": "talk_clipping", "rules": [{"text": "Tag @x", "category": "other"}]}
        )


def test_extraction_asks_for_enough_output_tokens_for_long_briefs() -> None:
    client = FakeClient()
    out = rules.extract_rules(client, "a long brief", model="m")  # type: ignore[arg-type]
    assert client.kwargs["max_tokens"] == rules.MAX_TOKENS >= 16_000
    assert rules.MAX_TOKENS <= 21_000  # the SDK refuses larger non-streaming requests
    assert out.kind == "talk_clipping"
    assert [r.text for r in out.rules] == ["Tag @x"]
