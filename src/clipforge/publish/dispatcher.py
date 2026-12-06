"""Evening dispatcher: slot assignment, gated publishing, status polling (docs/ARCHITECTURE.md §4.7, PRD F8/F9).

Entry points (called by the worker every 30 s):
- `dispatch_due_slots(session, settings, now, *, client=None) -> list[PublishResult]`
- `poll_pending_posts(session, settings, now, *, client=None) -> list[PublishResult]`

Gates, in order, for every post (COMPLIANCE.md):
  #6 the evening is armed (else nothing publishes; at the first slot an unarmed evening is marked skipped),
  #5 a fresh operator approval exists (`compliance.assert_human_approved` against `clip.rendered_at`),
  #9 platform allowed for the campaign and the account (`compliance.allowed_platforms`; private mode drops Instagram),
  #7 one post per clip per platform (`compliance.assert_unique_post`, plus DB unique constraints),
  #2 caption normalized to start with '#ad' (inside `upload_post.build_payload`), #4/#8 inside the payload builder.

Crash safety: the post row (request_id = post id) is committed as PUBLISHING *before* the HTTP call. A post left
PUBLISHING without an Upload-Post reference is re-sent by `poll_pending_posts` with the same request id (idempotent
at Upload-Post), but only after the gates are re-checked, and it is failed after `GIVE_UP_AFTER`.

Clips are assigned to slots lazily, only on an armed evening, because approvals continue until just before the first
slot. Assignment moves APPROVED -> SCHEDULED; releasing a clip moves it back to APPROVED (it rolls to the next
evening). All state changes go through `db.transition()`.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.compliance import (
    ComplianceError,
    ExistingPost,
    allowed_platforms,
    assert_campaign_rules,
    assert_evening_armed,
    assert_human_approved,
    assert_slot_in_window,
    assert_unique_post,
    normalize_caption,
)
from clipforge.config import AccountSet, Settings
from clipforge.db import (
    CandidateRow,
    ClipRow,
    EveningRow,
    EventRow,
    PostRow,
    SourceRow,
    SubmissionRow,
    record_event,
    transition,
)
from clipforge.db.transitions import Actor
from clipforge.publish.queries import Lineage, approvals_for, campaign_model, caption_for, lineage
from clipforge.publish.slots import (
    QueuedClip,
    assign_clips,
    due_slots,
    first_slot_at,
    missed_slots,
    plan_slots,
)
from clipforge.publish.upload_post import UploadPostClient, UploadPostError, interpret_status
from clipforge.review import alerts
from clipforge.schemas import (
    Campaign,
    CampaignStatus,
    ClipState,
    Evening,
    Platform,
    PostState,
    PublishMode,
    PublishRequest,
    PublishResult,
    RenderManifest,
    Slot,
    hosted_on,
)

log = logging.getLogger(__name__)

# Per ARCHITECTURE §4.7: poll for a post URL for up to 10 minutes (TikTok URLs can take ~3 min).
GIVE_UP_AFTER = timedelta(minutes=10)
# Upload-Post itself reports a platform upload as queued/processing: give it longer before we call it stuck. Its own
# docs fail a job after an hour without activity (https://docs.upload-post.com/api/upload-status).
IN_PROGRESS_GIVE_UP_AFTER = timedelta(hours=1)
# A completed upload without a post URL: TikTok releases the public post ID after moderation, "can take hours"
# (the status warning, observed 2026-11-24). We keep polling and only alert when it still has not come after this.
URL_ALERT_AFTER = timedelta(hours=24)
URL_POLL_FAST_FOR = timedelta(minutes=30)  # poll on every tick while the submission deadline may still be open
URL_POLL_EVERY = timedelta(minutes=5)  # then every few minutes
URL_POLL_SLOW_EVERY = timedelta(hours=1)  # and hourly once overdue
POLL_TICK_S = 30  # the url_poller job runs every 30 s (scheduler.worker)
# An unsent PUBLISHING post is re-sent only after this long, so the poller never races an upload still in progress.
RESEND_AFTER = timedelta(minutes=2)


# --------------------------------------------------------------------------------------------------
# Evening rows
# --------------------------------------------------------------------------------------------------


def _slots(row: EveningRow) -> list[Slot]:
    return [Slot.model_validate(s) for s in (row.slots_json or [])]


def _store_slots(row: EveningRow, slots: list[Slot]) -> None:
    row.slots_json = [s.model_dump(mode="json") for s in sorted(slots, key=lambda s: s.at)]


def evening_model(row: EveningRow | None, day: date, slots: list[Slot] | None = None) -> Evening:
    return Evening(
        date=day,
        armed_at=row.armed_at if row else None,
        skipped=row.skipped if row else False,
        slots=slots if slots is not None else (_slots(row) if row else []),
    )


def get_or_create_evening(session: Session, settings: Settings, day: date) -> EveningRow:
    """The evening row for `day`, with tonight's planned slots stored on it."""
    row = session.get(EveningRow, day)
    if row is None:
        row = EveningRow(date=day, slots_json=[])
        session.add(row)
    if not row.slots_json:
        _store_slots(row, plan_slots(settings.app, day))
    session.flush()
    return row


