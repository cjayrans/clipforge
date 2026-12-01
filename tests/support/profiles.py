"""Profile helpers for tests of the moments-v2 transcript ranker (the shipped GTA 6 profile uses the finder-v3 crowd
finder; the transcript ranker stays available with `finder: transcript`)."""

from __future__ import annotations

from typing import Any

import pytest

from clipforge.rank import profile as profile_mod
from clipforge.rank.profile import MomentProfile


def transcript_finder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every profile the pipeline loads comes back with `finder: transcript`."""
    real = profile_mod.load_profile

    def load(name: str, directory: Any = None) -> MomentProfile:
        return real(name, directory).model_copy(update={"finder": "transcript"})

    monkeypatch.setattr("clipforge.pipeline.load_profile", load)
