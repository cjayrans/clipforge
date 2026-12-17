"""`cf report picks [--since 3d] [--source ID]`: why the finder picked what it sent for review (read-only).

For each source ranked in the window: the finder's own summary of the run (viewer clips, chat messages, spikes,
candidates watched and dropped by gate, off-game notes; the RANKED event's detail), then every candidate it kept with
its review outcome, final / crowd / Gemini scores, who found it, where it is in the VOD, the crowd evidence and what
Gemini saw. The footer compares the crowd and Gemini scores of clips Carson approved with the ones he rejected, over all
history: the signal that separates them is the one the profile `blend` should trust (2026-12-16).
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import CampaignRow, CandidateRow, ClipRow, EventRow, SourceRow, utcnow
from clipforge.schemas import ClipState
from clipforge.track.gaps_report import parse_since

APPROVED = frozenset({ClipState.APPROVED, ClipState.SCHEDULED, ClipState.PUBLISHED})
TEXT_MAX = 220


def vod_time(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _short(text: str, n: int = TEXT_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def outcome(session: Session, cand: CandidateRow) -> ClipState:
    """The review outcome: the latest clip's state, else the candidate's own (not rendered yet, expired)."""
    clip = session.scalars(select(ClipRow).where(ClipRow.candidate_id == cand.id).order_by(ClipRow.id.desc())).first()
    return clip.state if clip is not None else cand.state


def _num(x: float | None) -> str:
    return "-" if x is None else f"{x:.0f}"


def candidate_lines(session: Session, cand: CandidateRow) -> list[str]:
    head = (
        f"  #{cand.id} [{outcome(session, cand).value}] score {cand.score} · crowd {_num(cand.crowd_score)} · "
        f"Gemini {_num(cand.watched_score)} · found by {cand.found_by or '?'} · "
        f"{vod_time(cand.start_s)}-{vod_time(cand.end_s)} ({cand.end_s - cand.start_s:.0f}s)"
    )
    lines = [head]
    evidence = (cand.crowd_json or {}).get("evidence") if isinstance(cand.crowd_json, dict) else None
    lines.append(f"      crowd: {_short(str(evidence)) if evidence else 'none recorded'}")
    gemini = cand.gemini_json if isinstance(cand.gemini_json, dict) else {}
    seen = str(gemini.get("what_happens") or cand.reasons or "")
    if seen:
        lines.append(f"      Gemini saw: {_short(seen)}")
    return lines


def _ranked_event(session: Session, source_id: int) -> EventRow | None:
    """The latest ranking run's event: a source re-enters RANKED for other reasons too (facecam detection), so the
    one carrying the finder summary wins."""
    rows = session.scalars(
        select(EventRow)
        .where(EventRow.entity == "source", EventRow.entity_id == str(source_id), EventRow.to_state == "ranked")
        .order_by(EventRow.id.desc())
    ).all()
    return next((e for e in rows if "candidate(s)" in (e.detail or "")), rows[0] if rows else None)


@dataclass
class Side:
    label: str
    crowd: list[float]
    watched: list[float]
    final: list[float]

    def line(self) -> str:
        def mean(xs: Sequence[float]) -> str:
            return f"{statistics.fmean(xs):.0f}" if xs else "-"

        return (
            f"  {self.label:<9} n={len(self.final):<3} final {mean(self.final):>3} · crowd {mean(self.crowd):>3} · "
            f"Gemini {mean(self.watched):>3}"
        )


def approval_split(session: Session) -> tuple[Side, Side]:
    """Crowd / Gemini / final scores of every crowd-finder clip that was approved vs rejected."""
    ok = Side("approved", [], [], [])
    no = Side("rejected", [], [], [])
    rows = session.execute(
        select(CandidateRow, ClipRow.state)
        .join(ClipRow, ClipRow.candidate_id == CandidateRow.id)
        .where(CandidateRow.crowd_score.is_not(None))
    ).all()
    for cand, state in rows:
        side = ok if state in APPROVED else no if state is ClipState.REJECTED else None
        if side is None:
            continue
        side.final.append(float(cand.score))
        side.crowd.append(float(cand.crowd_score or 0.0))
        if cand.watched_score is not None:
            side.watched.append(float(cand.watched_score))
    return ok, no


def report_picks(session: Session, settings: Settings, since: str = "3d", source_id: int | None = None) -> str:
    window = parse_since(since)
    tz = settings.app.tz
    q = select(CandidateRow).order_by(CandidateRow.source_id, CandidateRow.score.desc(), CandidateRow.id)
    if source_id is not None:
        q = q.where(CandidateRow.source_id == source_id)
    else:
        q = q.where(CandidateRow.created_at >= utcnow() - window)
    by_source: dict[int, list[CandidateRow]] = {}
    for cand in session.scalars(q):
        by_source.setdefault(cand.source_id, []).append(cand)

    scope = f"source {source_id}" if source_id is not None else f"the last {since}"
    out = [f"Finder picks, {scope}"]
    if not by_source:
        out.append("  no candidates")
    for sid, cands in by_source.items():
        src = session.get(SourceRow, sid)
        camp = session.get(CampaignRow, src.campaign_id) if src is not None else None
        ev = _ranked_event(session, sid)
        hours = (src.duration_s or 0) / 3600 if src is not None else 0.0
        ranked = f" · ranked {ev.at.astimezone(tz):%Y-%m-%d %H:%M %Z}" if ev is not None else ""
        out.append("")
        out.append(f"source {sid} · {camp.name if camp is not None else '?'} · {hours:.1f} h{ranked}")
        out.append(f"  run: {_short(ev.detail, 900) if ev is not None and ev.detail else 'no ranked event'}")
        for cand in cands:
            out.extend(candidate_lines(session, cand))

    ok, no = approval_split(session)
    out += ["", "Approved vs rejected (all crowd-finder clips; the signal that separates them deserves the weight):"]
    out += [ok.line(), no.line()]
    return "\n".join(out)