# --------------------------------------------------------------------------------------------------
# Queue and slot assignment
# --------------------------------------------------------------------------------------------------


def submission_page_problem(url: str) -> str | None:
    """Why a campaign's submission link cannot take a clip, or None. A contentrewards.com link must be the campaign's
    own page (/c/campaigns/<id>), not the directory a campaign was first seen in: a clip posted for it could never be
    submitted (2026-12-05)."""
    if hosted_on(url) != "contentrewards":
        return None
    if not urlsplit(url).path.startswith("/c/campaigns/"):
        return "its Content Rewards link is not a campaign page (not joined?)"
    return None


def approved_queue(session: Session, settings: Settings) -> list[QueuedClip]:
    """APPROVED clips with a fresh operator approval whose campaign is active and can take submissions."""
    queue: list[QueuedClip] = []
    for clip in session.scalars(select(ClipRow).where(ClipRow.state == ClipState.APPROVED)):
        if clip.account_set not in settings.app.account_sets:
            continue
        lin = lineage(session, clip)
        if lin.campaign.status is not CampaignStatus.ACTIVE:
            continue
        if submission_page_problem(lin.campaign.submission_url) is not None:
            continue
        try:
            approval = assert_human_approved(approvals_for(session, clip.id), clip.rendered_at)
        except ComplianceError:
            continue
        queue.append(QueuedClip(clip.id, lin.campaign.priority, approval.decided_at))
    return queue


def fill_slots(session: Session, settings: Settings, evening: EveningRow, now: datetime) -> list[Slot]:
    """Assign newly approved clips to empty future slots (APPROVED -> SCHEDULED). Only for an armed evening."""
    slots = _slots(evening)
    missed = {s.at for s in missed_slots(slots, now)}
    active = [s for s in slots if s.at not in missed]
    before = {s.clip_id for s in active if s.clip_id is not None}
    assigned = assign_clips(active, approved_queue(session, settings))
    for slot in assigned:
        if slot.clip_id is not None and slot.clip_id not in before:
            clip = session.get(ClipRow, slot.clip_id)
            if clip is not None and clip.state is ClipState.APPROVED:
                transition(session, clip, ClipState.SCHEDULED, detail=f"slot {slot.at.isoformat()}")
    merged = assigned + [s for s in slots if s.at in missed]
    _store_slots(evening, merged)
    session.flush()
    return sorted(merged, key=lambda s: s.at)


def _has_posts(session: Session, clip_id: int) -> bool:
    return session.scalar(select(PostRow.id).where(PostRow.clip_id == clip_id).limit(1)) is not None


def _release(session: Session, evening: EveningRow | None, clip: ClipRow, detail: str) -> None:
    """SCHEDULED -> APPROVED (rolls to the next evening) and empty its slot."""
    if clip.state is ClipState.SCHEDULED:
        transition(session, clip, ClipState.APPROVED, detail=detail)
    if evening is not None:
        _store_slots(
            evening, [Slot(at=s.at, clip_id=None if s.clip_id == clip.id else s.clip_id) for s in _slots(evening)]
        )


def _evenings_holding(session: Session, clip_id: int) -> list[EveningRow]:
    rows = session.scalars(select(EveningRow).where(EveningRow.skipped.is_(False))).all()
    return [r for r in rows if any(s.clip_id == clip_id for s in _slots(r))]


