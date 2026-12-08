"""Which parts of a stream were the campaign's game (streamers by game, 2026-12-08)."""

from __future__ import annotations

from clipforge.rank.crowd import games
from clipforge.rank.crowd.clips import ViewerClip, match_clips

T = 1_700_000_000.0  # VOD start (unix seconds)


def clip(start: float, game: str, length: float = 30.0) -> ViewerClip:
    return ViewerClip(clip_id=f"{start}", start_s=start, end_s=start + length, views=10, game_id=game)


def test_note_game_appends_only_changes() -> None:
    t = games.note_game([], T, "Just Chatting")
    t = games.note_game(t, T + 60, "Just Chatting")
    t = games.note_game(t, T + 120, "Grand Theft Auto VI")
    assert t == [[T, "Just Chatting"], [T + 120, "Grand Theft Auto VI"]]


def test_timeline_spans_run_until_the_next_category_or_the_end() -> None:
    timeline = [[T + 60, "Just Chatting"], [T + 1800, "grand theft auto vi"], [T + 5400, "Fortnite"],
                [T + 7200, "Grand Theft Auto VI"]]  # fmt: skip
    spans = games.spans_from_timeline(timeline, "Grand Theft Auto VI", origin_ts=T, duration_s=9000)
    assert spans == [(1800.0, 5400.0), (7200.0, 9000.0)]
    # before the first entry the category is unknown: not counted as the game
    assert games.off_game(spans, 9000) == [(0.0, 1800.0), (5400.0, 7200.0)]


def test_clip_spans_pad_around_game_clips_and_stop_halfway_to_other_games() -> None:
    clips = [clip(1000, "jc"), clip(2000, "gta"), clip(2100, "gta"), clip(2400, "fn"), clip(9000, "")]
    spans = games.spans_from_clips(clips, "gta", duration_s=10_000)
    # 2000-300 = 1700 (the JC clip at 1000-1030 is further than halfway), then halfway to the Fortnite clip at 2400
    assert spans == [(1700.0, (2130.0 + 2400.0) / 2)]


def test_game_spans_prefers_the_timeline_and_knows_nothing_without_data() -> None:
    timeline = [[T, "Grand Theft Auto VI"]]
    spans, how = games.game_spans(game="Grand Theft Auto VI", game_id="gta", duration_s=600, timeline=timeline,
                                  origin_ts=T, clips=[clip(0, "fn")])  # fmt: skip
    assert spans == [(0.0, 600.0)]
    assert "recorded category" in how
    spans, how = games.game_spans(game="Grand Theft Auto VI", game_id="gta", duration_s=600, clips=[clip(0, "")])
    assert spans == []
    assert "no category data" in how


def test_viewer_clips_carry_their_category() -> None:
    raw = [{"id": "a", "video_id": "v", "vod_offset": 10, "duration": 20, "view_count": 5, "game_id": "123"}]
    assert match_clips(raw, "v")[0].game_id == "123"


def test_the_finder_never_looks_outside_the_game() -> None:
    """pipeline._off_game: the VOD spans that are excluded from moment finding for a `twitch_game` campaign."""
    from datetime import UTC, datetime

    from clipforge.ingest.twitch_helix import Vod
    from clipforge.pipeline import Pipeline
    from clipforge.rank.crowd.inputs import CrowdInputs

    start = datetime.fromtimestamp(T, UTC)
    vod = Vod(video_id="v", url="https://www.twitch.tv/videos/v", login="s", title="t", created_at=start,
              duration_s=3600, stream_id="x", user_id="1")  # fmt: skip
    inputs = CrowdInputs(vod=vod)
    timeline = [[T, "Just Chatting"], [T + 1200, "Grand Theft Auto VI"]]
    off, how = Pipeline._off_game("Grand Theft Auto VI", None, inputs, timeline, 3600)
    assert off == [(0.0, 1200.0)]
    assert "40 min" in how
    off, how = Pipeline._off_game("Grand Theft Auto VI", None, inputs, [[T, "Just Chatting"]], 3600)
    assert off is None  # none of it was the game: the source is not ranked
