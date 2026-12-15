"""Purge source media (ARCHITECTURE §4.1, PRD F2): delete a source's file 7 days after all its candidates are terminal.

Scheduled daily at 03:30 America/New_York by the worker (Phase 1 D / Phase 2): `purge_sources(session, settings)`.

A candidate is done when its own state is terminal, or when it has clips and every clip is terminal (the candidate row
can stay RENDERED while its clip moves on). Terminal states: QA_FAILED, REJECTED, PUBLISHED, EXPIRED. The 7 days
(`retention.source_days_after_terminal`) run from the latest terminal `events` row of those candidates and clips.

Sources with no candidates are purged only when they can never produce one (FAILED, or RANKED with nothing kept),
7 days after their last source event. Sources still in the pipeline are never touched.

Only files inside `media_dir` are deleted. The row keeps its sha256 (and the transcript is kept); status becomes
PURGED with `purged_at` set.

moments-v2: whole VODs are tens of GB, so the nightly run also calls `purge_if_done` for every RANKED source: the
file is deleted as soon as nothing is pending (every candidate terminal, or rendered with every clip terminal: nothing
awaiting review, approval or publishing, and no unrendered candidate). Unrendered candidates expire 3 days after
ranking (pipeline.CANDIDATE_TTL). FAILED sources keep their file for `cf source retry`; the 7-day purge stays as the
backstop for them.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import CandidateRow, ClipRow, EventRow, SourceRow, utcnow
from clipforge.ingest.models import set_source_status
from clipforge.schemas import ClipState, SourceStatus

log = logging.getLogger(__name__)

TERMINAL: frozenset[ClipState] = frozenset(
    {ClipState.QA_FAILED, ClipState.REJECTED, ClipState.PUBLISHED, ClipState.EXPIRED}
)
NO_CANDIDATE_TERMINAL: frozenset[SourceStatus] = frozenset({SourceStatus.FAILED, SourceStatus.RANKED})


def _latest_event(
    session: Session, entity: str, ids: list[int], states: frozenset[ClipState] | None
) -> datetime | None:
    if not ids:
        return None
    q = select(func.max(EventRow.at)).where(EventRow.entity == entity, EventRow.entity_id.in_([str(i) for i in ids]))
    if states is not None:
        q = q.where(EventRow.to_state.in_([s.value for s in states]))
    return session.scalar(q)


def done_since(session: Session, source: SourceRow) -> datetime | None:
    """When the source's last candidate became terminal, or None if some candidate is still in play."""
    candidates = list(session.scalars(select(CandidateRow).where(CandidateRow.source_id == source.id)))
    if not candidates:
        if source.status not in NO_CANDIDATE_TERMINAL:
            return None
        return _latest_event(session, "source", [source.id], None) or source.created_at

    fallback: list[datetime] = []
    done_candidate_ids: list[int] = []
    clip_ids: list[int] = []
    for cand in candidates:
        clips = list(session.scalars(select(ClipRow).where(ClipRow.candidate_id == cand.id)))
        if cand.state in TERMINAL:
            done_candidate_ids.append(cand.id)
            fallback.append(cand.created_at)
        elif clips and all(c.state in TERMINAL for c in clips):
            clip_ids.extend(c.id for c in clips)
            fallback.extend(c.rendered_at for c in clips)
        else:
            return None
    stamps = [
        t
        for t in (
            _latest_event(session, "candidate", done_candidate_ids, TERMINAL),
            _latest_event(session, "clip", clip_ids, TERMINAL),
        )
        if t is not None
    ]
    return max(stamps) if stamps else max(fallback)


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _delete(session: Session, settings: Settings, source: SourceRow, now: datetime, why: str) -> bool:
    path = Path(source.local_path or "")
    if not _inside(path, settings.media_dir):
        log.error("refusing to purge source %s: %s is outside the media dir", source.id, path)
        return False
    path.unlink(missing_ok=True)
    old_path = source.local_path
    source.local_path = None
    source.purged_at = now
    set_source_status(session, source, SourceStatus.PURGED, detail=f"deleted {old_path} ({why})")
    log.info("purged source %s (%s, %s)", source.id, old_path, why)
    return True


def purge_if_done(session: Session, settings: Settings, source_id: int, *, now: datetime | None = None) -> bool:
    """Delete one source's file now if nothing is pending on it (see module docstring). True if deleted."""
    source = session.get(SourceRow, source_id)
    if source is None or source.status is SourceStatus.PURGED or not source.local_path:
        return False
    if source.status is not SourceStatus.RANKED:  # still in the pipeline, or FAILED (kept for `cf source retry`;
        return False  # the 7-day purge removes it)
    if done_since(session, source) is None:
        return False
    return _delete(session, settings, source, now or utcnow(), "nothing pending")


def purge_sources(session: Session, settings: Settings, *, now: datetime | None = None) -> list[int]:
    """Delete eligible source files; return the purged source ids."""
    now = now or utcnow()
    keep = timedelta(days=settings.app.retention.source_days_after_terminal)
    purged: list[int] = []
    rows = session.scalars(
        select(SourceRow).where(SourceRow.status != SourceStatus.PURGED, SourceRow.local_path.is_not(None))
    ).all()
    for source in rows:
        since = done_since(session, source)
        if since is None or now - since < keep:
            continue
        if _delete(session, settings, source, now, f"{keep.days} days after the last decision"):
            purged.append(source.id)
    return purged


ACTIVE_CLIP_STATES: frozenset[ClipState] = frozenset(ClipState) - TERMINAL


def purge_clip_files(session: Session, settings: Settings, *, now: datetime | None = None) -> int:
    """Delete rendered clip files (`media/clips/**`: .mp4, .preview.mp4, .ass, .manifest.json) not modified for
    `retention.clip_days`, unless they belong to a clip still in play (rendered, approved, scheduled: awaiting
    review or publishing). Published, rejected, expired and QA-failed clips are done with; leftovers of re-renders
    and failed renders have no clip at all. Empty folders are removed. Returns the number of files deleted.
    (2026-12-14: the setting existed but nothing enforced it; 147 files since 24 Nov.)"""
    now = now or utcnow()
    root = settings.media_dir / "clips"
    if not root.is_dir():
        return 0
    cutoff = (now - timedelta(days=settings.app.retention.clip_days)).timestamp()
    in_play = {
        Path(p).with_suffix("").resolve()
        for p in session.scalars(select(ClipRow.path).where(ClipRow.state.in_(list(ACTIVE_CLIP_STATES))))
    }
    deleted = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.stat().st_mtime > cutoff:
            continue
        stem = path.resolve()
        while stem.suffix:  # clip_5.preview.mp4 / clip_5.manifest.json -> clip_5
            stem = stem.with_suffix("")
        if stem in in_play:
            continue
        path.unlink(missing_ok=True)
        deleted += 1
    for folder in sorted((d for d in root.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
        with suppress(OSError):
            folder.rmdir()  # only when empty
    if deleted:
        log.info("deleted %d rendered clip file(s) older than %d days", deleted, settings.app.retention.clip_days)
    return deleted
