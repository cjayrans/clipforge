"""Where to cut a watched moment (pure). Gemini gives the trigger, the end of the payoff and the latest start that
still makes sense on its own, in seconds from the start of the window it watched; the rules here decide the cut:

- open on the trigger (the first second is the trigger);
- end `post_payoff_s` (1.5 s) after the payoff ends, never later;
- at most `max_s` (45 s, or the campaign's shorter maximum). A longer moment gets the tightest self-contained span
  that still ends on the payoff (Gemini's `tight_start_s`); if even that is too long the moment is dropped, never cut
  in the middle;
- at least `min_s`: a very short moment gets a little lead-in before the trigger (never more payoff tail).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Cut:
    start_s: float
    end_s: float
    note: str = ""

    @property
    def length_s(self) -> float:
        return self.end_s - self.start_s


@dataclass(frozen=True)
class Drop:
    reason: str


def decide_cut(
    *,
    trigger_s: float,
    payoff_end_s: float,
    tight_start_s: float | None,
    offset_s: float,
    media_end_s: float,
    min_s: float,
    max_s: float,
    post_payoff_s: float,
) -> Cut | Drop:
    """`trigger_s`, `payoff_end_s`, `tight_start_s` are relative to the watched window, which starts at `offset_s`
    on the VOD; the cut comes back on the VOD timeline. `media_end_s` is the VOD's end."""
    if min_s > max_s:
        return Drop(f"campaign/profile length rules conflict ({min_s:g}s > {max_s:g}s)")
    trigger = offset_s + max(0.0, trigger_s)
    payoff_end = offset_s + payoff_end_s
    if payoff_end <= trigger:
        return Drop("payoff ends before the trigger")
    end = min(payoff_end + post_payoff_s, media_end_s)
    start = trigger
    note = ""
    if end - start > max_s:
        tight = offset_s + tight_start_s if tight_start_s is not None else None
        if tight is not None and trigger <= tight < payoff_end and end - tight <= max_s:
            start = tight
            note = f"tightest self-contained span ({end - start:.1f}s of {end - trigger:.1f}s)"
        else:
            return Drop(f"moment needs {end - trigger:.1f}s, over the {max_s:g}s cap, and has no shorter span")
    if end - start < min_s:
        start = max(0.0, end - min_s)
        if end - start < min_s:
            end = min(media_end_s, start + min_s)
        if end - start < min_s:
            return Drop(f"only {end - start:.1f}s of footage, under {min_s:g}s")
        note = f"lead-in added to reach {min_s:g}s"
    return Cut(round(start, 2), round(end, 2), note)
