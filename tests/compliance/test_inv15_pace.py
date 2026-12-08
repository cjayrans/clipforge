"""Invariant 15 (Carson, 2026-12-06): no join count limit; joins one at a time, a random few minutes apart (never under
compliance.MIN_JOIN_GAP_S); every Content Rewards action spaced out."""

from __future__ import annotations

import random

import pytest
from pydantic import ValidationError

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import CRWebConfig


def counts(since_join: float | None, since_action: float | None = None) -> compliance.PaceCounts:
    return compliance.PaceCounts(since_join, since_action)


def test_joins_have_no_count_limit_only_a_gap() -> None:
    limits = {"join_gap_s": 180, "min_spacing_s": 90}
    compliance.assert_pace("join", counts(None), **limits)  # first join ever
    compliance.assert_pace("join", counts(181, 181), **limits)
    with pytest.raises(ComplianceError, match="min 180s between joins"):
        compliance.assert_pace("join", counts(100, 100), **limits)
    with pytest.raises(ComplianceError, match="min 90s"):
        compliance.assert_pace("submit", counts(None, since_action=10), **limits)
    compliance.assert_pace("submit", counts(5, since_action=95), **limits)  # the join gap only spaces joins


def test_the_join_gap_floor_cannot_be_lowered() -> None:
    with pytest.raises(ValidationError):
        CRWebConfig(join_spacing_s=(60, 120))
    with pytest.raises(ValidationError):
        CRWebConfig(join_spacing_s=(300, 200))
    with pytest.raises(ComplianceError, match="min 120s"):  # and the guard keeps its floor anyway
        compliance.assert_pace("join", counts(119), join_gap_s=1, min_spacing_s=0)


def test_gaps_are_random_inside_the_configured_range() -> None:
    from clipforge.crweb import pace

    class S:
        class app:  # noqa: N801 - a stand-in for Settings.app
            crweb = CRWebConfig()

    gaps = {round(pace.join_gap_s(S, random.Random(seed)), 1) for seed in range(20)}  # type: ignore[arg-type]
    assert len(gaps) > 10
    assert all(180 <= g <= 480 for g in gaps)