def release_clip(session: Session, clip: ClipRow, detail: str, *, actor: str = "system") -> None:
    """Public form of `_release` for callers outside the evening loop (a re-render of a SCHEDULED clip, Phase 2):
    SCHEDULED -> APPROVED and the clip is removed from every evening slot that holds it.

    Refuses a clip that already has a post row (its publishing has started; it can no longer be pulled back)."""
    if _has_posts(session, clip.id):
        raise ValueError(f"clip {clip.id} already has posts; it can no longer be released")
    if clip.state is ClipState.SCHEDULED:
        transition(
            session, clip, ClipState.APPROVED, actor="operator" if actor == "operator" else "system", detail=detail
        )
    for evening in _evenings_holding(session, clip.id):
        _release(session, evening, clip, detail)
    session.flush()


# Clip states that expire when their campaign is drained or ended (ARCHITECTURE §2). RENDERED is transient (QA runs
# right after render) and is caught by the next nightly sweep once it has moved on.
EXPIRABLE_CLIP_STATES = frozenset({ClipState.PENDING_REVIEW, ClipState.APPROVED, ClipState.SCHEDULED})


def expire_campaign_clips(session: Session, campaign_id: int, reason: str, *, actor: str = "system") -> int:
    """Expire every unpublished candidate and clip of a drained/ended campaign (CR-A5). Returns how many changed.

    CANDIDATE candidates and PENDING_REVIEW / APPROVED clips -> EXPIRED. A SCHEDULED clip is expired and removed from
    its slot only if no post exists for it yet (a clip already publishing is left for the dispatcher to finish; the
    dispatcher refuses inactive campaigns before any new post anyway). Every change writes an events row."""
    who = "operator" if actor == "operator" else "system"
    changed = 0
    source_ids = select(SourceRow.id).where(SourceRow.campaign_id == campaign_id)
    for cand in session.scalars(
        select(CandidateRow).where(CandidateRow.source_id.in_(source_ids), CandidateRow.state == ClipState.CANDIDATE)
    ):
        transition(session, cand, ClipState.EXPIRED, actor=who, detail=reason)
        changed += 1
    candidate_ids = select(CandidateRow.id).where(CandidateRow.source_id.in_(source_ids))
    clips = session.scalars(
        select(ClipRow)
        .where(ClipRow.candidate_id.in_(candidate_ids), ClipRow.state.in_(EXPIRABLE_CLIP_STATES))
        .order_by(ClipRow.id)
    ).all()
    for clip in clips:
        if clip.state is ClipState.SCHEDULED:
            if _has_posts(session, clip.id):
                continue
            for evening in _evenings_holding(session, clip.id):
                _store_slots(
                    evening,
                    [Slot(at=s.at, clip_id=None if s.clip_id == clip.id else s.clip_id) for s in _slots(evening)],
                )
        transition(session, clip, ClipState.EXPIRED, actor=who, detail=reason)
        changed += 1
    session.flush()
    return changed


def skip_evening(
    session: Session,
    evening: EveningRow,
    *,
    reason: str,
    actor: str = "system",
    alert: bool = True,
) -> None:
    """Mark the evening skipped and return its not-yet-published clips to the queue."""
    if evening.skipped:
        return
    was_armed = evening.armed_at is not None
    evening.skipped = True
    for slot in _slots(evening):
        if slot.clip_id is None:
            continue
        clip = session.get(ClipRow, slot.clip_id)
        if clip is not None and clip.state is ClipState.SCHEDULED and not _has_posts(session, clip.id):
            _release(session, evening, clip, f"evening skipped: {reason}")
    record_event(
        session,
        "evening",
        evening.date.isoformat(),
        "armed" if was_armed else "unarmed",
        "skipped",
        actor="operator" if actor == "operator" else "system",
        detail=reason,
    )
    if alert:
        alerts.raise_alert(session, alerts.EVENING_SKIPPED, evening.date.isoformat(), reason)
    session.flush()


# --------------------------------------------------------------------------------------------------
# Gates
# --------------------------------------------------------------------------------------------------


def _evening_for(session: Session, settings: Settings, at: datetime) -> Evening:
    day = at.astimezone(settings.app.tz).date()
    return evening_model(session.get(EveningRow, day), day)


