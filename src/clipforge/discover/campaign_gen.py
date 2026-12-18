"""Campaign JSON from a checked brief (finder-v3). Everything campaign-specific comes from the brief's verified rules
and the page's structured data; nothing campaign-specific is in code. The JSON is written to
`data/campaigns/<slug>.json` (`campaigns/` is mounted read-only in the containers; only `campaigns/assets/` is
writable, for supplied overlay images) next to `<slug>.page.txt`, the text every rule quote was checked against (an
operator confirmation re-checks the campaign from it). Registered ACTIVE only when every rule is supported
(`compliance.assert_rules_all_supported`, invariant 16), PAUSED otherwise.

Rules that change the render: `show_streamer_face` and `streamer_focus` set `layout: stacked` (facecam on top; a
full-screen camera shot of the streamer gets a crop that follows the face; a clip without the streamer on screen is
never rendered), `overlay_image` sets `overlay` (found and placed by
`discover/assets.py`), `creative_quality` and `copy_style` texts go to `copy_style_notes` (hooks, captions and the
Gemini judge read them).
A Twitch streamer campaign gets `twitch_game` from `discovery.twitch_game`: only the parts of its streams where that
category was live are clipped (the account posts one game).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.config import Settings
from clipforge.db import CampaignRow
from clipforge.discover.directory import Detail
from clipforge.ingest import registry
from clipforge.schemas import (
    CampaignIn,
    CampaignOverlay,
    CampaignRule,
    CampaignStatus,
    Marketplace,
    Platform,
    RuleVerdict,
    slugify,
)

CAMPAIGNS_DIR = "campaigns"


def _supported(rules: Sequence[CampaignRule], capability: str) -> list[CampaignRule]:
    return [r for r in rules if r.capability == capability and r.verdict is RuleVerdict.SUPPORTED]


def build_campaign(
    detail: Detail,
    rules: Sequence[CampaignRule],
    *,
    settings: Settings,
    channels_hint: Sequence[str] = (),
    summary: str = "",
    overlay: CampaignOverlay | None = None,
) -> CampaignIn:
    app = settings.app
    lst = detail.listing
    our = {p.value for p in app.account_sets[app.discovery.account_set or next(iter(app.account_sets))].platforms}
    platform_rules = _supported(rules, "platforms")
    allowed = set(platform_rules[0].params.get("platforms", [])) if platform_rules else set(lst.platforms)
    platforms = [Platform(p) for p in sorted(allowed & our & {x.value for x in Platform})]
    pays = {p.platform: p for p in detail.payouts if p.platform in {x.value for x in platforms}}
    cpm_by = {Platform(k): v.rate_per_1k for k, v in pays.items()}
    min_by = {Platform(k): v.min_payout_usd for k, v in pays.items() if v.min_payout_usd is not None}
    caps = [v.max_payout_usd for v in pays.values() if v.max_payout_usd]
    tags: list[str] = []
    for r in _supported(rules, "caption_text") + _supported(rules, "disclosure_tag"):
        for t in r.params.get("texts", []):
            if t.lower() != "#ad" and t not in tags:
                tags.append(t)
    twitch = _supported(rules, "twitch_vods")
    channels: list[str] = []
    for r in twitch:
        channels += [c for c in r.params.get("channels", []) if c not in channels]
    recency = _supported(rules, "recency_days")
    lengths = _supported(rules, "clip_length")
    lo = max([r.params["min_s"] for r in lengths if r.params.get("min_s") is not None], default=None)
    hi = min([r.params["max_s"] for r in lengths if r.params.get("max_s") is not None], default=None)
    style = " ".join(
        str(r.params.get("text", "")) for r in _supported(rules, "creative_quality") + _supported(rules, "copy_style")
    ).strip()
    files = [u for r in _supported(rules, "supplied_files") for u in r.params.get("urls", [])]
    notes = [summary.strip()] if summary.strip() else []
    notes.append(f"Read automatically from {lst.url}; {len(rules)} rules, verdicts in `rules`.")
    if lst.is_pool:
        size = lst.budget_total_usd or lst.available_usd
        pool = f"${size:,.0f} " if size else ""
        notes.append(f"Pool campaign: a {pool}budget split by views when the pool ends (no rate per 1,000 views).")
    if detail.hidden_requirements or detail.hidden_references:
        notes.append(
            f"The public page hides {detail.hidden_requirements} requirement(s) and {detail.hidden_references} file(s) "
            "until joining: re-checked after joining."
        )
    data: dict[str, Any] = {
        "marketplace": Marketplace.CONTENT_REWARDS.value,
        "name": lst.title,
        "url": lst.url,
        "submission_url": lst.url,
        "cpm_usd": max(cpm_by.values(), default=lst.rate_per_1k or 0.0),
        "cpm_by_platform": {k.value: v for k, v in cpm_by.items()},
        "min_payout_usd": min(min_by.values(), default=None),
        "min_payout_by_platform": {k.value: v for k, v in min_by.items()},
        "per_clip_cap_usd": max(caps) if caps else None,
        "budget_total_usd": lst.budget_total_usd,
        "budget_remaining_usd": lst.budget_left_usd,
        "participants": lst.creators,
        "allowed_platforms": [p.value for p in platforms],
        "required_tags": tags,
        "disclosure_text": "#ad",
        "rules_notes": " ".join(notes)[:4000],
        "content_kind": "game",
        "footage_mode": "streamer_stream" if twitch else "supplied",
        "allow_stream_download": bool(twitch),
        "stream_channels": channels or (list(channels_hint) if twitch else []),
        "auto_register_vods": bool(twitch),
        # Streamers by game (2026-12-08): the account posts one game, so a streamer's other games are never clipped.
        "twitch_game": app.discovery.twitch_game if twitch else None,
        "recent_vod_days": int(recency[0].params["days"]) if recency else None,
        "min_clip_s": max(10.0, float(lo)) if lo is not None else None,
        "max_clip_s": min(90.0, float(hi)) if hi is not None else None,
        "copy_style_notes": style[:1000],
        "moment_profile": app.discovery.moment_profile,
        "source_urls": files,
        "rules": [r.model_dump(mode="json") for r in rules],
        "source_page_url": lst.url,
        "layout": layout_for(rules),
    }
    if overlay is not None and _supported(rules, "overlay_image"):
        data["overlay"] = overlay.model_dump(mode="json")
    return CampaignIn.model_validate(data)


def layout_for(rules: Sequence[CampaignRule]) -> str:
    """`stacked` when a supported rule requires the streamer's face: the facecam on top, or a crop that follows the
    face for a full-screen camera shot (render.facecam); never a layout without the streamer."""
    face = _supported(rules, "show_streamer_face") or _supported(rules, "streamer_focus")
    return "stacked" if face else "auto"


def page_text_path(data_dir: Path, slug: str) -> Path:
    return data_dir / CAMPAIGNS_DIR / f"{slug}.page.txt"


def save_checked(campaign: CampaignIn, page_text: str, data_dir: Path) -> Path:
    """The campaign JSON and the page text its rules were checked against."""
    path = write_campaign_json(campaign, data_dir)
    page_text_path(data_dir, campaign.slug).write_text(page_text, encoding="utf-8")
    return path


def load_checked(data_dir: Path, slug: str) -> tuple[CampaignIn, str] | None:
    path = data_dir / CAMPAIGNS_DIR / f"{slug}.json"
    text = page_text_path(data_dir, slug)
    if not path.is_file() or not text.is_file():
        return None
    return CampaignIn.model_validate_json(path.read_text(encoding="utf-8")), text.read_text(encoding="utf-8")


def write_campaign_json(campaign: CampaignIn, data_dir: Path) -> Path:
    out = data_dir / CAMPAIGNS_DIR / f"{campaign.slug}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(campaign.model_dump(mode="json", exclude_none=True), indent=2) + "\n", encoding="utf-8")
    return out


def distinct_name(session: Session, campaign: CampaignIn) -> CampaignIn:
    """A discovered campaign whose title slugs like an existing, different campaign gets the campaign id appended
    (the title cut first so the suffix always survives, and again with a counter until the slug is free), so
    `upsert_campaign` (which matches by slug) never re-points another campaign's links, footage or rules."""
    url = str(campaign.url)

    def taken(name: str) -> bool:
        row = session.scalar(select(CampaignRow).where(CampaignRow.slug == slugify(name)))
        return row is not None and row.url != url and row.source_page_url != url

    if not taken(campaign.name):
        return campaign
    tail = url.rstrip("/").rsplit("/", 1)[-1][:8]
    for n in range(1, 100):
        suffix = f" ({tail})" if n == 1 else f" ({tail}-{n})"
        name = campaign.name[: 200 - len(suffix)] + suffix
        if not taken(name):
            return campaign.model_copy(update={"name": name})
    raise ValueError(f"no free campaign name for {campaign.name!r}")


