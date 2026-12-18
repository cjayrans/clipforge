"""Campaign registry and source registration (ARCHITECTURE §4.1, PRD F1/F2/F15/F17).

These functions back `cf campaign ...` and `cf source add`. The CLI (Phase 0) does not print return values, so each
function prints a short summary itself and also returns its rows for programmatic callers (pipeline, tests).

Errors the operator can fix (bad JSON, unknown campaign id, illegal status change) raise `RegistryError`, a
click `ClickException`, so `cf` prints `Error: <message>` and exits 1 instead of a traceback.

A refused source URL is not an exception: `add_source` writes an operator alert, prints the reason and returns an
empty list, so the alert is committed with the session.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge import compliance
from clipforge.config import Settings
from clipforge.db import CampaignRow, CandidateRow, SourceRow, TranscriptRow, record_event, transition
from clipforge.db.transitions import Actor
from clipforge.ingest import alerts
from clipforge.ingest.folders import FolderListError, list_gdrive_folder
from clipforge.ingest.models import (
    campaign_from_row,
    campaign_row_values,
    clip_windows,
    facecam_from_row,
    set_source_status,
    store_facecam,
)
from clipforge.rank.profile import ProfileError, load_profile
from clipforge.render import campaign_overlay
from clipforge.render import layout as layouts
from clipforge.render.assets import project_root
from clipforge.render.facecam import ClipFacecamDecision, FacecamDetection, Presence
from clipforge.schemas import (
    Campaign,
    CampaignIn,
    CampaignStatus,
    ClipState,
    Platform,
    PxBox,
    QACheck,
    SourceHost,
    SourceStatus,
    slugify,
)

log = logging.getLogger(__name__)
console = Console(highlight=False)

# Campaign status changes. ENDED is terminal; DRAINED -> ACTIVE covers a budget top-up. PAUSED (finder-v3): a rule
# we cannot support or read clearly; it behaves like drained until the operator (or a release that supports the rule)
# re-activates it.
CAMPAIGN_STATUS_TRANSITIONS: dict[CampaignStatus, frozenset[CampaignStatus]] = {
    CampaignStatus.ACTIVE: frozenset({CampaignStatus.DRAINED, CampaignStatus.ENDED, CampaignStatus.PAUSED}),
    CampaignStatus.DRAINED: frozenset({CampaignStatus.ACTIVE, CampaignStatus.ENDED, CampaignStatus.PAUSED}),
    CampaignStatus.PAUSED: frozenset({CampaignStatus.ACTIVE, CampaignStatus.ENDED}),
    CampaignStatus.ENDED: frozenset(),
}
# Statuses where nothing is downloaded, ranked, rendered or published, and unpublished clips expire.
STOPPED_STATUSES = frozenset({CampaignStatus.DRAINED, CampaignStatus.ENDED, CampaignStatus.PAUSED})

# Platforms every campaign must accept (docs/CAMPAIGNS.md screening rule 3).
REQUIRED_PLATFORMS: tuple[Platform, ...] = (Platform.TIKTOK, Platform.INSTAGRAM)


# The ClickException class typer handles (typer >= 0.20 vendors its own click), so `cf` prints `Error: ...`, exits 1.
_ClickException: type[Exception] = next(c for c in typer.BadParameter.__mro__ if c.__name__ == "ClickException")


class RegistryError(_ClickException):  # type: ignore[valid-type,misc]
    """An operator-fixable registry problem; `cf` prints it as `Error: ...` and exits 1."""


# --------------------------------------------------------------------------------------------------
# Campaigns
# --------------------------------------------------------------------------------------------------


def load_campaign_json(path: Path | str) -> CampaignIn:
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RegistryError(f"campaign file not found: {p}") from exc
    except json.JSONDecodeError as exc:
        raise RegistryError(f"{p} is not valid JSON: {exc}") from exc
    try:
        return CampaignIn.model_validate(raw)
    except ValidationError as exc:
        lines = [f"  {'.'.join(str(x) for x in e['loc']) or '(root)'}: {e['msg']}" for e in exc.errors()]
        raise RegistryError(f"{p} does not match schemas.CampaignIn:\n" + "\n".join(lines)) from exc


def apply_campaign_defaults(campaign: CampaignIn, settings: Settings) -> CampaignIn:
    """Config defaults for fields the campaign JSON left unset, applied before validation and saving.

    - `moment_profile`: a game campaign (`content_kind: game`) with none gets
      `settings.app.default_moment_profiles[footage_mode]` (default: streamer_stream -> gta6-streamer), so a new
      streamer campaign uses the moment ranker without per-campaign setup. A talk campaign keeps the transcript-window
      ranker: the profiles describe game footage. An explicit moment_profile always wins.
    """
    if campaign.moment_profile is not None or campaign.content_kind != "game":
        return campaign
    default = settings.app.default_moment_profiles.get(campaign.footage_mode)
    if default is None:
        return campaign
    console.print(
        f"moment_profile not set: using {default} (default for footage_mode {campaign.footage_mode}, "
        "config default_moment_profiles)"
    )
    return CampaignIn.model_validate({**campaign.model_dump(), "moment_profile": default})


def validate_campaign_setup(campaign: CampaignIn, settings: Settings) -> None:
    """Checks that need config or files, run before a campaign is saved, so a bad JSON fails at `cf campaign add`
    instead of at render or publish time.

    - Invariant 9: X captions carry no URL, so a campaign whose required caption text contains a URL (a channel
      link) cannot list X.
    - Invariant 3 / overlay: the overlay file exists, is an RGBA PNG under campaigns/assets/, and its visible part
      misses the captions, the hook, the platform UI zones, and leaves a spot for the "Ad" label.
    - Moment profile: the named file in config/moment_profiles/ exists and is valid.
    - Layouts: `layout: stacked` checks the overlay against the stacked arrangement only (hook under the overlay
      or the facecam panel, label in the panel's top-left corner); every other layout against the default one, which
      auto/crop/fit fall back to. `facecam_box` bounds are checked by schemas.FacecamBoxPct.
    """
    if campaign.moment_profile is not None:
        try:
            profile = load_profile(campaign.moment_profile)
        except ProfileError as exc:
            raise RegistryError(f"moment_profile: {exc}") from exc
        console.print(f"moment profile {profile.name} ({profile.weights_version}): {', '.join(profile.archetype_ids)}")
    url_tags = [t for t in campaign.required_tags if compliance.contains_url(t)]
    if url_tags and Platform.X in campaign.allowed_platforms:
        raise RegistryError(
            f"required caption text {url_tags} contains a URL, which X captions may not carry (invariant 9): "
            "remove x from allowed_platforms"
        )
    if campaign.overlay is not None:
        styles = list(settings.app.styles.values())
        text = settings.app.render.ad_label_text
        if campaign.layout == "stacked":
            # Only the stacked arrangement is ever used; the face is checked per clip at render time.
            try:
                placement = campaign_overlay.load_placement(campaign.overlay, project_root(), "stacked")
                texts = campaign_overlay.place_texts(text, placement, styles, panel=layouts.facecam_panel())
            except campaign_overlay.OverlayPlacementError as exc:
                raise RegistryError(f"overlay (stacked layout): {exc}") from exc
            ad = texts.ad
        else:
            # auto, crop and fit all fall back to the default arrangement, so it must work.
            try:
                placement = campaign_overlay.resolve(campaign.overlay, project_root(), styles, text)
                ad = campaign_overlay.place_texts(text, placement, styles).ad
                if campaign.layout == "auto" and campaign.content_kind == "game":  # auto may pick stacked per clip
                    stacked = campaign_overlay.load_placement(campaign.overlay, project_root(), "stacked")
                    campaign_overlay.place_texts(text, stacked, styles, panel=layouts.facecam_panel())
            except campaign_overlay.OverlayPlacementError as exc:
                raise RegistryError(f"overlay: {exc}") from exc
        o = placement.opaque_rect
        console.print(
            f"overlay {campaign.overlay.path}: visible area x {o.x0}-{o.x1}, y {o.y0}-{o.y1} "
            f"(clear of captions, hook and platform UI); 'Ad' label at ({ad.x}, {ad.y})"
        )
    if campaign.layout != "auto" or campaign.facecam_box is not None:
        box = campaign.facecam_box
        where = f"; facecam_box x {box.x_pct}% y {box.y_pct}% {box.w_pct}% x {box.h_pct}%" if box else ""
        console.print(f"layout {campaign.layout}{where}")


def upsert_campaign(
    session: Session,
    campaign: CampaignIn,
    *,
    status: CampaignStatus = CampaignStatus.ACTIVE,
    actor: Actor = "operator",
) -> tuple[CampaignRow, bool]:
    """Insert, or update the campaign with the same slug. Status and created_at are never changed on an update.

    `status` is the status of a new row (discovery registers a campaign PAUSED when a rule is not supported; an
    automated ACTIVE needs `compliance.assert_rules_all_supported` first, invariant 16). Returns (row, created).
    """
    slug = slugify(campaign.name)
    row = session.scalar(select(CampaignRow).where(CampaignRow.slug == slug))
    values = campaign_row_values(campaign)
    if row is None:
        row = CampaignRow(slug=slug, status=status, **values)
        session.add(row)
        session.flush()
        record_event(session, "campaign", row.id, None, status.value, actor=actor, detail="added")
        return row, True
    for key, value in values.items():
        setattr(row, key, value)
    session.flush()
    record_event(session, "campaign", row.id, row.status.value, row.status.value, actor=actor, detail="updated")
    return row, False


def add_campaign_from_json(session: Session, settings: Settings, path: Path | str) -> CampaignRow:
    """`cf campaign add --from-json`: validate against CampaignIn, upsert by slug, register its `source_urls`."""
    campaign = apply_campaign_defaults(load_campaign_json(path), settings)
    validate_campaign_setup(campaign, settings)
    row, created = upsert_campaign(session, campaign)
    verb = "registered" if created else "updated"
    console.print(f"{verb} campaign {row.id}: {row.name} [{row.status.value}] (inbox/{row.slug}/)")
    if row.status is not CampaignStatus.ACTIVE and campaign.source_urls:
        console.print(f"[yellow]campaign is {row.status.value}: source_urls not registered[/yellow]")
        return row
    for url in campaign.source_urls:
        add_source(session, settings, row.id, str(url))
    return row


def list_campaigns(session: Session, settings: Settings | None = None) -> list[CampaignRow]:
    """`cf campaign list`. `settings` is accepted because `cf` passes it; it is not used."""
    rows = list(session.scalars(select(CampaignRow).order_by(CampaignRow.id)))
    counts: dict[int, int] = {}
    for campaign_id in session.scalars(select(SourceRow.campaign_id)):
        counts[campaign_id] = counts.get(campaign_id, 0) + 1
    table = Table("id", "name", "status", "platforms", "cpm", "budget left", "stream dl", "sources")
    for r in rows:
        table.add_row(
            str(r.id),
            r.name,
            r.status.value,
            ",".join(r.allowed_platforms),
            f"${r.cpm_usd:.2f}",
            "-" if r.budget_remaining_usd is None else f"${r.budget_remaining_usd:,.0f}",
            "yes" if r.allow_stream_download else "no",
            str(counts.get(r.id, 0)),
        )
    console.print(table if rows else "no campaigns registered")
    return rows


def get_campaign(session: Session, campaign_id: int) -> CampaignRow:
    row = session.get(CampaignRow, campaign_id)
    if row is None:
        raise RegistryError(f"no campaign with id {campaign_id}")
    return row


def set_campaign_status(
    session: Session,
    settings: Settings | None,
    campaign_id: int,
    status: CampaignStatus,
    *,
    actor: Actor = "operator",
    detail: str = "",
) -> CampaignRow:
    """`cf campaign drain` / `cf campaign end` / `cf campaign pause` / `cf campaign resume`, and discovery's pause
    (actor system). Writes an events row.

    Draining or ending a campaign also expires its unpublished candidates and clips (ARCHITECTURE §2, CR-A5;
    `publish.dispatcher.expire_campaign_clips`). Expiry is permanent: re-activating a drained campaign does not bring
    them back.
    """
    status = CampaignStatus(status)
    row = get_campaign(session, campaign_id)
    old = row.status
    if old is status:
        console.print(f"campaign {row.id} is already {status.value}")
        return row
    if status not in CAMPAIGN_STATUS_TRANSITIONS[old]:
        raise RegistryError(f"campaign {row.id} is {old.value}; it cannot become {status.value}")
    row.status = status
    session.flush()
    record_event(
        session, "campaign", row.id, old.value, status.value, actor=actor, detail=detail or f"cf campaign {status}"
    )
    console.print(f"campaign {row.id} ({row.name}): {old.value} -> {status.value}")
    if status in STOPPED_STATUSES:
        from clipforge.publish.dispatcher import expire_campaign_clips  # lazy: publish imports the HTTP client

        expired = expire_campaign_clips(session, row.id, f"campaign {status.value}", actor=actor)
        if expired:
            console.print(f"expired {expired} unpublished candidate(s)/clip(s) of campaign {row.id}")
    return row


# --------------------------------------------------------------------------------------------------
# Campaign filter (`cf campaign check`, docs/CAMPAIGNS.md screening rules)
# --------------------------------------------------------------------------------------------------


def views_to_min_payout(min_payout_usd: float, cpm_usd: float) -> float | None:
    """Views needed to reach the minimum payout at `cpm_usd` per 1,000 views (None when the rate is 0)."""
    if min_payout_usd <= 0:
        return 0.0
    if cpm_usd <= 0:
        return None
    return min_payout_usd / cpm_usd * 1000


def campaign_checks(campaign: CampaignIn, settings: Settings) -> list[QACheck]:
    """Pure: apply `config.campaign_filter` to a campaign. One QACheck per rule."""
    f = settings.app.campaign_filter
    checks: list[QACheck] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append(QACheck(name=name, passed=passed, detail=detail))

    if campaign.approval_rate_pct is None:
        add("approval_rate", True, "not shown on the campaign (rule skipped)")
    else:
        add(
            "approval_rate",
            campaign.approval_rate_pct >= f.min_approval_rate_pct,
            f"{campaign.approval_rate_pct:.0f}% (min {f.min_approval_rate_pct:.0f}%)",
        )

    budget = campaign.budget_remaining_usd
    if budget is None:
        add("budget_remaining", False, "budget_remaining_usd not recorded")
    else:
        add(
            "budget_remaining",
            budget >= f.min_budget_remaining_usd,
            f"${budget:,.0f} (min ${f.min_budget_remaining_usd:,.0f})",
        )
        if campaign.per_clip_cap_usd:
            ratio = budget / campaign.per_clip_cap_usd
            add(
                "budget_to_cap_ratio",
                ratio >= f.min_budget_to_cap_ratio,
                f"{ratio:.1f}x the ${campaign.per_clip_cap_usd:,.0f} per-clip cap (min {f.min_budget_to_cap_ratio:g}x)",
            )
        else:
            add("budget_to_cap_ratio", True, "no per-clip cap (rule skipped)")

    for platform in REQUIRED_PLATFORMS:
        if platform not in campaign.allowed_platforms:
            continue
        views = views_to_min_payout(campaign.min_payout_for(platform), campaign.cpm_for(platform))
        if views is None:
            add(f"views_to_min_payout_{platform.value}", False, f"no paid rate on {platform.value}")
        else:
            add(
                f"views_to_min_payout_{platform.value}",
                views <= f.max_views_to_min_payout,
                f"{views:,.0f} views (max {f.max_views_to_min_payout:,})",
            )

    if campaign.participants is None:
        add("participants", True, "not recorded (rule skipped)")
    else:
        add(
            "participants",
            campaign.participants < f.max_participants,
            f"{campaign.participants} clippers (must be under {f.max_participants})",
        )

    add(
        "footage_mode",
        campaign.footage_mode in f.allowed_footage_modes,
        f"{campaign.footage_mode} (allowed: {', '.join(f.allowed_footage_modes)})",
    )
    missing = [p.value for p in REQUIRED_PLATFORMS if p not in campaign.allowed_platforms]
    add("accepts_tiktok_instagram", not missing, "ok" if not missing else f"missing {', '.join(missing)}")
    add("not_political", not campaign.is_political, "political" if campaign.is_political else "ok")
    return checks


def check_campaign(session: Session, settings: Settings, campaign_id: int) -> list[QACheck]:
    """`cf campaign check <id>`: print the filter result per rule and return the checks."""
    row = get_campaign(session, campaign_id)
    checks = campaign_checks(campaign_from_row(row), settings)
    table = Table("check", "result", "detail")
    for c in checks:
        table.add_row(c.name, "[green]pass[/green]" if c.passed else "[red]FAIL[/red]", c.detail)
    console.print(table)
    passed = all(c.passed for c in checks)
    console.print(f"campaign {row.id} ({row.name}): " + ("[green]PASS[/green]" if passed else "[red]FAIL[/red]"))
    return checks


# --------------------------------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------------------------------

FolderLister = Callable[[str], Sequence[tuple[str, str]]]
"""(folder_url) -> [(file_url, relative_path), ...]; see ingest.folders."""


def is_gdrive_folder(url: str) -> bool:
    parts = urlsplit(url)
    return "/folders/" in parts.path or parts.path.rstrip("/").endswith("/folderview")


def is_dropbox_folder(url: str) -> bool:
    path = urlsplit(url).path
    return path.startswith(("/scl/fo/", "/sh/"))


def _refuse(session: Session, kind: str, campaign_id: int, url: str, reason: str) -> list[SourceRow]:
    alerts.alert_operator(session, kind, f"campaign:{campaign_id}", f"source refused: {url} ({reason})")
    console.print(f"[red]refused[/red] {url}: {reason}")
    return []


def refusal_reason(campaign: CampaignRow, url: str) -> tuple[str, str] | None:
    """(alert kind, reason) if `url` must not be registered on `campaign`, else None. Pure apart from reading row."""
    if campaign.status is not CampaignStatus.ACTIVE:
        return alerts.CAMPAIGN_INACTIVE, f"campaign {campaign.id} is {campaign.status.value}"
    host = compliance.classify_source_host(url)
    if host is SourceHost.YOUTUBE:
        return alerts.HOST_REFUSED, "YouTube is never downloaded (YouTube terms), even when a campaign allows clipping"
    if host is SourceHost.KICK:
        return alerts.HOST_REFUSED, "Kick is never downloaded"
    if host is SourceHost.OTHER:
        return alerts.HOST_REFUSED, (
            "host not allowed: only Google Drive, Dropbox, direct media links, inbox/ files and (with permission) "
            "Twitch"
        )
    if host is SourceHost.TWITCH and not campaign.allow_stream_download:
        return alerts.HOST_REFUSED, (
            "Twitch needs allow_stream_download=true on the campaign, set only when its rules allow downloading"
        )
    if host is SourceHost.INBOX:
        return alerts.HOST_REFUSED, "inbox files are registered by the inbox scan, not by URL"
    if host is SourceHost.DROPBOX and is_dropbox_folder(url):
        return alerts.HOST_REFUSED, (
            "Dropbox folder links cannot be listed without a Dropbox API token; register each file's own link, "
            f"or download the files and drop them in inbox/{campaign.slug}/"
        )
    return None


def register_source(
    session: Session, campaign: CampaignRow, url: str, *, folder_url: str | None = None
) -> tuple[SourceRow, bool]:
    """Insert one sources row (normalized URL), or return the existing one. Returns (row, created).

    Callers must have checked `refusal_reason` first.
    """
    normalized = compliance.normalize_url(url)
    existing = session.scalar(
        select(SourceRow).where(SourceRow.campaign_id == campaign.id, SourceRow.url == normalized)
    )
    if existing is not None:
        return existing, False
    row = SourceRow(campaign_id=campaign.id, url=normalized, folder_url=folder_url)
    session.add(row)
    session.flush()
    record_event(
        session,
        "source",
        row.id,
        None,
        row.status.value,
        actor="operator",
        detail=f"registered on campaign {campaign.id}"
        + (f" from folder {alerts.redact_urls(folder_url)}" if folder_url else ""),
    )
    return row, True


def add_source(
    session: Session,
    settings: Settings,
    campaign_id: int,
    url: str,
    *,
    folder_lister: FolderLister | None = None,
) -> list[SourceRow]:
    """`cf source add <campaign_id> <url>`. Register a footage URL, or every media file of a Drive folder link.

    Returns the registered rows (existing rows on a repeat). An empty list means the URL was refused; an operator
    alert has been written.
    """
    campaign = get_campaign(session, campaign_id)
    normalized = compliance.normalize_url(url)
    refusal = refusal_reason(campaign, normalized)
    if refusal is not None:
        return _refuse(session, refusal[0], campaign.id, normalized, refusal[1])

    if compliance.classify_source_host(normalized) is SourceHost.GDRIVE and is_gdrive_folder(normalized):
        return _add_gdrive_folder(session, campaign, normalized, folder_lister)

    row, created = register_source(session, campaign, normalized)
    console.print(f"{'registered' if created else 'already registered'}: source {row.id} {row.url}")
    return [row]


def _add_gdrive_folder(
    session: Session, campaign: CampaignRow, folder_url: str, folder_lister: FolderLister | None
) -> list[SourceRow]:
    lister = folder_lister or list_gdrive_folder
    try:
        files = lister(folder_url)
    except FolderListError as exc:
        return _refuse(session, alerts.DOWNLOAD_FAILED, campaign.id, folder_url, f"could not list folder: {exc}")
    rows: list[SourceRow] = []
    for file_url, rel_path in files:
        row, created = register_source(session, campaign, file_url, folder_url=folder_url)
        console.print(f"{'registered' if created else 'already registered'}: source {row.id} {rel_path}")
        rows.append(row)
    if not rows:
        console.print(f"[yellow]no media files found in {folder_url}[/yellow]")
    return rows


def retry_source(session: Session, settings: Settings | None, source_id: int) -> SourceRow:
    """`cf source retry <id>`: put a FAILED source back to REGISTERED so the next nightly run downloads it again
    (CR-A5), e.g. after the operator fixed a link. Writes an events row.

    Nothing is downloaded here, and the downloader re-checks invariant 1 every time, so a refused host fails again.
    A retried `no_speech` source is downloaded and transcribed again, which costs API money.
    """
    source = session.get(SourceRow, source_id)
    if source is None:
        raise RegistryError(f"no source with id {source_id}")
    if source.status is not SourceStatus.FAILED:
        raise RegistryError(f"source {source.id} is {source.status.value}; only failed sources can be retried")
    campaign = get_campaign(session, source.campaign_id)
    if campaign.status is not CampaignStatus.ACTIVE:
        raise RegistryError(f"campaign {campaign.id} is {campaign.status.value}; activate it before retrying sources")
    reason = source.fail_reason or "unknown"
    set_source_status(session, source, SourceStatus.REGISTERED, actor="operator", detail=f"retry after {reason}")
    console.print(f"source {source.id}: failed ({reason}) -> registered; the next nightly run downloads it again")
    if reason == "host_refused":
        console.print(
            "[yellow]this host was refused (COMPLIANCE #1); it will be refused again unless the link changed[/yellow]"
        )
    elif reason == "no_speech":
        console.print("[yellow]a no-speech source will be transcribed again (paid) and will likely fail again[/yellow]")
    return source


def rerank_source(session: Session, settings: Settings | None, source_id: int) -> SourceRow:
    """`cf source rerank <id>`: run only the ranking stage again on an already ranked source.

    The source goes RANKED -> TRANSCRIBED through `set_source_status` (events row, actor operator), so the next nightly
    run reuses the existing download and transcript and only ranks again; nothing is downloaded or transcribed.
    Allowed only for a ranked source of an active campaign that still has a transcript; anything else is refused.

    Existing candidates and clips are history and are never altered or re-rendered. The one exception is a
    candidate that was never rendered (still CANDIDATE): it is expired (events row), so the re-rank's new candidates
    are rendered instead of stale ones. The new candidates carry the current weights version, and the ranker never
    proposes a window that overlaps a clip that is approved, scheduled or published.
    """
    source = session.get(SourceRow, source_id)
    if source is None:
        raise RegistryError(f"no source with id {source_id}")
    if source.status is not SourceStatus.RANKED:
        raise RegistryError(f"source {source.id} is {source.status.value}; only ranked sources can be re-ranked")
    campaign = get_campaign(session, source.campaign_id)
    if campaign.status is not CampaignStatus.ACTIVE:
        raise RegistryError(
            f"campaign {campaign.id} is {campaign.status.value}; only active campaigns can be re-ranked"
        )
    if session.scalar(select(TranscriptRow.id).where(TranscriptRow.source_id == source.id).limit(1)) is None:
        raise RegistryError(f"source {source.id} has no transcript to rank")
    stale = list(
        session.scalars(
            select(CandidateRow).where(CandidateRow.source_id == source.id, CandidateRow.state == ClipState.CANDIDATE)
        )
    )
    for cand in stale:
        transition(session, cand, ClipState.EXPIRED, actor="operator", detail="superseded by re-rank")
    set_source_status(session, source, SourceStatus.TRANSCRIBED, actor="operator", detail="re-rank requested")
    console.print(
        f"source {source.id}: ranked -> transcribed; the next nightly run ranks it again "
        f"({len(stale)} unrendered candidate(s) expired)"
    )
    return source


def _clip_facecam_check(
    session: Session,
    source: SourceRow,
    campaign: Campaign,
    src: Any,
    path: Path,
    *,
    candidate_id: int | None,
    window: tuple[float, float] | None,
    clip_fn: Callable[[Path, float, float, int, int], ClipFacecamDecision] | None,
    presence_fn: Callable[[Path, PxBox, float, float], Presence] | None,
    grab: Callable[[Path, float, int, int], Any] | None,
    debug_image: Path | None,
) -> ClipFacecamDecision | None:
    """`cf source facecam <id> --candidate/--window`: the renderer's per-clip decision, shown, never stored."""
    import time

    from clipforge.render.facecam import (
        default_clip_facecam,
        default_presence,
        draw_debug_clip,
        draw_debug_facecrop,
        draw_debug_stacked,
        grab_frame,
        pct_to_px,
        presence_problem,
    )

    if candidate_id is not None:
        cand = session.get(CandidateRow, candidate_id)
        if cand is None or cand.source_id != source.id:
            raise RegistryError(f"candidate {candidate_id} is not a candidate of source {source.id}")
        start, end = float(cand.start_s), float(cand.end_s)
    else:
        assert window is not None
        start, end = window
    if not 0 <= start < end <= src.duration_s + 0.5:
        raise RegistryError(f"window {start:.1f}-{end:.1f}s is outside the source (0-{src.duration_s:.1f}s)")
    console.print(f"source {source.id}, window {start:.1f}-{end:.1f}s, campaign layout {campaign.layout}")
    if campaign.facecam_box is not None:
        box = pct_to_px(campaign.facecam_box, src.width, src.height)
        presence = (presence_fn or default_presence)(path, box, start, end)
        problem = presence_problem(presence)
        console.print(
            f"campaign {campaign.id} sets facecam_box: x {box.x}, y {box.y}, {box.w}x{box.h} px; "
            + (f"stacked refused: {problem}" if problem else f"stacked (face in {presence.ratio:.0%} of the crops)")
        )
        return None
    t0 = time.monotonic()
    decision = (clip_fn or default_clip_facecam)(path, start, end, src.width, src.height)
    console.print(f"read {decision.frames} of {decision.requested} frames in {time.monotonic() - t0:.1f}s")
    for c in decision.clusters:
        f = c.face
        var = "-" if c.variation is None else f"{c.variation:.1f}"
        console.print(
            f"  {c.kind:7s} face at ({f.x + f.w // 2},{f.y + f.h // 2}) h {f.h}px ({f.h / src.height:.0%}), "
            f"{c.hits}/{decision.frames} frames, score {c.score:.2f}, variation {var}: {c.verdict}"
        )
    console.print(f"decision: {decision.kind}: {decision.summary()}")
    outcome = {
        "overlay": "stacked (facecam panel over the gameplay)",
        "camera_shot": "crop that follows the streamer's face",
        "none": "",
    }[decision.kind]
    if campaign.layout in ("crop", "fit"):
        console.print(f"campaign layout {campaign.layout}: rendered as {campaign.layout} (no facecam is looked for)")
    elif decision.kind == "none":
        fallback = "the gameplay crop (or fit)" if campaign.layout == "auto" else "nothing: the render is refused"
        console.print(f"campaign layout {campaign.layout}: {fallback}")
    else:
        console.print(f"campaign layout {campaign.layout}: {outcome}")
    if debug_image is not None and decision.debug_t is not None:
        rgb = (grab or grab_frame)(path, round(decision.debug_t, 3), src.width, src.height)
        if rgb is None:
            raise RegistryError("could not read a frame for the debug image")
        draw_debug_clip(rgb, decision, debug_image)
        console.print(f"debug image: {debug_image} (t = {decision.debug_t:.1f}s)")
        if decision.kind == "overlay" and decision.box is not None:
            mock = debug_image.with_name(f"{debug_image.stem}_stacked.jpg")
            draw_debug_stacked(rgb, decision.box, mock)
            console.print(f"stacked mock: {mock}")
        elif decision.kind == "camera_shot" and decision.face is not None:
            mock = debug_image.with_name(f"{debug_image.stem}_facecrop.jpg")
            draw_debug_facecrop(rgb, decision.face, mock)
            console.print(f"face crop mock: {mock}")
    return decision


def source_facecam(
    session: Session,
    settings: Settings | None,
    source_id: int,
    *,
    redetect: bool = False,
    store: bool = True,
    debug_image: Path | None = None,
    detect_fn: Callable[[Path, list[tuple[float, float]]], FacecamDetection | None] | None = None,
    grab: Callable[[Path, float, int, int], Any] | None = None,
    probe_fn: Callable[[Path], Any] | None = None,
    candidate_id: int | None = None,
    window: tuple[float, float] | None = None,
    clip_fn: Callable[[Path, float, float, int, int], ClipFacecamDecision] | None = None,
    presence_fn: Callable[[Path, PxBox, float, float], Presence] | None = None,
) -> FacecamDetection | ClipFacecamDecision | None:
    """`cf source facecam <id>`: the facecam box used for a source's stacked layout.

    With `--candidate <id>` or `--window START-END` it shows the per-clip decision the renderer makes for that window
    (2026-12-18: overlay facecam -> stacked, full-screen camera shot -> face crop, or why neither), each face group it
    weighed, and what each campaign layout would render; nothing is stored. With a campaign `facecam_box` it checks that
    box over the window instead, as the renderer does.

    Shows the stored detection (current detector version), or runs one sampled inside the source's clip windows
    (`--redetect`, or none stored yet) and stores it; `--no-store` only shows it. A campaign's manual `facecam_box`
    wins over detection and is shown instead. `--debug-image PATH` writes the detector's representative sample (a
    frame where the facecam face was found, else a gameplay frame) with the face (green), facecam (red) and centre
    gameplay window (blue) drawn, plus `<stem>_stacked.jpg`, a half-size mock of the stacked layout, so the box can be
    checked by eye before any re-render. The images are frames of licensed footage: keep them local, delete after."""
    from clipforge.qa.probe import probe
    from clipforge.render.facecam import default_detect, draw_debug, draw_debug_stacked, grab_frame, pct_to_px

    source = session.get(SourceRow, source_id)
    if source is None:
        raise RegistryError(f"no source with id {source_id}")
    if not source.local_path or not Path(source.local_path).is_file():
        raise RegistryError(f"source {source.id} media is not on disk")
    path = Path(source.local_path)
    campaign = campaign_from_row(get_campaign(session, source.campaign_id))
    src = (probe_fn or probe)(path)
    if candidate_id is not None or window is not None:
        return _clip_facecam_check(
            session, source, campaign, src, path, candidate_id=candidate_id, window=window, clip_fn=clip_fn,
            presence_fn=presence_fn, grab=grab, debug_image=debug_image,
        )  # fmt: skip
    detection = None if redetect else facecam_from_row(source)
    if detection is None and campaign.facecam_box is None:
        windows = clip_windows(session, source.id)
        detection = (detect_fn or default_detect)(path, windows)
        if detection is None:
            raise RegistryError("facecam detection could not run (mediapipe missing or the media is unreadable)")
        console.print(f"source {source.id}: sampled inside {len(windows)} clip window(s)")
        if store:
            store_facecam(session, source, detection, actor="operator")
        else:
            console.print("--no-store: result not saved")
    box = None
    if campaign.facecam_box is not None:
        box = pct_to_px(campaign.facecam_box, src.width, src.height)
        console.print(
            f"source {source.id}: campaign {campaign.id} sets facecam_box; using x {box.x}, y {box.y}, {box.w}x{box.h}"
            f" px of {src.width}x{src.height} (detection not used)"
        )
    elif detection is not None:
        box = detection.box
        console.print(f"source {source.id}: {detection.summary()}")
        if detection.face is not None:
            f = detection.face
            console.print(f"  median face x {f.x}, y {f.y}, {f.w}x{f.h} px")
    if debug_image is not None:
        t = detection.debug_t if detection is not None and detection.debug_t is not None else src.duration_s / 2
        rgb = (grab or grab_frame)(path, round(t, 3), src.width, src.height)
        if rgb is None:
            raise RegistryError("could not read a frame for the debug image")
        draw_debug(rgb, detection, box, debug_image)
        console.print(f"debug image: {debug_image} (t = {t:.1f}s)")
        if box is not None:
            stacked = debug_image.with_name(f"{debug_image.stem}_stacked.jpg")
            draw_debug_stacked(rgb, box, stacked)
            console.print(f"stacked mock: {stacked}")
    return detection
