"""Invariant 15: at most 3 joins a day and 10 a week (2026-12-06), actions spaced out; config only stricter."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import CRWebConfig


def counts(tonight: int, week: int, since: float | None = None) -> compliance.PaceCounts:
    return compliance.PaceCounts(tonight, week, since)


def test_join_limits() -> None:
    limits = {"max_per_night": 3, "max_per_week": 10, "min_spacing_s": 90}
    compliance.assert_pace("join", counts(2, 9), **limits)
    with pytest.raises(ComplianceError, match="tonight"):
        compliance.assert_pace("join", counts(3, 3), **limits)
    with pytest.raises(ComplianceError, match="this week"):
        compliance.assert_pace("join", counts(0, 10), **limits)
    with pytest.raises(ComplianceError, match="min 90s"):
        compliance.assert_pace("submit", counts(0, 0, since=10), **limits)


def test_config_cannot_raise_the_caps() -> None:
    with pytest.raises(ValidationError):
        CRWebConfig(max_joins_per_night=4)
    with pytest.raises(ValidationError):
        CRWebConfig(max_joins_per_week=11)
    with pytest.raises(ComplianceError):  # and the guard clamps anyway
        compliance.assert_pace("join", counts(3, 3), max_per_night=9, max_per_week=99, min_spacing_s=0)