def register(
    session: Session, settings: Settings, campaign: CampaignIn, *, page_text: str, allow_resume: bool = False
) -> tuple[CampaignRow, CampaignStatus, str]:
    """Register (or update) the campaign: ACTIVE when invariant 16 holds, PAUSED otherwise. Returns
    (row, status, why). An existing campaign's status is changed to PAUSED when a rule fails; back to ACTIVE only
    with `allow_resume` (a re-check after joining, or an operator confirmation) and only from PAUSED, when every rule
    is supported and the setup validates (invariant 16)."""
    why = ""
    campaign = distinct_name(session, campaign)
    try:
        compliance.assert_rules_all_supported(campaign.rules, page_text)
        registry.validate_campaign_setup(campaign, settings)
        status = CampaignStatus.ACTIVE
    except (ComplianceError, registry.RegistryError, ValueError) as exc:
        status, why = CampaignStatus.PAUSED, str(exc)
    row, created = registry.upsert_campaign(session, campaign, status=status, actor="system")
    if not created and status is CampaignStatus.PAUSED and row.status is CampaignStatus.ACTIVE:
        registry.set_campaign_status(session, settings, row.id, CampaignStatus.PAUSED, actor="system", detail=why)
    elif not created and allow_resume and status is CampaignStatus.ACTIVE and row.status is CampaignStatus.PAUSED:
        registry.set_campaign_status(
            session, settings, row.id, CampaignStatus.ACTIVE, actor="system",
            detail="every rule supported after the re-check (invariant 16)",
        )  # fmt: skip
    if row.status is CampaignStatus.ACTIVE:
        for url in campaign.source_urls:
            registry.add_source(session, settings, row.id, str(url))
    return row, row.status, why
