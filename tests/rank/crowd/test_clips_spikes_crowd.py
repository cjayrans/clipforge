"""Viewer clips matched to a VOD, chat spike detection, and the crowd merge (all pure)."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from clipforge.rank.crowd.clips import ViewerClip, match_clips
from clipforge.rank.crowd.crowd import add_skim, crowd_score, merge_crowd
from clipforge.rank.crowd.spikes import ChatMessage, ChatSpike, classify, clean_messages, detect_spikes, load_chat
from clipforge.rank.profile import CrowdRules

RULES = CrowdRules(laugh_tokens=["KEKW", "lol", "LUL"], hype_tokens=["Pog", "omg"])


def _clip(**over: object) -> dict[str, object]:
    c: dict[str, object] = {"id": "a", "video_id": "123", "vod_offset": 100, "duration": 30.0, "view_count": 50}
    c.update(over)
    return c


def test_clips_must_belong_to_this_vod_and_have_an_offset() -> None:
    raw = [
        _clip(id="ok"),
        _clip(id="other-vod", video_id="999"),
        _clip(id="no-video", video_id=""),
        _clip(id="no-offset", vod_offset=None),  # VOD not created yet or not available: cannot be placed
        _clip(id="past-end", vod_offset=5000),
        _clip(id="ok", view_count=60),  # duplicate id counts once (last wins)
    ]
    got = match_clips(raw, "123", duration_s=3600)
    assert [c.clip_id for c in got] == ["ok"]
    assert (got[0].start_s, got[0].end_s, got[0].views) == (100.0, 130.0, 60)


def test_clips_sorted_by_views_and_min_views_applied() -> None:
    raw = [_clip(id="a", view_count=5), _clip(id="b", view_count=500, vod_offset=10), _clip(id="c", view_count=0)]
    assert [c.clip_id for c in match_clips(raw, "123", min_views=1)] == ["b", "a"]


def _quiet_chat(duration: int, per_10s: int = 3) -> list[ChatMessage]:
    msgs = []
    for t in range(0, duration, 10):
        for k in range(per_10s):
            msgs.append(ChatMessage(t_s=t + k, user=f"u{(t // 10 + k) % 40}", text="hi"))
    return msgs


def _burst(at: float, n: int, text: str = "KEKW") -> list[ChatMessage]:
    return [ChatMessage(t_s=at + i * 0.2, user=f"b{i}", text=text) for i in range(n)]


def test_spike_is_found_against_the_streams_own_baseline_and_shifted_earlier() -> None:
    msgs = _quiet_chat(1800) + _burst(900.0, 30)
    spikes = detect_spikes(clean_messages(msgs, bots=[], rules=RULES), 1800, RULES)
    assert spikes, "a 30-message laugh burst over a 3-per-10s chat is a spike"
    top = spikes[0]
    assert 895 <= top.peak_s <= 905
    assert top.laugh >= 25
    # chat lags 5-25 s: the moment is placed before the spike
    assert top.start_s == pytest.approx(top.bins[0] - RULES.lag_max_s)
    assert top.end_s <= top.bins[-1] + RULES.chat_bin_s - RULES.lag_min_s + 1e-9
    assert top.end_s <= top.peak_s + RULES.chat_bin_s


def test_busy_chat_needs_a_bigger_burst() -> None:
    busy = _quiet_chat(1800, per_10s=40)
    assert not detect_spikes(busy + _burst(900.0, 8, "hi"), 1800, RULES)


def test_one_spammer_and_bots_and_copypasta_are_not_a_spike() -> None:
    base = _quiet_chat(1800)
    spam = [ChatMessage(t_s=900 + i * 0.1, user="spammer", text=f"KEKW {i}") for i in range(60)]
    bots = [ChatMessage(t_s=900 + i * 0.1, user="nightbot", text="follow the socials") for i in range(60)]
    pasta = [ChatMessage(t_s=900 + i * 0.1, user=f"p{i % 2}", text="same copy paste") for i in range(60)]
    cleaned = clean_messages(base + spam + bots + pasta, bots=["Nightbot"], rules=RULES)
    assert not [m for m in cleaned if m.user == "nightbot"]
    assert sum(1 for m in cleaned if m.text == "same copy paste") == 2
    assert not detect_spikes(cleaned, 1800, RULES), "few distinct chatters: never a spike"


def test_recording_gaps_are_neither_spikes_nor_baseline() -> None:
    msgs = _quiet_chat(1800) + _burst(900.0, 30)
    assert not detect_spikes(msgs, 1800, RULES, gaps=[(880.0, 960.0)])


def test_message_kinds() -> None:
    assert classify("KEKW KEKW", RULES).laugh
    assert classify("LOL that was dumb", RULES).laugh  # words match case-insensitively
    assert classify("???", RULES).question
    assert not classify("what? no", RULES).question
    assert classify("https://clips.twitch.tv/AbcDef", RULES).clip
    assert classify("Pog", RULES).hype


def test_load_chat_puts_messages_on_the_vod_timeline(tmp_path: Path) -> None:
    start = datetime(2026, 11, 24, 20, 0, tzinfo=UTC)
    path = tmp_path / "c.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for ts, m in ((start.timestamp() * 1000 + 61_500, "KEKW"), (start.timestamp() * 1000 - 5_000, "early")):
            fh.write(json.dumps({"ts": ts, "u": "1", "m": m}) + "\n")
        fh.write("not json\n")
    msgs = load_chat(path, start)
    assert [(m.t_s, m.text) for m in msgs] == [(61.5, "KEKW")]


def test_crowd_merge_scores_and_found_by() -> None:
    clips = [
        ViewerClip("c1", 100, 130, 5000, "huge fail"),
        ViewerClip("c2", 110, 140, 200),
        ViewerClip("c3", 2000, 2030, 3),
    ]
    spikes = detect_spikes(_quiet_chat(3600) + _burst(150.0, 40), 3600, RULES)
    cands = merge_crowd(clips, spikes, RULES, duration_s=3600)
    top = cands[0]
    assert top.found_by == "crowd"  # clips and chat agree
    assert top.start_s <= 100
    assert top.end_s >= 130
    assert top.score > 90
    lone = next(c for c in cands if c.start_s >= 2000)
    assert lone.found_by == "crowd_clips"
    assert lone.score < top.score
    assert "5,000 views" in top.evidence()
    assert "chat x" in top.evidence()


def test_crowd_moments_never_grow_past_max_span() -> None:
    clips = [ViewerClip(f"c{i}", 100 + i * 20, 130 + i * 20, 10) for i in range(10)]
    cands = merge_crowd(clips, [], RULES, duration_s=3600)
    assert all(c.end_s - c.start_s <= RULES.max_span_s for c in cands)
    assert len(cands) > 1


def _spike(z: float) -> ChatSpike:
    return ChatSpike(peak_s=0, start_s=0, end_s=20, z=z, messages=50, unique=40, laugh=10, hype=0, question=0,
                     clip_links=0, baseline=5.0)  # fmt: skip


def test_crowd_score_combines_both_signals() -> None:
    clip = ViewerClip("c", 0, 30, 100)
    assert crowd_score([clip], [], top_views=100, rules=RULES) == 100.0
    assert crowd_score([], [], top_views=1, rules=RULES) == 0.0
    quarter = ViewerClip("q", 0, 30, 25)  # (25/100) ** 0.5 = 0.5
    assert crowd_score([quarter], [], top_views=100, rules=RULES) == pytest.approx(50.0, abs=0.1)
    assert crowd_score([], [_spike(RULES.chat_full_z)], top_views=100, rules=RULES) == 100.0
    both = crowd_score([quarter], [_spike(5.25)], top_views=100, rules=RULES)  # 0.5 clips, 0.5 chat
    assert both == pytest.approx(75.0, abs=0.1)


def test_weak_crowd_evidence_never_scores_as_strong() -> None:
    """2026-12-16: a 50-view clip on a 5,000-view stream plus a spike that barely counts was scoring ~63 (log ratio,
    z/8); it now stays far under the bar a moment needs (64 at 70/30 and min_score 75)."""
    weak = ViewerClip("w", 0, 30, 50)
    assert crowd_score([weak], [_spike(RULES.chat_min_z + 0.5)], top_views=5000, rules=RULES) < 20
    assert _spike(RULES.chat_min_z).strength(RULES.chat_min_z, RULES.chat_full_z) == 0.0
    assert _spike(1.0).strength(RULES.chat_min_z, RULES.chat_full_z) == 0.0
    assert _spike(20.0).strength(RULES.chat_min_z, RULES.chat_full_z) == 1.0


def test_more_viewers_clipping_one_moment_adds_up() -> None:
    one = [ViewerClip("a", 0, 30, 400)]
    three = one + [ViewerClip("b", 5, 35, 400), ViewerClip("c", 10, 40, 400)]
    assert crowd_score(three, [], top_views=1600, rules=RULES) > crowd_score(one, [], top_views=1600, rules=RULES)


def test_excluded_footage_never_takes_a_slot() -> None:
    """Off-game hype used to fill the max_candidates slots before exclusion; now it is left out first."""
    rules = RULES.model_copy(update={"max_candidates": 5})
    off = [ViewerClip(f"off{i}", i * 200.0, i * 200.0 + 30, 5000) for i in range(10)]  # 0-2000 s: off game
    on = [ViewerClip(f"on{i}", 3000 + i * 200.0, 3030 + i * 200.0, 500) for i in range(3)]
    cands = merge_crowd(off + on, [], rules, duration_s=4000, exclude=[(0.0, 2500.0)])
    assert len(cands) == 3
    assert all(c.start_s >= 3000 for c in cands)
    assert cands[0].score == pytest.approx(100 * (500 / 5000) ** 0.5, abs=0.1)  # the bar is still the whole stream
    assert len(merge_crowd(off + on, [], rules, duration_s=4000, cap=False)) == 13


def test_skim_adds_only_moments_the_crowd_missed() -> None:
    crowd = merge_crowd([ViewerClip("c", 100, 130, 10)], [], RULES, duration_s=3600)
    out = add_skim(crowd, [(105, 125, "same"), (500, 520, "quiet glitch"), (900, 920, "x")], limit=1)
    skims = [c for c in out if c.origin == "skim"]
    assert [(c.start_s, c.found_by, c.score) for c in skims] == [(500, "skim", 0.0)]
