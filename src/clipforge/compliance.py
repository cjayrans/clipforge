"""Pure functions that enforce docs/COMPLIANCE.md.

Every function here is side-effect free and imports only the standard library and `clipforge.schemas`, so it can be
type-checked with `mypy --strict` and tested without I/O. Callers (ingest, render, qa, publish, review) must call
these at the point of action; they are the last line of defence, not a substitute for DB constraints.

A change that weakens any rule here needs Carson's explicit approval in the PR description.

External facts used here (verified 2026-11-22):
- Caption limits per platform: https://docs.upload-post.com/resources/character-limits
  (TikTok 2,200 UTF-16 code units; Instagram 2,200 chars; YouTube title 100 chars, description 5,000 UTF-8 bytes;
  X 280 chars, weighted).
- `first_comment` and `<platform>_first_comment` exist in Upload-Post's upload API
  (https://docs.upload-post.com/api/upload-video). We never send either.

TikTok branded content and private posts (verified 2026-11-23, invariant 4 private-mode exception):
- TikTok: branded content "can only be configured with visibility as public/friends"; with "only me" (SELF_ONLY) the
  Branded Content option must be disabled or visibility switched to public.
  https://developers.tiktok.com/docs/en/content-sharing-guidelines
- Upload-Post: `paid_partnership` with `privacy_level=SELF_ONLY` is refused with HTTP 400
  `commercial_disclosure_privacy_conflict`; `disclose_commercial` + `branded_content=true` with SELF_ONLY is published
  as PUBLIC_TO_EVERYONE. A sent `brand_content_toggle` (even false) always wins over `paid_partnership`.
  https://docs.upload-post.com/api/upload-video, https://docs.upload-post.com/guides/paid-partnership
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, time, tzinfo
from typing import NamedTuple
from urllib.parse import urlsplit, urlunsplit

from clipforge.schemas import (
    Approval,
    ApprovalDecision,
    Campaign,
    CampaignIn,
    CampaignRule,
    CampaignStatus,
    Evening,
    Platform,
    Rect,
    RenderManifest,
    RuleVerdict,
    SourceHost,
    hosted_on,
)


class ComplianceError(ValueError):
    """Raised when an action would break a rule in docs/COMPLIANCE.md."""

    def __init__(self, invariant: int | None, message: str) -> None:
        self.invariant = invariant
        prefix = f"[compliance #{invariant}] " if invariant is not None else "[compliance] "
        super().__init__(prefix + message)


# --------------------------------------------------------------------------------------------------
# Constants (floors; config may be stricter, never looser)
# --------------------------------------------------------------------------------------------------

AD_PREFIX = "#ad"
AD_LABEL_MIN_END_S = 3.0
MIN_CLIP_S = 10.0
MAX_CLIP_S = 90.0
RENDER_WIDTH = 1080
RENDER_HEIGHT = 1920
# Platform UI zones in the 1080x1920 frame (TikTok: status bar and tabs on top, action rail on the right,
# description and music bar at the bottom). The "Ad" label (layout 2+) and any campaign overlay stay out of them.
UI_TOP_PX = 150
UI_RIGHT_PCT = 15.0
UI_BOTTOM_PCT = 20.0
# Label layout of new renders. Layout 2+ manifests record where the label was drawn and that it sits on a dark box;
# layout 3+ (feat/reframe: stacked / crop / fit layouts) also record the hook box, the caption band and, in the stacked
# layout, the streamer's face, and those must keep clear of each other (`layout_geometry_problems`). Older manifests
# (layout 1: label at the top-left corner, before 2026-11-25) keep only the timing checks, so clips already reviewed or
# approved are not re-judged by rules they were not rendered under.
# Layout 4 (2026-12-04): same checks as 3; the label sits right above the hook first, a campaign overlay is placed as a
# small top-left tag, the hook is smaller.
AD_LABEL_LAYOUT = 4
AD_LABEL_PLACEMENT_FROM = 2
LAYOUT_GEOMETRY_FROM = 3


def ui_zones() -> dict[str, Rect]:
    right_x = round(RENDER_WIDTH * (1 - UI_RIGHT_PCT / 100))
    bottom_y = round(RENDER_HEIGHT * (1 - UI_BOTTOM_PCT / 100))
    return {
        f"platform UI (top {UI_TOP_PX} px)": Rect(x0=0, y0=0, x1=RENDER_WIDTH, y1=UI_TOP_PX),
        f"platform UI (right {UI_RIGHT_PCT:g} %)": Rect(x0=right_x, y0=0, x1=RENDER_WIDTH, y1=RENDER_HEIGHT),
        f"platform UI (bottom {UI_BOTTOM_PCT:g} %)": Rect(x0=0, y0=bottom_y, x1=RENDER_WIDTH, y1=RENDER_HEIGHT),
    }


POLITICAL_BLOCKED_PLATFORMS: frozenset[Platform] = frozenset({Platform.TIKTOK, Platform.X})

# Caption length limits per platform (see module docstring). YouTube's caption is the video description.
CAPTION_LIMITS: dict[Platform, int] = {
    Platform.TIKTOK: 2200,
    Platform.INSTAGRAM: 2200,
    Platform.YOUTUBE: 5000,
    Platform.X: 280,
}
YOUTUBE_TITLE_LIMIT = 100

# Payload keys that would automate engagement. Matching is on the normalized key (lowercase, "[]" removed); any key
# ending in "first_comment" (e.g. "tiktok_first_comment") is also forbidden.
FORBIDDEN_PAYLOAD_FIELDS: frozenset[str] = frozenset(
    {
        "first_comment",
        "comment",
        "comments",
        "auto_comment",
        "reply",
        "like",
        "likes",
        "auto_like",
        "follow",
        "follows",
        "auto_follow",
        "dm",
        "dms",
        "direct_message",
        "auto_dm",
    }
)

# Invariant 4 for TikTok payloads. Key matching is on the compact key: lowercase with "[]", "_", "-" and spaces
# removed, at any nesting depth, so `paid_partnership`, `paidPartnership` and `PAID-PARTNERSHIP` are the same key.
TIKTOK_LIVE_PRIVACY_LEVEL = "PUBLIC_TO_EVERYONE"
TIKTOK_PRIVATE_PRIVACY_LEVEL = "SELF_ONLY"
_PRIVACY_SUFFIX = "privacylevel"  # any key ending in this is a privacy level
_BRAND_CONTENT_SUFFIX = "brandcontenttoggle"  # true outside private mode, false in private mode
_BRAND_ORGANIC_SUFFIX = "brandorganictoggle"  # false in private mode
# Top-level toggles a private payload must send explicitly as false (an explicit brand_content_toggle=false also
# overrides any paid_partnership on Upload-Post's side).
TIKTOK_PRIVATE_FALSE_TOGGLES: tuple[str, ...] = ("brand_content_toggle", "brand_organic_toggle")
# A private payload must not contain any key whose compact form contains one of these, with any value (even false).
TIKTOK_PRIVATE_FORBIDDEN_KEY_FRAGMENTS: tuple[str, ...] = (
    "paidpartnership",
    "disclosecommercial",
    "brandedcontent",
    "yourbrand",
)
_TRUE_STRINGS = frozenset({"true", "1", "yes", "on"})  # values Upload-Post accepts as true
_FALSE_STRINGS = frozenset({"false", "0", "no", "off"})

MEDIA_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v", ".mp3", ".m4a", ".wav"})

_YOUTUBE_DOMAINS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
_KICK_DOMAINS = ("kick.com",)
_TWITCH_DOMAINS = ("twitch.tv",)
_GDRIVE_HOSTS = ("drive.google.com", "docs.google.com", "drive.usercontent.google.com")
_DROPBOX_DOMAINS = ("dropbox.com", "dropboxusercontent.com")
# Platforms and marketplaces we never download from, even as a "direct" link.
_REFUSED_DOMAINS = (
    "tiktok.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "fb.watch",
    "contentrewards.com",
    "vyro.com",
    "vyro.app",
)


# --------------------------------------------------------------------------------------------------
# Invariant 1: sources
# --------------------------------------------------------------------------------------------------


def normalize_url(url: str) -> str:
    """Canonical form used to compare registered URLs: trimmed, scheme/host lowercased, fragment dropped."""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, ""))


def _host_matches(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def classify_source_host(url: str) -> SourceHost:
    """Classify a source URL by host. Only GDRIVE, DROPBOX, DIRECT, INBOX (and TWITCH with permission) download."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme == "file":
        return SourceHost.INBOX if parts.netloc.lower() == "inbox" and parts.path not in ("", "/") else SourceHost.OTHER
    if scheme not in ("http", "https"):
        return SourceHost.OTHER
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return SourceHost.OTHER
    if _host_matches(host, _YOUTUBE_DOMAINS):
        return SourceHost.YOUTUBE
    if _host_matches(host, _KICK_DOMAINS):
        return SourceHost.KICK
    if _host_matches(host, _TWITCH_DOMAINS):
        return SourceHost.TWITCH
    if host in _GDRIVE_HOSTS:
        return SourceHost.GDRIVE
    if _host_matches(host, _DROPBOX_DOMAINS):
        return SourceHost.DROPBOX
    if _host_matches(host, _REFUSED_DOMAINS):
        return SourceHost.OTHER
    path = parts.path.lower()
    if any(path.endswith(ext) for ext in MEDIA_EXTENSIONS):
        return SourceHost.DIRECT
    return SourceHost.OTHER


