"""Invariant 17: Gemini spend stops at $2 per VOD and $4 per night (estimate checked before anything is sent; the
cost ledger and caps are tested in tests/test_costs.py and tests/rank/crowd/test_gemini.py)."""

from __future__ import annotations

from clipforge.config import load_app_config
from tests.conftest import EXAMPLE_CONFIG


def test_shipped_caps() -> None:
    g = load_app_config(EXAMPLE_CONFIG).gemini
    assert g.per_vod_cap_usd == 2.0
    assert g.per_night_cap_usd == 4.0


def test_config_can_lower_but_never_raise_the_caps() -> None:
    import pytest
    from pydantic import ValidationError

    from clipforge.config import GeminiConfig

    GeminiConfig(per_vod_cap_usd=1.0, per_night_cap_usd=2.0)
    with pytest.raises(ValidationError):
        GeminiConfig(per_vod_cap_usd=3.0)
    with pytest.raises(ValidationError):
        GeminiConfig(per_night_cap_usd=8.0)
