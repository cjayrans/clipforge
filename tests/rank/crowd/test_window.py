"""Where a watched moment is cut: open on the trigger, payoff + 1.5 s, at most 45 s, tightest span or drop."""

from __future__ import annotations

from clipforge.rank.crowd.window import Cut, Drop, decide_cut

BASE = {"offset_s": 1000.0, "media_end_s": 5000.0, "min_s": 12.0, "max_s": 45.0, "post_payoff_s": 1.5}


def test_opens_on_the_trigger_and_ends_after_the_payoff() -> None:
    cut = decide_cut(trigger_s=30, payoff_end_s=50, tight_start_s=30, **BASE)
    assert cut == Cut(1030.0, 1051.5)


def test_too_long_uses_the_tightest_self_contained_span() -> None:
    cut = decide_cut(trigger_s=5, payoff_end_s=70, tight_start_s=40, **BASE)
    assert isinstance(cut, Cut)
    assert (cut.start_s, cut.end_s) == (1040.0, 1071.5)
    assert "tightest" in cut.note


def test_too_long_without_a_short_span_is_dropped_never_cut_mid_moment() -> None:
    assert isinstance(decide_cut(trigger_s=5, payoff_end_s=70, tight_start_s=5, **BASE), Drop)
    assert isinstance(decide_cut(trigger_s=5, payoff_end_s=70, tight_start_s=None, **BASE), Drop)
    # a "tight start" after the payoff is nonsense: dropped
    assert isinstance(decide_cut(trigger_s=5, payoff_end_s=70, tight_start_s=71, **BASE), Drop)


def test_short_moment_gets_lead_in_not_tail() -> None:
    cut = decide_cut(trigger_s=40, payoff_end_s=45, tight_start_s=40, **BASE)
    assert isinstance(cut, Cut)
    assert cut.end_s == 1046.5  # never more than 1.5 s after the payoff
    assert cut.length_s == 12.0
    assert "lead-in" in cut.note


def test_payoff_before_trigger_and_campaign_cap() -> None:
    assert isinstance(decide_cut(trigger_s=50, payoff_end_s=40, tight_start_s=None, **BASE), Drop)
    capped = {**BASE, "max_s": 20.0}
    assert isinstance(decide_cut(trigger_s=0, payoff_end_s=30, tight_start_s=None, **capped), Drop)
    cut = decide_cut(trigger_s=0, payoff_end_s=30, tight_start_s=12, **capped)
    assert isinstance(cut, Cut)
    assert cut.length_s <= 20.0


def test_end_never_runs_past_the_vod() -> None:
    cut = decide_cut(trigger_s=10, payoff_end_s=39.9, tight_start_s=None, **{**BASE, "media_end_s": 1040.0})
    assert isinstance(cut, Cut)
    assert cut.end_s == 1040.0