def is_refused_platform_url(url: str) -> bool:
    """Invariant 1. True if `url`'s host is a platform or marketplace we never download from, even as a "direct"
    link or a redirect target (TikTok, Instagram, X, Facebook, Content Rewards, Vyro), or if it has no host.

    YouTube, Kick and Twitch have their own SourceHost kinds and are handled by `assert_registered_source`.
    """
    host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    return not host or _host_matches(host, _REFUSED_DOMAINS)


def assert_registered_source(url: str, campaign: Campaign, registered_urls: Iterable[str]) -> SourceHost:
    """Invariant 1. Refuse unless `url` is registered on this active campaign and its host may be downloaded.

    `registered_urls` are the URLs of this campaign's `sources` rows. Returns the host kind so the downloader can
    pick a handler.
    """
    if campaign.status is not CampaignStatus.ACTIVE:
        raise ComplianceError(1, f"campaign {campaign.id} is {campaign.status.value}, not active")
    normalized = normalize_url(url)
    if normalized not in {normalize_url(u) for u in registered_urls}:
        raise ComplianceError(1, f"URL is not registered on campaign {campaign.id}: {normalized}")
    host = classify_source_host(normalized)
    if host is SourceHost.YOUTUBE:
        raise ComplianceError(1, "YouTube is never downloaded (YouTube terms), even when registered")
    if host is SourceHost.KICK:
        raise ComplianceError(1, "Kick is never downloaded, even when registered")
    if host is SourceHost.OTHER:
        raise ComplianceError(1, f"host not allowed for download: {normalized}")
    if host is SourceHost.TWITCH and not campaign.allow_stream_download:
        raise ComplianceError(1, f"campaign {campaign.id} does not allow stream downloads (allow_stream_download)")
    return host


