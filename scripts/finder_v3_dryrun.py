# ruff: noqa: E501  (report table rows read best on one line)
"""finder-v3 dry run of the crowd + Gemini moment finder on one source, on a COPY of the live database.

Nothing is written to the live database except the run's cost rows (mirrored, so the monthly cap stays true). No
candidates, clips or posts are created anywhere. Run inside the clipforge image (it needs ffmpeg, yt-dlp, google-genai):

    python scripts/finder_v3_dryrun.py --source 2 --live-db /app/data/clipforge.db --out /shadow/report.md

CLIPFORGE_DATA_DIR must point at a scratch folder (the copy and the downloaded VOD go there).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

from sqlalchemy import func, select

from clipforge import costs
from clipforge.config import load_settings
from clipforge.db import CampaignRow, CostRow, SourceRow, make_engine, make_session_factory, session_scope
from clipforge.db.migrate import upgrade
from clipforge.ingest.twitch_helix import HelixClient
from clipforge.publish.queries import campaign_model
from clipforge.qa.probe import probe
from clipforge.rank.crowd.clips import fetch_viewer_clips
from clipforge.rank.crowd.finder import FinderRun, find_moments
from clipforge.rank.crowd.gemini_client import GeminiClient, GeminiError, VideoInput, estimate_input_tokens
from clipforge.rank.crowd.inputs import twitch_video_id
from clipforge.rank.crowd.media import cut, window_bounds
from clipforge.rank.moments import sorted_words
from clipforge.rank.profile import load_profile
from clipforge.rank.shadow import ShadowDeps, ShadowStats, _download_full, _mirror_costs, _stored_transcript, live_guard


def ts(t: float) -> str:
    t = int(round(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def md(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "/")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", type=int, help="Source id for the finder dry run.")
    ap.add_argument("--discover", action="store_true", help="Discovery dry run instead: check rules, join nothing.")
    ap.add_argument("--live-db", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    settings = load_settings()
    copy = settings.db_path
    copy.parent.mkdir(parents=True, exist_ok=True)
    src_con = sqlite3.connect(f"file:{args.live_db}?mode=ro", uri=True)
    dst_con = sqlite3.connect(copy)
    src_con.backup(dst_con)
    src_con.close()
    dst_con.close()
    upgrade(settings.database_url)  # the copy only: the live database is never migrated by branch code
    factory = make_session_factory(make_engine(settings.database_url))
    if args.discover:
        return discover(settings, factory, args)
    assert args.source is not None, "--source is required without --discover"
    with session_scope(factory) as s:
        after_id = int(s.scalar(select(func.coalesce(func.max(CostRow.id), 0))) or 0)
        source = s.get(SourceRow, args.source)
        assert source is not None, f"no source {args.source}"
        campaign = s.get(CampaignRow, source.campaign_id)
        assert campaign is not None
        camp_model = campaign_model(campaign)
    live_url = f"sqlite:///{args.live_db}"
    guard = live_guard(settings, live_url, factory, after_id)
    lines: list[str] = []
    timings: dict[str, float] = {}
    notes: list[str] = []
    started = time.monotonic()
    try:
        gemini = GeminiClient.from_settings(settings, factory)
    except GeminiError as exc:
        args.out.write_text(f"# finder-v3 dry run: not run\n\n{exc}\n", encoding="utf-8")
        print(exc)
        return 2
    scratch = settings.data_dir / "vod"
    scratch.mkdir(parents=True, exist_ok=True)
    stats = ShadowStats()
    t0 = time.monotonic()
    path = _download_full(settings, source, campaign, scratch, ShadowDeps(), stats)
    timings["download"] = time.monotonic() - t0
    duration = probe(path).duration_s
    profile = load_profile(campaign.moment_profile or "gta6-streamer")
    t0 = time.monotonic()
    helix = HelixClient.from_settings(settings)
    vid = twitch_video_id(source.url)
    clips = []
    if helix is None or vid is None:
        notes.append("no Twitch credentials or not a Twitch VOD: no viewer clips")
    else:
        vod = helix.video(vid)
        if vod is None:
            notes.append(f"VOD {vid} is no longer on Twitch: no viewer clips")
        else:
            clips = fetch_viewer_clips(helix, vod, min_views=profile.crowd.clip_min_views)
    timings["viewer clips (Helix)"] = time.monotonic() - t0
    notes.append("no chat recording exists for this VOD (recorded before the chat recorder): crowd = viewer clips only")
    transcript = _stored_transcript(factory, source.id)

    # count_tokens check on one real window: Gemini's own count vs the estimate the spend guard uses
    count_note = "not run"
    if clips:
        c = clips[0]
        a, b = window_bounds(c.start_s, c.end_s, profile.watch.context_s, duration)
        probe_path = cut(path, a, b, scratch / "count.mp4", height=settings.app.gemini.judge_height)
        video = VideoInput(duration_s=b - a, data=probe_path.read_bytes())
        g = settings.app.gemini
        counted = gemini.count_tokens(g.judge_model, video, "x", fps=g.judge_fps, resolution=g.judge_resolution)
        est = estimate_input_tokens(b - a, fps=g.judge_fps, resolution=g.judge_resolution, prompt_chars=1)
        count_note = f"window {b - a:.0f}s: count_tokens {counted:,} vs estimate {est:,} ({est / max(counted, 1):.2f}x)"

    try:
        with costs.extra_guard(guard), costs.for_source(source.id, "watch"):
            result, run = find_moments(
                client=gemini, source_id=source.id, src=path, duration_s=duration, campaign=camp_model,
                profile=profile, clips=clips, words=sorted_words(transcript), scratch=scratch / "tmp",
            )  # fmt: skip
    finally:  # even when the run fails: the live ledger must hold every cent spent (monthly cap)
        mirrored = _mirror_costs(factory, after_id, live_url)
        print(f"mirrored {mirrored} cost rows to the live ledger")
    timings.update({f"finder: {k}": v for k, v in run.stage_s.items()})
    total = time.monotonic() - started
    with session_scope(factory) as s:
        rows = s.scalars(select(CostRow).where(CostRow.id > after_id)).all()
        by_stage: dict[str, float] = defaultdict(float)
        for r in rows:
            by_stage[f"{r.service} {r.stage or ''} ({r.model})".strip()] += r.usd
    lines += render(run, result.candidates, profile.weights_version, duration, clips, timings, by_stage, total,
                    count_note, notes, mirrored, campaign.name, source.url)  # fmt: skip
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


def discover(settings, factory, args) -> int:  # type: ignore[no-untyped-def]
    """Discovery dry run on the copy: reads public pages, extracts and judges rules (Sonnet spend is real and is
    mirrored to the live ledger), writes nothing else anywhere and joins nothing."""
    from clipforge.discover.service import run_discovery

    with session_scope(factory) as s:
        after_id = int(s.scalar(select(func.coalesce(func.max(CostRow.id), 0))) or 0)
    guard = live_guard(settings, f"sqlite:///{args.live_db}", factory, after_id)
    t0 = time.monotonic()
    with costs.extra_guard(guard):
        report = run_discovery(settings, factory, dry_run=True)
    mirrored = _mirror_costs(factory, after_id, f"sqlite:///{args.live_db}")
    with session_scope(factory) as s:
        spent = float(s.scalar(select(func.coalesce(func.sum(CostRow.usd), 0.0)).where(CostRow.id > after_id)) or 0.0)
    text = report.markdown() + (
        f"\nWall time {(time.monotonic() - t0) / 60:.1f} min; Sonnet spend ${spent:.3f} "
        f"({mirrored} cost rows mirrored to the live ledger).\n"
    )
    args.out.write_text(text, encoding="utf-8")
    print(report.summary())
    return 0


def render(run: FinderRun, picks, weights, duration, clips, timings, by_stage, total, count_note, notes, mirrored,
           camp_name, url) -> list[str]:  # type: ignore[no-untyped-def]  # fmt: skip
    out = [
        f"# finder-v3 dry run: source 2 ({weights})",
        "",
        f"Campaign: {camp_name}. Source: {url} ({duration / 3600:.2f} h). Dry run on a copy of the live database: no "
        "candidates, clips or posts were written; only the cost rows were mirrored to the live ledger.",
        "",
        f"Crowd: {len(clips)} viewer clips of this VOD, no chat log. {len(run.crowd)} candidates "
        f"({sum(1 for c in run.crowd if c.origin == 'skim')} from the skim), {len(run.watched)} watched by Gemini, "
        f"{len(run.picks)} picked. Dropped: {run.dropped_counts() or 'none'}."
        + (f" Stopped early: {run.stopped}." if run.stopped else ""),
        "",
        "## Top 10",
        "",
        "Scores: final = 0.4 crowd + 0.6 watched (0-100); rubric hook arc arousal sendability clarity density (0-10).",
        "",
        "| # | window | final | crowd | watched | archetype | rubric | found by | viewer clip | judged by | what happens | crowd evidence | Gemini verdict |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for i, c in enumerate(picks[:10], 1):
        m = c.moment
        g = m.gemini or {}
        rubric = " ".join(
            str(m.scores.get(k, "?")) for k in ("hook", "arc", "arousal", "sendability", "clarity", "density")
        )
        verdict = (
            f"{'stranger gets it' if g.get('stranger_gets_it_2s') else 'needs context'}; "
            f"trigger: {md(g.get('setup') or '')[:40]} / payoff: {md(g.get('payoff') or '')[:50]}; {md(g.get('reason') or '')[:120]}"
            + (f"; flags {', '.join(m.review_flags)}" if m.review_flags else "")
        )
        out.append(
            f"| {i} | {ts(c.start_s)}-{ts(c.end_s)} ({c.end_s - c.start_s:.0f}s) | {c.score} | {m.crowd_score:.0f} | "
            f"{m.watched_score:.0f} | {m.archetype} | {rubric} | {m.found_by} | {clip_match(c, clips)} | "
            f"{g.get('judge_model') or '?'}{' (fallback)' if g.get('fallback') else ''} | {md(g.get('what_happens') or '')[:140]} | "
            f"{md(m.crowd_evidence)[:120]} | {verdict} |"
        )
    top = picks[:10]
    matched = sum(1 for c in top if clip_match(c, clips) != "no")
    out += [
        "",
        f"**Viewer clips:** {matched} of the top {len(top)} overlap a real viewer clip of this VOD "
        f"({sum(1 for c in top if 'crowd_clips' in str(c.moment.found_by))} were found from one; "
        f"{len(clips)} viewer clips in all).",
    ]
    out += watch_section(run)
    out += ["", "## Cost and time per stage", "", "| stage | wall time | cost |", "|---|---|---|"]
    for k, v in timings.items():
        out.append(f"| {k} | {v / 60:.1f} min | |")
    for k, v in sorted(by_stage.items()):
        out.append(f"| {k} | | ${v:.3f} |")
    out.append(f"| total | {total / 60:.1f} min | ${sum(by_stage.values()):.3f} |")
    out += ["", f"Token check: {count_note}.", f"Cost rows mirrored to the live ledger: {mirrored}.", ""]
    out += ["## Notes", ""] + [f"- {n}" for n in notes]
    if run.skim.failed:
        out += [f"- skim chunk failed: {f}" for f in run.skim.failed]
    return out


def clip_match(c, clips) -> str:  # type: ignore[no-untyped-def]
    """The viewer clip this pick overlaps most (views), or "no"."""
    best = None
    for v in clips:
        ov = min(c.end_s, v.end_s) - max(c.start_s, v.start_s)
        if ov > 0 and (best is None or ov > best[0]):
            best = (ov, v)
    return f"yes ({best[1].views} views, {best[0]:.0f}s overlap)" if best else "no"


def watch_section(run: FinderRun) -> list[str]:
    """Models used, fallbacks, timeouts and drops of the watch stage."""
    from collections import Counter

    judged = Counter(w.model for w in run.watched if w.model)
    fallbacks = [w for w in run.watched if w.fallback]
    attempts = sum(w.calls.attempts for w in run.watched)
    overloads = sum(w.calls.overloads for w in run.watched)
    timeouts = sum(w.calls.timeouts for w in run.watched)
    walls = sorted(w.wall_s for w in run.watched if w.wall_s)
    drops = Counter((w.dropped or "").split(":", 1)[0] for w in run.watched if w.dropped)
    out = ["", "## Watch stage: models, timeouts, drops", ""]
    out.append(f"- Candidates: {len(run.crowd)}; watched (an answer or a drop): {len(run.watched)}.")
    out.append("- Judged by: " + (", ".join(f"{m} {n}" for m, n in judged.most_common()) or "none") + ".")
    out.append(
        f"- Fallbacks: {len(fallbacks)} (" + ("; ".join(sorted({w.fallback or "" for w in fallbacks})) or "none") + ")."
    )
    out.append(f"- Gemini attempts {attempts}: {overloads} overloaded (503) replies, {timeouts} client timeouts.")
    if walls:
        out.append(f"- Time per candidate: median {walls[len(walls) // 2]:.0f}s, max {walls[-1]:.0f}s.")
    out.append("- Drops: " + (", ".join(f"{k} {v}" for k, v in drops.most_common()) or "none") + ".")
    errs = Counter(
        w.dropped
        for w in run.watched
        if w.dropped and w.dropped.split(":", 1)[0] in ("gemini", "watch_timeout", "media")
    )
    for reason, n in errs.most_common(8):
        out.append(f"  - {n} x {md(reason)[:160]}")
    gates = Counter(
        w.dropped.split(" (", 1)[0]
        for w in run.watched
        if w.dropped and w.dropped.split(":", 1)[0] in ("skip_rules", "window", "min_score")
    )
    for reason, n in gates.most_common(12):
        out.append(f"  - {n} x {md(reason)[:120]}")
    return out


if __name__ == "__main__":
    sys.exit(main())
