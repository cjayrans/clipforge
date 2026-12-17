"""Text shown in Telegram: previews, /status, /queue, /costs. Plain text, read-only DB access."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipforge import costs, heartbeat
from clipforge.config import Settings
from clipforge.db import CandidateRow, ClipRow, CostRow, EveningRow, PostRow
from clipforge.publish.queries import lineage
from clipforge.publish.slots import plan_slots
from clipforge.schemas import ClipState, RenderManifest, Slot

LAYOUT_LABELS = {
    "stacked": "stacked (facecam top, gameplay below)",
    "crop": "crop (9:16 gameplay crop)",
    "fit": "fit (whole frame over blur)",
}


def _skipped_layouts(clip_path: str) -> str:
    """Why auto skipped better layouts (the "stacked: ..." / "crop: ..." parts of the manifest's layout_reason)."""
    try:
        manifest = RenderManifest.model_validate_json(
            Path(clip_path).with_suffix(".manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return ""
    parts = [p.strip() for p in manifest.layout_reason.split(";")]
    skipped = "; ".join(p for p in parts if p.startswith(("stacked:", "crop:")))
    return skipped[:240]


def layout_line(clip: ClipRow) -> str:
    name = clip.layout or "fit"
    line = f"Layout: {LAYOUT_LABELS.get(name, name)}"
    if clip.render_s is not None:
        line += f" | render {clip.render_s:.0f}s"
    return line


SCORE_LABELS = {"sendability": "send"}


def moment_line(cand: CandidateRow) -> str:
    """'Moment: blunder (found by both) | hook 8, arc 7, ...' (v1 rows show their four original scores)."""
    scores = cand.scores_json if isinstance(cand.scores_json, dict) else None
    if scores is None:
        old = {"reaction": cand.score_reaction, "event": cand.score_event, "setup": cand.score_setup}
        scores = {**old, "absurdity": cand.score_absurdity}
    parts = ", ".join(f"{SCORE_LABELS.get(k, k)} {v}" for k, v in scores.items() if v is not None)
    found = f" (found by {cand.found_by})" if cand.found_by else ""
    return f"Moment: {cand.archetype}{found} | {parts}"


def vision_line(vision: object) -> str:
    """'Frames: gameplay; event yes, payoff yes, reaction no. <note>' from the keyframe check, if one ran."""
    if not isinstance(vision, dict) or "scene" not in vision:
        return ""

    def yn(key: str) -> str:
        return "yes" if vision.get(key) else "no"

    note = str(vision.get("note") or "")[:120]
    line = (
        f"Frames: {vision['scene']}; event {yn('visible_event')}, payoff {yn('visible_payoff')}, "
        f"reaction {yn('reaction_visible')}"
    )
    return f"{line}. {note}".strip() if note else line


WHY_MAX = 300


def why_line(cand: CandidateRow) -> str:
    """'Score 84 · crowd 87 · Gemini 80 — viewer clip 3,412 views "..."; chat x6.2 baseline (...)': why the finder
    picked it. Empty for candidates without crowd data (older finders)."""
    if cand.crowd_score is None:
        return ""
    no_crowd = cand.found_by == "skim"  # too little crowd data on the VOD: judged on Gemini alone (2026-12-17)
    parts = [f"Score {cand.score}", "no crowd data" if no_crowd else f"crowd {cand.crowd_score:.0f}"]
    if cand.watched_score is not None:
        parts.append(f"Gemini {cand.watched_score:.0f}")
    line = " · ".join(parts)
    evidence = str((cand.crowd_json or {}).get("evidence") or "") if isinstance(cand.crowd_json, dict) else ""
    if evidence and evidence != "none":
        line += f" — {evidence}"
    return line if len(line) <= WHY_MAX else line[: WHY_MAX - 1] + "…"


def preview_caption(session: Session, settings: Settings, clip: ClipRow) -> str:
    """Caption under a review video, kept short (Carson, 2026-12-06): campaign, length, the hook, why the finder picked
    it (score and crowd evidence, one line; Carson 2026-12-16), and a warning line only when the ranker flagged
    something to check (never auto-rejected). The other scoring details stay in the database (`moment_line`,
    `vision_line`, `layout_line` for /status and reports)."""
    lin = lineage(session, clip)
    cand = lin.candidate
    lines = [f"{lin.campaign.name} · {clip.duration_s:.0f} sec"]
    if cand.hook:
        lines.append(f'Text on screen: "{cand.hook}"')
    why = why_line(cand)
    if why:
        lines.append(why)
    flags = [str(f) for f in cand.review_flags or []]
    if flags:
        lines.append(f"Watch it first: flagged for possible {', '.join(flags)} content.")
    lines.append("Approve = post it. Reject = drop it.")
    return "\n".join(lines)


def _counts(pairs: list[tuple[object, int]]) -> str:
    return ", ".join(f"{getattr(k, 'value', k)}={v}" for k, v in sorted(pairs, key=lambda kv: str(kv[0]))) or "none"


def status_text(session: Session, settings: Settings, now: datetime) -> str:
    day = now.astimezone(settings.app.tz).date()
    evening = session.get(EveningRow, day)
    tonight = (
        "not armed"
        if evening is None
        else "skipped"
        if evening.skipped
        else "armed"
        if evening.armed_at
        else "not armed"
    )
    paused = costs.is_paused(session)
    mtd = costs.month_to_date(session, settings.app, now=now)
    clips = [(s, n) for s, n in session.execute(select(ClipRow.state, func.count()).group_by(ClipRow.state)).all()]
    posts = [(s, n) for s, n in session.execute(select(PostRow.state, func.count()).group_by(PostRow.state)).all()]
    ages = []
    for name in ("worker", "bot"):
        age = heartbeat.age_s(settings.heartbeat_dir, name)
        ages.append(f"{name} {'never' if age is None else f'{age:.0f}s ago'}")
    return "\n".join(
        [
            f"Mode: {settings.publish_mode.value}",
            f"Tonight ({day}): {tonight}",
            f"Pipeline: {'PAUSED - ' + paused if paused else 'running'}",
            f"Spend: ${mtd:.2f} of ${settings.app.monthly_api_cap_usd:.2f}",
            f"Heartbeats: {', '.join(ages)}",
            f"Clips: {_counts(clips)}",
            f"Posts: {_counts(posts)}",
        ]
    )


def queue_text(session: Session, settings: Settings, now: datetime) -> str:
    day = now.astimezone(settings.app.tz).date()
    evening = session.get(EveningRow, day)
    slots = (
        [Slot.model_validate(s) for s in evening.slots_json]
        if evening is not None and evening.slots_json
        else plan_slots(settings.app, day)
    )
    lines = [f"Slots tonight ({day}):"]
    for slot in slots:
        label = "empty"
        if slot.clip_id is not None:
            clip = session.get(ClipRow, slot.clip_id)
            hook = lineage(session, clip).candidate.hook if clip is not None else None
            label = f"clip {slot.clip_id} - {hook or ''}".rstrip(" -")
        lines.append(f"  {slot.at.astimezone(settings.app.tz):%H:%M}  {label}")
    waiting = session.scalar(select(func.count()).select_from(ClipRow).where(ClipRow.state == ClipState.APPROVED)) or 0
    review = (
        session.scalar(select(func.count()).select_from(ClipRow).where(ClipRow.state == ClipState.PENDING_REVIEW)) or 0
    )
    lines.append(f"Approved, waiting for a slot: {waiting}")
    lines.append(f"Waiting for your review: {review}")
    return "\n".join(lines)


def costs_text(session: Session, settings: Settings, now: datetime) -> str:
    start = costs.month_start_utc(now, settings.app.tz)
    rows = session.execute(
        select(CostRow.service, CostRow.model, func.sum(CostRow.usd))
        .where(CostRow.at >= start)
        .group_by(CostRow.service, CostRow.model)
        .order_by(CostRow.service, CostRow.model)
    ).all()
    lines = [f"{service} {model}: ${usd:.4f}" for service, model, usd in rows] or ["no spend this month"]
    mtd = costs.month_to_date(session, settings.app, now=now)
    lines.append(f"Month to date: ${mtd:.2f} of ${settings.app.monthly_api_cap_usd:.2f}")
    return "\n".join(lines)