# --------------------------------------------------------------------------------------------------
# Invariants 2 and 9: captions and platforms
# --------------------------------------------------------------------------------------------------

_URL_RE = re.compile(
    r"""(?ix)
    (?:\b(?:https?|ftp)://[^\s]+)                                   # scheme URLs
    | (?:\bwww\.[^\s]+)                                             # www. links
    | (?:(?<![@\w#])(?:[a-z0-9-]+\.)+                               # bare domains like twitch.tv/name
        (?:com|net|org|tv|gg|io|co|me|ly|app|xyz|live|link|be|uk|us|de|fr|ca|info|biz|stream|social)
        \b(?:/[^\s]*)?)
    """
)
_AD_TOKEN_RE = re.compile(r"^#ad(?![\w])[\s,.:;!|-]*", re.IGNORECASE)
_WS_RE = re.compile(r"[ \t]+")


def contains_url(text: str) -> bool:
    return _URL_RE.search(text) is not None


def strip_urls(text: str) -> str:
    """Remove URLs (scheme, www. and bare-domain forms) and tidy the whitespace left behind."""
    stripped = _URL_RE.sub("", text)
    lines = [_WS_RE.sub(" ", line).strip() for line in stripped.splitlines()]
    return "\n".join(lines).strip()


def _strip_leading_ad(text: str) -> str:
    out = text.strip()
    while True:
        new = _AD_TOKEN_RE.sub("", out, count=1).strip()
        if new == out:
            return out
        out = new


def caption_length(text: str, platform: Platform) -> int:
    """Length as each platform counts it (conservative where the platform's rule is weighted)."""
    if platform is Platform.TIKTOK:
        return len(text.encode("utf-16-le")) // 2
    if platform is Platform.YOUTUBE:
        return len(text.encode("utf-8"))
    if platform is Platform.X:
        # X weights most non-Latin characters and emoji as 2. Count everything above U+10FF as 2 (conservative).
        return sum(2 if ord(ch) > 0x10FF else 1 for ch in text)
    return len(text)


def has_tag(text: str, tag: str) -> bool:
    """True if `tag` appears in `text` as a whole tag (case-insensitive, not part of a longer word or tag)."""
    return re.search(rf"(?<![\w#]){re.escape(tag)}(?![\w])", text, re.IGNORECASE) is not None


_has_tag = has_tag  # old private name, kept for callers written before Phase 2