def assert_may_publish(session: Session, clip: ClipRow, evening: Evening) -> None:
    """Invariants 6 then 5. Raises ComplianceError."""
    assert_evening_armed(evening)
    assert_human_approved(approvals_for(session, clip.id), clip.rendered_at)


def assert_campaign_rules_for(
    clip: ClipRow,
    candidate: CandidateRow,
    campaign: Campaign,
    platforms: Sequence[Platform],
    source_recorded_at: datetime | None = None,
    *,
    now: datetime | None = None,
) -> None:
    """Invariant 13 before publishing: the clip as it will go out (normalized captions, length, and for a campaign
    with an overlay its render manifest) against the campaign's rules. An overlay campaign whose clip has no readable
    manifest is refused."""
    manifest: RenderManifest | None = None
    if campaign.overlay is not None:
        try:
            manifest = RenderManifest.model_validate_json(
                Path(clip.path).with_suffix(".manifest.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise ComplianceError(13, f"render manifest of clip {clip.id} is missing or unreadable") from exc
    captions: dict[Platform, str] = {}
    for p in platforms:
        try:
            captions[p] = normalize_caption(caption_for(candidate, p), p, campaign)
        except ComplianceError:
            continue  # refused per platform below with its own alert (invariant 2), as before
    assert_campaign_rules(
        campaign, status=campaign.status, duration_s=clip.duration_s or 0.0, captions=captions, manifest=manifest,
        source_recorded_at=source_recorded_at, now=now,
    )  # fmt: skip


def _fail_post(session: Session, post: PostRow, error: str) -> None:
    post.error = error[:1000]
    transition(session, post, PostState.FAILED, detail=error[:300])
    alerts.raise_alert(session, alerts.PUBLISH_FAILED, post.id, f"{post.platform.value} post {post.id}: {error}")


def _ensure_submission(
    session: Session, settings: Settings, post: PostRow, campaign_id: int, published: datetime
) -> None:
    """One submission per post (invariant 7). The deadline counts from the PUBLISH time, not from learning the URL."""
    if session.scalar(select(SubmissionRow.id).where(SubmissionRow.post_id == post.id)) is None:
        session.add(
            SubmissionRow(
                post_id=post.id,
                campaign_id=campaign_id,
                deadline_at=published + timedelta(minutes=settings.app.submission_window_minutes),
            )
        )


def _go_live(
    session: Session,
    settings: Settings,
    post: PostRow,
    campaign_id: int,
    url: str,
    at: datetime,
    *,
    actor: Actor = "system",
    detail: str | None = None,
) -> None:
    """PUBLISHING -> LIVE with the post URL. A post that was already known to be published keeps its publish time."""
    post.post_url = url
    post.published_at = post.published_at or at
    transition(session, post, PostState.LIVE, actor=actor, detail=detail or url)
    _ensure_submission(session, settings, post, campaign_id, post.published_at)
    session.flush()


def _published_awaiting_url(
    session: Session, settings: Settings, post: PostRow, campaign_id: int, published_at: datetime | None, now: datetime
) -> None:
    """Upload-Post says the upload COMPLETED but gave no URL (TikTok has not released the post ID yet).

    The post stays PUBLISHING (we keep polling) but is marked published: `published_at` is set and the submission is
    opened now, so the 30-minute deadline counts from the publish time and the "SUBMIT NOW" notice can go out without
    a URL (review.evening). Idempotent. Raises one alert when the URL still has not arrived after `URL_ALERT_AFTER`.
    """
    if post.published_at is None:
        post.published_at = published_at or now
        record_event(
            session,
            "post",
            post.id,
            PostState.PUBLISHING.value,
            PostState.PUBLISHING.value,
            detail=f"published at {post.published_at.isoformat()}; the platform has not released the post URL yet",
        )
    _ensure_submission(session, settings, post, campaign_id, post.published_at)
    if now - post.published_at > URL_ALERT_AFTER and not _already_alerted(session, post, alerts.PUBLISH_UNKNOWN):
        alerts.raise_alert(
            session,
            alerts.PUBLISH_UNKNOWN,
            post.id,
            f"{post.platform.value} post {post.id} was published at {post.published_at:%Y-%m-%d %H:%M} UTC but the "
            f"platform has not released its URL after {URL_ALERT_AFTER}. Find it in the app and send "
            f"/posturl {post.id} <link>.",
        )
    session.flush()


def _already_alerted(session: Session, post: PostRow, kind: str) -> bool:
    return (
        session.scalar(
            select(EventRow.id).where(
                EventRow.entity == alerts.ALERT_ENTITY, EventRow.entity_id == str(post.id), EventRow.to_state == kind
            )
        )
        is not None
    )


def url_poll_due(post: PostRow, now: datetime) -> bool:
    """Throttle for published posts that still lack a URL: every tick for 30 min, then every 5 min, then hourly.

    Stateless: the worker ticks every `POLL_TICK_S`, and a tick is due when its 30-second slot number is a multiple of
    the period. Posts that are not yet known to be published are polled on every tick.
    """
    if post.published_at is None:
        return True
    age = now - post.published_at
    period = URL_POLL_SLOW_EVERY if age > URL_ALERT_AFTER else URL_POLL_EVERY if age > URL_POLL_FAST_FOR else None
    if period is None:
        return True
    slot = int(now.timestamp()) // POLL_TICK_S
    return slot % max(1, int(period.total_seconds() // POLL_TICK_S)) == 0


def _client_for(settings: Settings, client: UploadPostClient | None) -> UploadPostClient:
    return client if client is not None else UploadPostClient.from_settings(settings)


# --------------------------------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------------------------------


def _send_post(
    session: Session,
    settings: Settings,
    client: UploadPostClient,
    post: PostRow,
    lin: Lineage,
    campaign: Campaign,
    account: AccountSet,
    now: datetime,
) -> PublishResult | None:
    """Send one PUBLISHING post. Returns None when the outcome is still unknown or the post was failed locally."""
    request = PublishRequest(
        post_id=post.id,
        clip_id=lin.clip.id,
        platform=post.platform,
        upload_post_user=account.upload_post_user,
        video_path=lin.clip.path,
        caption=caption_for(lin.candidate, post.platform),
        youtube_title=lin.candidate.title,
        mode=settings.publish_mode,
    )
    try:
        result = client.publish(request, campaign, settings.app)
    except UploadPostError as exc:
        log.warning("post %s: outcome unknown (%s); will retry with the same request id", post.id, exc)
        if now - post.created_at > GIVE_UP_AFTER:
            _fail_post(session, post, f"Upload-Post unreachable for {GIVE_UP_AFTER}: {exc}")
        session.commit()
        return None
    except (ComplianceError, ValueError) as exc:
        _fail_post(session, post, f"refused before sending: {exc}")
        session.commit()
        return None
    if not result.accepted:
        _fail_post(session, post, result.error or "rejected by Upload-Post")
        session.commit()
        return result
    post.upload_post_job = result.upload_post_ref
    if settings.publish_mode is PublishMode.DRY_RUN and result.post_url:
        _go_live(session, settings, post, lin.campaign.id, result.post_url, now)
    session.commit()
    return result


def _account(settings: Settings, clip: ClipRow) -> AccountSet | None:
    return settings.app.account_sets.get(clip.account_set)


def _eligible_platforms(settings: Settings, campaign: Campaign, account: AccountSet) -> list[Platform]:
    platforms = allowed_platforms(campaign, account.platforms)  # invariant 9
    if settings.publish_mode is PublishMode.PRIVATE:
        platforms = [p for p in platforms if p is not Platform.INSTAGRAM]  # PRD F9
    return platforms


def _dispatch_slot(
    session: Session,
    settings: Settings,
    client: UploadPostClient,
    evening: EveningRow,
    slot: Slot,
    now: datetime,
) -> list[PublishResult]:
    clip = session.get(ClipRow, slot.clip_id) if slot.clip_id is not None else None
    if clip is None or clip.state is not ClipState.SCHEDULED:
        return []
    lin = lineage(session, clip)
    campaign = campaign_model(lin.campaign)
    account = _account(settings, clip)
    if campaign.status is not CampaignStatus.ACTIVE or account is None:
        transition(session, clip, ClipState.EXPIRED, detail="campaign inactive or unknown account set")
        _store_slots(
            evening, [Slot(at=s.at, clip_id=None if s.clip_id == clip.id else s.clip_id) for s in _slots(evening)]
        )
        alerts.raise_alert(session, alerts.CLIP_EXPIRED, clip.id, f"clip {clip.id} expired before publishing")
        return []
    try:
        assert_may_publish(session, clip, evening_model(evening, evening.date))
    except ComplianceError as exc:
        _release(session, evening, clip, str(exc))
        alerts.raise_alert(session, alerts.GATE_REFUSED, clip.id, f"clip {clip.id} not published: {exc}")
        return []
    platforms = _eligible_platforms(settings, campaign, account)
    try:
        assert_campaign_rules_for(clip, lin.candidate, campaign, platforms, lin.source.recorded_at, now=now)  # inv. 13
    except ComplianceError as exc:
        _release(session, evening, clip, str(exc))
        alerts.raise_alert(session, alerts.GATE_REFUSED, clip.id, f"clip {clip.id} not published: {exc}")
        return []
    if not platforms:
        transition(session, clip, ClipState.EXPIRED, detail="no eligible platform")
        alerts.raise_alert(session, alerts.CLIP_EXPIRED, clip.id, f"clip {clip.id} has no eligible platform")
        return []

    results: list[PublishResult] = []
    refused: set[Platform] = set()  # invariant 7 refusals are permanent: never retried on a later evening
    for platform in platforms:
        post = session.scalar(select(PostRow).where(PostRow.clip_id == clip.id, PostRow.platform == platform))
        if post is None:
            existing = [
                ExistingPost(p.clip_id, p.clip_sha256, p.platform)
                for p in session.scalars(select(PostRow).where(PostRow.platform == platform))
            ]
            try:
                assert_unique_post(clip.id, clip.sha256, platform, existing)  # invariant 7
            except ComplianceError as exc:
                alerts.raise_alert(session, alerts.GATE_REFUSED, clip.id, str(exc))
                refused.add(platform)
                continue
            post = PostRow(
                clip_id=clip.id, clip_sha256=clip.sha256, platform=platform, slot_at=slot.at, created_at=now,
                publish_mode=settings.publish_mode.value,  # recorded once, when the post is made
            )  # fmt: skip
            session.add(post)
            session.flush()
            post.request_id = str(post.id)
            transition(session, post, PostState.PUBLISHING, detail=f"slot {slot.at.isoformat()}")
            session.commit()  # durable before the HTTP call (crash safety)
        elif post.state is not PostState.PUBLISHING or post.upload_post_job:
            continue
        result = _send_post(session, settings, client, post, lin, campaign, account, now)
        if result is not None:
            results.append(result)

    posted = {p.platform for p in session.scalars(select(PostRow).where(PostRow.clip_id == clip.id))}
    if clip.state is ClipState.SCHEDULED:
        if not posted and refused >= set(platforms):
            # Every platform already has this clip or file (invariant 7): it can never publish, so stop re-queueing it.
            transition(session, clip, ClipState.EXPIRED, detail="already posted on every eligible platform")
            alerts.raise_alert(
                session, alerts.CLIP_EXPIRED, clip.id, f"clip {clip.id} expired: already posted on every platform"
            )
        elif posted and posted >= set(platforms) - refused:
            transition(session, clip, ClipState.PUBLISHED, detail=f"{len(posted)} post(s)")
    session.commit()
    return results


def dispatch_due_slots(
    session: Session, settings: Settings, now: datetime, *, client: UploadPostClient | None = None
) -> list[PublishResult]:
    """One dispatcher tick. Publishes the posts of every slot that is due on an armed evening."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    day = now.astimezone(settings.app.tz).date()
    row = session.get(EveningRow, day)
    slots = _slots(row) if row is not None and row.slots_json else plan_slots(settings.app, day)
    first = first_slot_at(slots)
    if first is None:
        return []

    if not evening_model(row, day, slots).armed:  # invariant 6
        if now >= first and not (row is not None and row.skipped):
            skip_evening(
                session,
                get_or_create_evening(session, settings, day),
                reason="not armed by the first slot; clips return to the queue",
            )
            session.commit()
        return []
    row = get_or_create_evening(session, settings, day)  # armed implies a row; make sure its slots are stored

    for slot in missed_slots(_slots(row), now):  # worker was down or slot passed: never publish late
        clip = session.get(ClipRow, slot.clip_id) if slot.clip_id is not None else None
        if clip is not None and clip.state is ClipState.SCHEDULED and not _has_posts(session, clip.id):
            _release(session, row, clip, "slot missed")
            alerts.raise_alert(
                session, alerts.SLOT_MISSED, clip.id, f"slot {slot.at.isoformat()} passed unpublished; clip re-queued"
            )

    fill_slots(session, settings, row, now)
    session.commit()
    results: list[PublishResult] = []
    active_client = _client_for(settings, client)
    for slot in due_slots(_slots(row), now):
        results.extend(_dispatch_slot(session, settings, active_client, row, slot, now))
    session.commit()
    return results


# --------------------------------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------------------------------


def poll_pending_posts(
    session: Session, settings: Settings, now: datetime, *, client: UploadPostClient | None = None
) -> list[PublishResult]:
    """Re-send posts left unsent after a crash and poll the status of accepted posts until they have a URL.

    A post that Upload-Post still reports as not started is failed with an alert after `GIVE_UP_AFTER`, one it reports
    as queued / processing after `IN_PROGRESS_GIVE_UP_AFTER`. A post whose upload COMPLETED but has no URL yet is
    never failed: it is marked published (see `_published_awaiting_url`) and polled until TikTok releases the URL.
    A post that already has a `upload_post_job` is only ever polled here, never re-sent (invariant 7).
    """
    active_client = _client_for(settings, client)
    results: list[PublishResult] = []
    pending = session.scalars(select(PostRow).where(PostRow.state == PostState.PUBLISHING).order_by(PostRow.id)).all()
    for post in pending:
        clip = session.get(ClipRow, post.clip_id)
        if clip is None:
            continue
        lin = lineage(session, clip)
        if post.upload_post_job is None:
            if now - post.created_at < RESEND_AFTER:
                continue  # the dispatcher may still be mid-upload; Idempotency-Key would dedupe, but do not race it
            at = post.slot_at or now
            try:
                assert_may_publish(session, clip, _evening_for(session, settings, at))
                window = settings.app.window_for(now.astimezone(settings.app.tz).date())
                assert_slot_in_window(now, window.start, window.end, settings.app.tz)  # #11 also for a late resend
            except ComplianceError as exc:
                _fail_post(session, post, f"not re-sent: {exc}")
                session.commit()
                continue
            account = _account(settings, clip)
            if account is None:
                _fail_post(session, post, "unknown account set")
                session.commit()
                continue
            result = _send_post(session, settings, active_client, post, lin, campaign_model(lin.campaign), account, now)
            if result is not None:
                results.append(result)
            continue
        if post.upload_post_job.startswith("dry-run-"):
            continue
        if not url_poll_due(post, now):
            continue
        try:
            status = active_client.get_status(post.upload_post_job)
        except UploadPostError as exc:
            log.warning("post %s: status poll failed (%s)", post.id, exc)
            continue
        outcome = interpret_status(status, post.platform)
        if outcome.kind == "live" and outcome.post_url:
            waited = post.published_at is not None  # the URL arrived after the post was known to be published
            at = post.published_at or outcome.published_at or now
            _go_live(session, settings, post, lin.campaign.id, outcome.post_url, at)
            if waited:
                alerts.raise_alert(
                    session,
                    alerts.POST_URL_READY,
                    post.id,
                    f"{post.platform.value} post {post.id}: the platform released the link: {outcome.post_url}",
                )
            results.append(
                PublishResult(
                    post_id=post.id,
                    platform=post.platform,
                    accepted=True,
                    post_url=outcome.post_url,
                    published_at=at,
                    upload_post_ref=post.upload_post_job,
                )
            )
        elif outcome.kind == "failed":
            _fail_post(session, post, outcome.error or "Upload-Post reported failure")
        elif outcome.published_without_url or post.published_at is not None:
            # Completed but no URL yet: published, not failed. Keep polling; alert only if it never arrives.
            _published_awaiting_url(session, settings, post, lin.campaign.id, outcome.published_at, now)
        elif now - post.created_at > (IN_PROGRESS_GIVE_UP_AFTER if outcome.in_progress else GIVE_UP_AFTER):
            _fail_post(session, post, f"no post URL after {now - post.created_at}")
        session.commit()
    return results
