"""Invariant 15: at most 1 join a night and 3 a week, actions spaced out; config can be stricter, never looser."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import CRWebConfig


def counts(tonight: int, week: int, since: float | None = None) -> compliance.PaceCounts:
    return compliance.PaceCounts(tonight, week, since)


def test_join_limits() -> None:
    limits = {"max_per_night": 1, "max_per_week": 3, "min_spacing_s": 90}
    compliance.assert_pace("join", counts(0, 2), **limits)
    with pytest.raises(ComplianceError, match="tonight"):
        compliance.assert_pace("join", counts(1, 1), **limits)
    with pytest.raises(ComplianceError, match="this week"):
        compliance.assert_pace("join", counts(0, 3), **limits)
    with pytest.raises(ComplianceError, match="min 90s"):
        compliance.assert_pace("submit", counts(0, 0, since=10), **limits)


def test_config_cannot_raise_the_caps() -> None:
    with pytest.raises(ValidationError):
        CRWebConfig(max_joins_per_night=2)
    with pytest.raises(ValidationError):
        CRWebConfig(max_joins_per_week=4)
    with pytest.raises(ComplianceError):  # and the guard clamps anyway
        compliance.assert_pace("join", counts(1, 1), max_per_night=9, max_per_week=9, min_spacing_s=0)