def _remove_tag(text: str, tag: str) -> str:
    """Remove every whole-tag occurrence of `tag` (as `has_tag` matches it) and tidy the whitespace left behind."""
    # A link: also drop any longer link that contains it (https://<tag>, <tag>/videos), not just the tag itself.
    whole = rf"(?<![\w#]){re.escape(tag)}"
    pattern = rf"\S*{whole}\S*" if contains_url(tag) else rf"{whole}(?![\w])"
    out = re.sub(pattern, "", text, flags=re.IGNORECASE)
    if out == text:
        return text
    lines = [_WS_RE.sub(" ", line).strip() for line in out.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def normalize_caption(text: str, platform: Platform, campaign: CampaignIn) -> str:
    """Invariants 2 and 9. Return the caption to publish on `platform`.

    Result: "#ad " + extra disclosure (campaign.disclosure_text without its leading #ad) + body + the campaign's
    required tags, always last and in the campaign's order (a required tag the copy already used is moved to the
    end, not repeated). X captions have URLs removed; a required tag that is a URL cannot go on X (invariant 9) and
    raises. If over the platform limit, the body is shortened at a word boundary; the prefix and tags are never cut.
    """
    extra = _strip_leading_ad(campaign.disclosure_text)
    body = _strip_leading_ad(text)
    if platform is Platform.X:
        extra = strip_urls(extra)
        body = strip_urls(body)
    # De-duplicate (case-insensitive) while keeping order.
    missing: list[str] = []
    for tag in (t.strip() for t in campaign.required_tags):
        if tag and not any(tag.lower() == m.lower() for m in missing):
            missing.append(tag)
    if platform is Platform.X and any(contains_url(t) for t in missing):
        raise ComplianceError(9, "a required caption tag is a URL, and X captions may not contain URLs")
    for tag in missing:
        extra = _remove_tag(extra, tag)
        body = _remove_tag(body, tag)

    def compose(b: str) -> str:
        parts = [AD_PREFIX, extra, b, " ".join(missing)]
        return " ".join(p for p in parts if p)

    if not (extra or body or missing):
        raise ComplianceError(2, "caption has nothing after the #ad disclosure")

    limit = CAPTION_LIMITS[platform]
    caption = compose(body)
    if caption_length(caption, platform) > limit:
        if caption_length(compose(""), platform) > limit:
            raise ComplianceError(2, f"disclosure and required tags alone exceed the {platform.value} limit")
        words = body.split(" ")
        while words and caption_length(compose(" ".join(words) + "…"), platform) > limit:
            words.pop()
        caption = compose(" ".join(words) + "…") if words else compose("")

    if not caption.startswith(AD_PREFIX + " "):  # pragma: no cover - guaranteed by construction
        raise ComplianceError(2, "caption must start with '#ad '")
    if platform is Platform.X and contains_url(caption):  # pragma: no cover - guaranteed by construction
        raise ComplianceError(9, "X caption contains a URL")
    return caption


def allowed_platforms(campaign: CampaignIn, enabled: Iterable[Platform] | None = None) -> list[Platform]:
    """Invariant 9. Platforms a clip of `campaign` may go to: campaign-allowed ∩ account-enabled, minus TikTok and X
    for political campaigns. Order follows the campaign's list."""
    enabled_set = set(enabled) if enabled is not None else set(Platform)
    out: list[Platform] = []
    for p in campaign.allowed_platforms:
        if p in enabled_set and p not in out and not (campaign.is_political and p in POLITICAL_BLOCKED_PLATFORMS):
            out.append(p)
    return out


def assert_platform_allowed(
    campaign: CampaignIn, platform: Platform, enabled: Iterable[Platform] | None = None
) -> None:
    """QA/publish gate (PRD F15, invariant 9): refuse a post to a platform the campaign doesn't allow."""
    if platform not in allowed_platforms(campaign, enabled):
        raise ComplianceError(9, f"platform {platform.value} is not allowed for campaign {campaign.name!r}")


# --------------------------------------------------------------------------------------------------
# Invariants 3 and 10: render manifest and duration
# --------------------------------------------------------------------------------------------------


def duration_problems(duration_s: float) -> list[str]:
    if not MIN_CLIP_S <= duration_s <= MAX_CLIP_S:
        return [f"duration {duration_s:.2f}s outside {MIN_CLIP_S:.0f}-{MAX_CLIP_S:.0f}s"]
    return []


def assert_duration_bounds(duration_s: float) -> None:
    """Invariant 10: clips are 10-90 s."""
    problems = duration_problems(duration_s)
    if problems:
        raise ComplianceError(10, problems[0])


def render_manifest_problems(manifest: RenderManifest) -> list[str]:
    """Every compliance problem with a render manifest (empty list = compliant). QA turns these into checks."""
    problems: list[str] = []
    if not manifest.has_ad_label:
        problems.append("no 'Ad' label")
    if manifest.ad_label_start_s > 0.0:
        problems.append(f"'Ad' label starts at {manifest.ad_label_start_s:.2f}s, must start at 0.0s")
    if manifest.ad_label_end_s < AD_LABEL_MIN_END_S:
        problems.append(f"'Ad' label ends at {manifest.ad_label_end_s:.2f}s, must last until >= {AD_LABEL_MIN_END_S}s")
    if not manifest.audio_source_only:
        problems.append("audio other than the source track is mapped")
    if (manifest.width, manifest.height) != (RENDER_WIDTH, RENDER_HEIGHT):
        problems.append(f"resolution {manifest.width}x{manifest.height}, expected {RENDER_WIDTH}x{RENDER_HEIGHT}")
    problems.extend(duration_problems(manifest.duration_s))
    problems.extend(ad_label_placement_problems(manifest))
    problems.extend(overlay_problems(manifest))
    problems.extend(layout_geometry_problems(manifest))
    return problems


def ad_label_placement_problems(manifest: RenderManifest) -> list[str]:
    """Invariant 3, layout 2+: the label's recorded box is inside the frame, outside every platform UI zone, and the
    label is drawn on a semi-opaque dark box (readable on bright or busy footage)."""
    if manifest.ad_label_layout < AD_LABEL_PLACEMENT_FROM:
        return []
    r = manifest.ad_label_rect
    if r is None:
        return ["no recorded 'Ad' label position"]
    problems: list[str] = []
    if r.x0 < 0 or r.y0 < 0 or r.x1 > RENDER_WIDTH or r.y1 > RENDER_HEIGHT:
        problems.append("'Ad' label runs outside the frame")
    for name, zone in ui_zones().items():
        if r.intersects(zone):
            problems.append(f"'Ad' label is under the {name}")
    if not manifest.ad_label_box:
        problems.append("'Ad' label has no semi-opaque dark background box")
    return problems


def overlay_problems(manifest: RenderManifest) -> list[str]:
    """Invariant 3 with a campaign overlay: the 'Ad' label stays clear of the overlay's visible pixels, and a
    full-duration overlay is on screen from 0.0 s to the end of the clip."""
    ov = manifest.overlay
    if ov is None:
        return []
    problems: list[str] = []
    if manifest.ad_label_rect is None:
        problems.append("clip has a campaign overlay but no recorded 'Ad' label position")
    elif manifest.ad_label_rect.intersects(ov.opaque_rect):
        problems.append("the campaign overlay covers the 'Ad' label")
    if ov.full_duration and (ov.start_s > 0.0 or ov.end_s < manifest.duration_s - 0.05):
        problems.append(
            f"campaign overlay shown {ov.start_s:.2f}-{ov.end_s:.2f}s, must cover the whole clip "
            f"(0.00-{manifest.duration_s:.2f}s)"
        )
    return problems


def _ui_zone(edge: str) -> Rect:
    return next(zone for name, zone in ui_zones().items() if f"({edge} " in name)


def layout_geometry_problems(manifest: RenderManifest) -> list[str]:
    """Invariant 3, label layout 3+ (any of the stacked / crop / fit layouts): the hook box, caption band, "Ad" label,
    campaign overlay and (stacked) the streamer's face are recorded and keep clear of each other:
    - the hook, the "Ad" label and the overlay's visible pixels never cover the face;
    - the "Ad" label overlaps neither the hook box nor the caption band;
    - the hook, the captions and the "Ad" label never cover the overlay's visible pixels (it stays unobstructed);
    - the captions and the hook stay out of the top and bottom platform UI zones (the label's own UI check is
      `ad_label_placement_problems`)."""
    if manifest.ad_label_layout < LAYOUT_GEOMETRY_FROM:
        return []
    problems: list[str] = []
    hook, captions, face = manifest.hook_rect, manifest.caption_rect, manifest.face_rect
    if manifest.hook_text and hook is None:
        problems.append("no recorded hook position")
    if captions is None:
        problems.append("no recorded caption band")
    if manifest.layout == "stacked" and (face is None or manifest.facecam_rect is None):
        problems.append("stacked layout without a recorded facecam panel and face")
    top, bottom = _ui_zone("top"), _ui_zone("bottom")
    for name, rect in (("caption band", captions), ("hook", hook)):
        if rect is None:
            continue
        if rect.x0 < 0 or rect.y0 < 0 or rect.x1 > RENDER_WIDTH or rect.y1 > RENDER_HEIGHT:
            problems.append(f"the {name} runs outside the frame")
        if rect.intersects(bottom):
            problems.append(f"the {name} is under the platform UI (bottom {UI_BOTTOM_PCT:g} %)")
        if rect.intersects(top):
            problems.append(f"the {name} is under the platform UI (top {UI_TOP_PX} px)")
    label = manifest.ad_label_rect
    if label is not None:
        for name, rect in (("hook", hook), ("caption band", captions)):
            if rect is not None and label.intersects(rect):
                problems.append(f"the 'Ad' label overlaps the {name}")
    ov = manifest.overlay.opaque_rect if manifest.overlay is not None else None
    if face is not None:
        for name, rect in (("hook", hook), ("'Ad' label", manifest.ad_label_rect), ("campaign overlay", ov)):
            if rect is not None and rect.intersects(face):
                problems.append(f"the {name} covers the streamer's face")
    if ov is not None:
        for name, rect in (("hook", hook), ("caption band", captions)):
            if rect is not None and rect.intersects(ov):
                problems.append(f"the {name} covers the campaign overlay")
    return problems


def assert_render_manifest(manifest: RenderManifest) -> None:
    """Invariants 3 and 10: 'Ad' label from 0.0 s to >= 3.0 s and clear of any campaign overlay, source audio
    only, 1080x1920, 10-90 s."""
    problems = render_manifest_problems(manifest)
    if problems:
        raise ComplianceError(3, "; ".join(problems))


# --------------------------------------------------------------------------------------------------
# Invariants 5, 6, 7, 8, 11: publishing gates
# --------------------------------------------------------------------------------------------------


def _require_aware(dt: datetime, what: str) -> None:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ComplianceError(None, f"{what} must be timezone-aware")


def assert_human_approved(approvals: Sequence[Approval], rendered_at: datetime) -> Approval:
    """Invariant 5. The latest operator decision made after the clip's latest render must be `approve`.

    Returns that approval. Approvals made before `rendered_at` are stale (a re-render needs a fresh approval).
    """
    _require_aware(rendered_at, "rendered_at")
    fresh: list[Approval] = []
    for a in approvals:
        _require_aware(a.decided_at, "approval.decided_at")
        if a.actor == "operator" and a.decided_at > rendered_at:
            fresh.append(a)
    if not fresh:
        raise ComplianceError(5, "no operator approval after the clip's latest render")
    latest = max(fresh, key=lambda a: a.decided_at)
    if latest.decision is not ApprovalDecision.APPROVE:
        raise ComplianceError(5, f"latest operator decision is {latest.decision.value}")
    return latest


def assert_evening_armed(evening: Evening | None) -> None:
    """Invariant 6: nothing publishes on an evening that was not armed (or was skipped)."""
    if evening is None or not evening.armed:
        raise ComplianceError(6, "evening is not armed")


class ExistingPost(NamedTuple):
    clip_id: int
    sha256: str
    platform: Platform


def assert_unique_post(clip_id: int, sha256: str, platform: Platform, existing: Iterable[ExistingPost]) -> None:
    """Invariant 7: one post per clip per platform, and the same clip file never goes to a platform twice."""
    for post in existing:
        if post.platform is not platform:
            continue
        if post.clip_id == clip_id:
            raise ComplianceError(7, f"clip {clip_id} already has a {platform.value} post")
        if post.sha256 == sha256:
            raise ComplianceError(7, f"this file was already posted to {platform.value} (clip {post.clip_id})")


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("[]", "")


def assert_no_engagement_fields(payload: Mapping[str, object]) -> None:
    """Invariant 8: no engagement fields (first_comment, likes, follows, DMs ...) anywhere in a request payload."""

    def walk(obj: object, path: str) -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                key = _normalize_key(str(k))
                if key in FORBIDDEN_PAYLOAD_FIELDS or key.endswith("first_comment"):
                    raise ComplianceError(8, f"forbidden engagement field in payload: {path}{k}")
                walk(v, f"{path}{k}.")
        elif isinstance(obj, list | tuple):
            for i, item in enumerate(obj):
                walk(item, f"{path}{i}.")

    walk(payload, "")


def _compact_key(key: str) -> str:
    return re.sub(r"[\[\]_\-\s]", "", key.lower())


def _is_true(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return isinstance(value, str | int) and str(value).strip().lower() in _TRUE_STRINGS


def _is_false(value: object) -> bool:
    if isinstance(value, bool):
        return not value
    return isinstance(value, str | int) and str(value).strip().lower() in _FALSE_STRINGS


def _walk_keys(obj: object, path: str = "") -> Iterable[tuple[str, str, object]]:
    """Yield (path, compact key, value) for every mapping key at any depth."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            yield f"{path}{k}", _compact_key(str(k)), v
            yield from _walk_keys(v, f"{path}{k}.")
    elif isinstance(obj, list | tuple):
        for i, item in enumerate(obj):
            yield from _walk_keys(item, f"{path}{i}.")


def assert_tiktok_disclosure(payload: Mapping[str, object], *, private: bool) -> None:
    """Invariant 4 for one TikTok request payload (bool values or their form-encoded strings).

    Live / dry_run: `privacy_level` must be exactly PUBLIC_TO_EVERYONE and `brand_content_toggle` true, and every
    privacy-level or brand-content-toggle key at any depth must agree.
    Private (the one exception to invariant 4): every privacy level must be exactly SELF_ONLY, the branded toggles must
    be sent and false, and no paid-partnership / commercial-disclosure / branded-content field may appear in any
    spelling. TikTok forbids branded content on a private post, and Upload-Post may publish that combination publicly.
    """
    entries = list(_walk_keys(payload))
    privacy = [(path, v) for path, key, v in entries if key.endswith(_PRIVACY_SUFFIX)]
    brand = [(path, v) for path, key, v in entries if key.endswith(_BRAND_CONTENT_SUFFIX)]
    if not private:
        if payload.get("privacy_level") != TIKTOK_LIVE_PRIVACY_LEVEL:
            raise ComplianceError(4, "TikTok privacy_level must be PUBLIC_TO_EVERYONE outside private mode")
        for path, v in privacy:
            if v != TIKTOK_LIVE_PRIVACY_LEVEL:
                raise ComplianceError(4, f"{path}={v!r}; outside private mode only PUBLIC_TO_EVERYONE is allowed")
        if not _is_true(payload.get("brand_content_toggle")):
            raise ComplianceError(4, "TikTok brand_content_toggle must be true outside private mode")
        for path, v in brand:
            if not _is_true(v):
                raise ComplianceError(4, f"{path}={v!r}; it must be true outside private mode")
        return

    if payload.get("privacy_level") is None:
        raise ComplianceError(4, "private TikTok payload has no privacy_level (the account default may be public)")
    for path, v in privacy:
        if v != TIKTOK_PRIVATE_PRIVACY_LEVEL:
            raise ComplianceError(4, f"private TikTok payload has {path}={v!r}; only SELF_ONLY is allowed")
    for toggle in TIKTOK_PRIVATE_FALSE_TOGGLES:
        if toggle not in payload:
            raise ComplianceError(4, f"private TikTok payload must send {toggle}=false explicitly")
    for path, key, v in entries:
        if key.endswith((_BRAND_CONTENT_SUFFIX, _BRAND_ORGANIC_SUFFIX)) and not _is_false(v):
            raise ComplianceError(4, f"private TikTok payload has branded field {path}={v!r}; it must be false")
        if any(fragment in key for fragment in TIKTOK_PRIVATE_FORBIDDEN_KEY_FRAGMENTS):
            raise ComplianceError(4, f"private TikTok payload must not contain branded field {path}")


def assert_slot_in_window(slot_at: datetime, window_start: time, window_end: time, tz: tzinfo) -> None:
    """Invariant 11: a publish slot falls inside the operator window [start, end) in the operator's timezone."""
    _require_aware(slot_at, "slot_at")
    local = slot_at.astimezone(tz).time().replace(tzinfo=None)
    if not window_start <= local < window_end:
        raise ComplianceError(11, f"slot {local:%H:%M} outside operator window {window_start:%H:%M}-{window_end:%H:%M}")


# --------------------------------------------------------------------------------------------------
# finder-v3 (invariants 13-16)
# --------------------------------------------------------------------------------------------------


def _norm_quote(text: str) -> str:
    for _ in range(3):  # HTML entities, even double-escaped ("&amp;#x27;" -> "'"), read as the characters they encode
        plain = html.unescape(text)
        if plain == text:
            break
        text = plain
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"[\u2018\u2019\u201c\u201d\"'`*_~]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def quote_on_page(quote: str, page_text: str) -> bool:
    """The quote (or every part of it around '...') is in the page text, ignoring case, quote marks and spacing."""
    page = _norm_quote(page_text)
    parts = [_norm_quote(p) for p in re.split(r"\.\.\.|\u2026", quote) if _norm_quote(p)]
    return bool(parts) and all(p in page for p in parts)


def assert_rules_all_supported(rules: Sequence[CampaignRule], page_text: str) -> None:
    """Invariant 16: automation makes a campaign ACTIVE only when every rule read from its brief is supported and
    each one is quoted from the page it was read from. Anything else registers it PAUSED (or not at all)."""
    if not rules:
        raise ComplianceError(16, "no rules were read from the brief; a campaign with no rules is never activated")
    for r in rules:
        if r.verdict is not RuleVerdict.SUPPORTED:
            raise ComplianceError(16, f"rule not supported ({r.verdict.value}): {r.text[:120]!r}")
        if not quote_on_page(r.text, page_text):
            raise ComplianceError(16, f"rule is not quoted from the brief: {r.text[:120]!r}")


def campaign_rule_problems(
    campaign: CampaignIn,
    *,
    status: CampaignStatus,
    duration_s: float,
    captions: Mapping[Platform, str],
    manifest: RenderManifest | None = None,
    source_recorded_at: datetime | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Invariant 13: a rendered clip against its campaign's rules (run before Telegram approval and again before
    publishing). Empty when it complies."""
    problems: list[str] = []
    if status is not CampaignStatus.ACTIVE:
        problems.append(f"campaign is {status.value}: nothing is published for it")
    if any(r.verdict is not RuleVerdict.SUPPORTED for r in campaign.rules):
        problems.append("campaign has a rule that is not supported")
    if campaign.min_clip_s is not None and duration_s < campaign.min_clip_s - 0.05:
        problems.append(f"clip is {duration_s:.1f}s; the campaign needs at least {campaign.min_clip_s:g}s")
    if campaign.max_clip_s is not None and duration_s > campaign.max_clip_s + 0.05:
        problems.append(f"clip is {duration_s:.1f}s; the campaign allows at most {campaign.max_clip_s:g}s")
    for platform, text in captions.items():
        if platform not in campaign.allowed_platforms:
            problems.append(f"{platform.value} is not a platform of this campaign")
        if not (text == AD_PREFIX or text.startswith(AD_PREFIX + " ")):
            problems.append(f"{platform.value} caption does not start with {AD_PREFIX.strip()}")
        for tag in campaign.required_tags:
            if platform is Platform.X and contains_url(tag):
                continue
            if not has_tag(text, tag):
                problems.append(f"{platform.value} caption is missing the required text {tag!r}")
    if campaign.overlay is not None:
        ov = manifest.overlay if manifest is not None else None
        if ov is None:
            problems.append("the campaign overlay is not on the clip")
        elif campaign.overlay.full_duration and not ov.full_duration:
            problems.append("the campaign overlay must cover the whole clip")
    if campaign.recent_vod_days is not None:
        if source_recorded_at is not None:
            age = ((now or datetime.now(source_recorded_at.tzinfo)) - source_recorded_at).total_seconds() / 86400
            if age > campaign.recent_vod_days:
                problems.append(
                    f"footage is {age:.0f} days old; the campaign takes the last {campaign.recent_vod_days} days"
                )
        elif campaign.rules:
            # A campaign set up by discovery has its sources registered with their recording time; an unknown time
            # cannot be shown to be recent. (Hand-registered campaigns keep the operator's check at registration.)
            problems.append("the footage's recording time is unknown, and the campaign takes recent streams only")
    return problems


def assert_campaign_rules(
    campaign: CampaignIn,
    *,
    status: CampaignStatus,
    duration_s: float,
    captions: Mapping[Platform, str],
    manifest: RenderManifest | None = None,
    source_recorded_at: datetime | None = None,
    now: datetime | None = None,
) -> None:
    problems = campaign_rule_problems(
        campaign, status=status, duration_s=duration_s, captions=captions, manifest=manifest,
        source_recorded_at=source_recorded_at, now=now,
    )  # fmt: skip
    if problems:
        raise ComplianceError(13, "; ".join(problems))


CR_AUTOMATION_HOSTS = ("contentrewards.com",)


def assert_automation_host(url: str) -> None:
    """Invariant 14: browser automation only on contentrewards.com (Whop's terms ban automated access; Whop-hosted
    campaigns get Telegram buttons instead)."""
    if hosted_on(url) != "contentrewards":
        raise ComplianceError(
            14, f"browser automation is only allowed on contentrewards.com, not {urlsplit(url).netloc}"
        )


# Invariant 14, documentation pages (operator approval 2026-12-04): a requirement document a campaign links to may be
# read, read-only and signed out (plain HTTP, or a fresh headless browser with no cookies when the page needs
# JavaScript). Never whop.com (its terms ban automated access), platforms, Vyro, chat invites, or Content Rewards
# (whose pages only the paced browser reads).
DOC_REFUSED_DOMAINS = (
    *_REFUSED_DOMAINS, *_YOUTUBE_DOMAINS, *_KICK_DOMAINS, *_TWITCH_DOMAINS,
    "whop.com", "snapchat.com", "discord.com", "discord.gg", "t.me", "telegram.me", "linktr.ee",
    # platform media CDNs (YouTube and Twitch images and video)
    "ytimg.com", "ggpht.com", "googlevideo.com", "jtvnw.net", "ttvnw.net", "twitchcdn.net",
)  # fmt: skip


def _private_host(host: str) -> bool:
    """localhost, or an IP literal that is loopback, private, link-local or reserved (page text is untrusted)."""
    import ipaddress

    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast


def is_readable_doc_url(url: str) -> bool:
    """Invariant 14: True if `url` is an http(s) page the documentation reader (or the campaign-asset fetcher) may
    open: not a refused host, not a local or private address."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().rstrip(".")
    return (
        parts.scheme.lower() in ("http", "https")
        and bool(host)
        and not _host_matches(host, DOC_REFUSED_DOMAINS)
        and not _private_host(host)
    )


def assert_doc_url(url: str) -> None:
    """Invariant 14: the documentation reader never opens a refused host (also checked for every redirect)."""
    if not is_readable_doc_url(url):
        raise ComplianceError(14, f"not a documentation page we may read: {urlsplit(url).netloc or url[:80]}")


class PaceCounts(NamedTuple):
    seconds_since_last_join: float | None
    seconds_since_last_action: float | None


# Invariant 15 (Carson, 2026-12-06: "I approve removing the rule check and campaign enrollment limits"; joins "spaced
# a few minutes apart in random time intervals"): no count limit, but two joins are never closer than this floor,
# whatever config says. Config draws each gap at random from `crweb.join_spacing_s` (low >= this floor).
MIN_JOIN_GAP_S = 120.0


def assert_pace(kind: str, counts: PaceCounts, *, join_gap_s: float, min_spacing_s: float) -> None:
    """Invariant 15: joins one at a time, at least `join_gap_s` apart (never under MIN_JOIN_GAP_S); every Content
    Rewards action at least `min_spacing_s` after the previous one."""
    gap = max(join_gap_s, MIN_JOIN_GAP_S)
    if kind == "join" and counts.seconds_since_last_join is not None and counts.seconds_since_last_join < gap:
        raise ComplianceError(15, f"last join {counts.seconds_since_last_join:.0f}s ago (min {gap:.0f}s between joins)")
    if counts.seconds_since_last_action is not None and counts.seconds_since_last_action < min_spacing_s:
        raise ComplianceError(
            15, f"last Content Rewards action {counts.seconds_since_last_action:.0f}s ago (min {min_spacing_s:.0f}s)"
        )
