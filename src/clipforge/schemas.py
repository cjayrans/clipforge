"""Interface contract shared by every clipforge module.

Phase 0 owns this file. Phase 1 branches code against it and must not edit it; propose changes in
docs/contract-requests/<branch>.md instead. See docs/ARCHITECTURE.md for how each model is used.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

# --------------------------------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------------------------------


class Marketplace(StrEnum):
    CONTENT_REWARDS = "content_rewards"
    VYRO = "vyro"


class Platform(StrEnum):
    TIKTOK = "tiktok"
    INSTAGRAM = "instagram"
    YOUTUBE = "youtube"
    X = "x"


class CampaignStatus(StrEnum):
    ACTIVE = "active"
    DRAINED = "drained"
    ENDED = "ended"
    # finder-v3: a campaign whose brief has a rule we cannot support (or cannot read clearly). Nothing is downloaded,
    # ranked, rendered or published for it, exactly like drained; the operator (or a later release) re-activates it.
    PAUSED = "paused"


class SourceStatus(StrEnum):
    REGISTERED = "registered"
    DOWNLOADED = "downloaded"
    TRANSCRIBED = "transcribed"
    RANKED = "ranked"
    FAILED = "failed"
    PURGED = "purged"


class ClipState(StrEnum):
    CANDIDATE = "candidate"
    RENDERED = "rendered"
    QA_FAILED = "qa_failed"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    SCHEDULED = "scheduled"
    PUBLISHED = "published"
    EXPIRED = "expired"


CLIP_TRANSITIONS: dict[ClipState, frozenset[ClipState]] = {
    ClipState.CANDIDATE: frozenset({ClipState.RENDERED, ClipState.EXPIRED}),
    ClipState.RENDERED: frozenset({ClipState.QA_FAILED, ClipState.PENDING_REVIEW}),
    ClipState.QA_FAILED: frozenset(),
    # A re-render (new hook / shorter) sends a clip back to RENDERED and requires a fresh approval.
    ClipState.PENDING_REVIEW: frozenset(
        {ClipState.APPROVED, ClipState.REJECTED, ClipState.RENDERED, ClipState.EXPIRED}
    ),
    ClipState.APPROVED: frozenset({ClipState.SCHEDULED, ClipState.RENDERED, ClipState.EXPIRED}),
    ClipState.REJECTED: frozenset(),
    ClipState.SCHEDULED: frozenset({ClipState.PUBLISHED, ClipState.APPROVED, ClipState.EXPIRED}),
    ClipState.PUBLISHED: frozenset(),
    ClipState.EXPIRED: frozenset(),
}


class PostState(StrEnum):
    QUEUED = "queued"
    PUBLISHING = "publishing"
    LIVE = "live"
    FAILED = "failed"


# Phase 0 addition (ARCHITECTURE.md §2). A retry re-sends the same post row (request_id = post id); no new state.
POST_TRANSITIONS: dict[PostState, frozenset[PostState]] = {
    PostState.QUEUED: frozenset({PostState.PUBLISHING, PostState.FAILED}),
    PostState.PUBLISHING: frozenset({PostState.LIVE, PostState.FAILED}),
    PostState.LIVE: frozenset(),
    # Operator repair only (`cf post repair`, publish/repair.py): a post marked failed that Upload-Post reports as
    # completed goes back to PUBLISHING so the poller can finish it. Never re-sent: it keeps its upload_post_job.
    PostState.FAILED: frozenset({PostState.PUBLISHING}),
}


class SubmissionState(StrEnum):
    AWAITING = "awaiting"
    SUBMITTED = "submitted"
    MISSED = "missed"


# Phase 0 addition (ARCHITECTURE.md §2).
SUBMISSION_TRANSITIONS: dict[SubmissionState, frozenset[SubmissionState]] = {
    SubmissionState.AWAITING: frozenset({SubmissionState.SUBMITTED, SubmissionState.MISSED}),
    SubmissionState.SUBMITTED: frozenset(),
    SubmissionState.MISSED: frozenset(),
}


class BrandDecision(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    PAID = "paid"


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class RejectReason(StrEnum):
    OFF_BRIEF = "off_brief"
    BORING = "boring"
    BAD_CROP = "bad_crop"
    BAD_CAPTIONS = "bad_captions"
    OTHER = "other"


class PublishMode(StrEnum):
    DRY_RUN = "dry_run"
    PRIVATE = "private"
    LIVE = "live"


class CropMode(StrEnum):
    FACE = "face"
    CENTER = "center"
    FIT_BLUR = "fit_blur"
    # Layouts (feat/reframe): a full-height 9:16 gameplay crop, and the facecam-on-top stack.
    GAME_CROP = "game_crop"
    STACKED = "stacked"


# Campaign layout setting ("auto" picks stacked > crop > fit per clip) and the layout a clip was rendered with.
LayoutName = Literal["auto", "stacked", "crop", "fit"]
RenderedLayout = Literal["fit", "crop", "stacked"]


class SourceHost(StrEnum):
    """Phase 0 addition: how a source URL is classified (compliance.classify_source_host).

    Downloadable: GDRIVE, DROPBOX, DIRECT, INBOX, and TWITCH only with campaign permission.
    Never downloaded: YOUTUBE, KICK, OTHER.
    """

    GDRIVE = "gdrive"
    DROPBOX = "dropbox"
    TWITCH = "twitch"
    DIRECT = "direct"
    INBOX = "inbox"
    YOUTUBE = "youtube"
    KICK = "kick"
    OTHER = "other"


# --------------------------------------------------------------------------------------------------
# Campaigns and sources
# --------------------------------------------------------------------------------------------------

Usd = Annotated[float, Field(ge=0)]


class OverlayPosition(BaseModel):
    """Centre of a campaign overlay image, in percent of the 1080x1920 frame."""

    model_config = ConfigDict(extra="forbid")

    x_pct: float = Field(default=50.0, ge=0, le=100)
    y_pct: float = Field(ge=0, le=100)


class CampaignOverlay(BaseModel):
    """A campaign-supplied image (PNG with alpha) composited over every clip of that campaign.

    Render places it, keeps the "Ad" label clear of it and refuses any placement that would cover the captions,
    the hook or the platform UI zones (render.campaign_overlay). The file lives under `campaigns/assets/` and is
    not committed.
    """

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, description="Repo-relative path, under campaigns/assets/, of a .png file.")
    # 2026-12-04 (contract change, flagged in PR #20): "tag" (default) places the image like clippers place a
    # streamer tag: small, top-left of the gameplay (under the facecam panel when stacked, under the top platform UI
    # otherwise), never in the middle of the action; `position` is ignored and `scale` is capped
    # (render.campaign_overlay.TAG_MAX_SCALE). "fixed" uses `position` and `scale` as given.
    anchor: Literal["tag", "fixed"] = "tag"
    position: OverlayPosition | None = None
    scale: float = Field(gt=0, le=1, description="Image width as a fraction of the 1080 px frame width.")
    full_duration: bool = Field(
        default=True, description="True: shown for the whole clip. False: shown from the end of the hook."
    )

    @field_validator("path")
    @classmethod
    def _path_under_assets(cls, v: str) -> str:
        parts = v.replace("\\", "/").split("/")
        if v.startswith("/") or ".." in parts or parts[:2] != ["campaigns", "assets"] or len(parts) < 3:
            raise ValueError("overlay.path must be a relative path under campaigns/assets/")
        if not v.lower().endswith(".png"):
            raise ValueError("overlay.path must be a .png file")
        return v

    @model_validator(mode="after")
    def _fixed_needs_position(self) -> CampaignOverlay:
        if self.anchor == "fixed" and self.position is None:
            raise ValueError("overlay.anchor 'fixed' needs a position")
        return self


class FacecamBoxPct(BaseModel):
    """Manual facecam box of a campaign's footage, in percent of the source frame (top-left corner and size), so it
    holds for any VOD resolution. Overrides facecam detection (render.facecam)."""

    model_config = ConfigDict(extra="forbid")

    x_pct: float = Field(ge=0, lt=100)
    y_pct: float = Field(ge=0, lt=100)
    w_pct: float = Field(gt=0, le=100)
    h_pct: float = Field(gt=0, le=100)

    @model_validator(mode="after")
    def _inside_frame(self) -> FacecamBoxPct:
        if self.x_pct + self.w_pct > 100 + 1e-9 or self.y_pct + self.h_pct > 100 + 1e-9:
            raise ValueError("facecam_box runs outside the frame (x_pct + w_pct and y_pct + h_pct must be <= 100)")
        return self


# --------------------------------------------------------------------------------------------------
# finder-v3: campaign rules (discovery, rule check, rule-gap log)
# --------------------------------------------------------------------------------------------------


class RuleCategory(StrEnum):
    CAPTION_TAGS = "caption_tags"
    REQUIRED_OVERLAY = "required_overlay"
    DISCLOSURE = "disclosure"
    PLATFORMS = "platforms"
    FOOTAGE_SOURCE = "footage_source"
    RECENCY_WINDOW = "recency_window"
    CLIP_LENGTH = "clip_length"
    ACCOUNT_REQUIREMENTS = "account_requirements"
    BANNED_CONTENT = "banned_content"
    POSTING_LIMITS = "posting_limits"
    AUDIO_REQUIREMENTS = "audio_requirements"
    SUBMISSION_TIMING = "submission_timing"
    OTHER = "other"


class RuleVerdict(StrEnum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNCLEAR = "unclear"


class CampaignRule(BaseModel):
    """One rule read from a campaign page, with the verdict the code (not the model) gave it.

    `text` is a verbatim quote of the page; `capability` names the pipeline capability that enforces it (see
    discover/capabilities.py), `params` its values (tags, seconds, channels...). `why` says why it is not supported.
    """

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=1000)
    category: RuleCategory
    capability: str | None = Field(default=None, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    verdict: RuleVerdict
    why: str = Field(default="", max_length=400)
    enhancement: str = Field(default="", max_length=300)
    # finder-v3: unclear before joining ONLY because its details show after joining (no channel login on the public
    # page, "see the requirement doc", hidden requirements). It does not block the join; the post-join check of the
    # full brief decides (anything still unsupported or unclear pauses the campaign). Never set on unsupported rules.
    deferred: bool = False


HostedOn = Literal["contentrewards", "whop", "other"]


def hosted_on(url: str) -> HostedOn:
    """Where a campaign page lives. Browser automation is only ever allowed on contentrewards.com (Whop's terms ban
    automated access, COMPLIANCE.md invariant 14)."""
    host = (re.sub(r"^[a-z]+://", "", url.strip().lower()).split("/", 1)[0]).split(":", 1)[0]
    if host == "contentrewards.com" or host.endswith(".contentrewards.com"):
        return "contentrewards"
    if host == "whop.com" or host.endswith(".whop.com"):
        return "whop"
    return "other"


class CampaignIn(BaseModel):
    """What the operator registers from a campaign brief (Claude chat produces this JSON)."""

    model_config = ConfigDict(extra="forbid")

    marketplace: Marketplace
    name: str = Field(min_length=1, max_length=200)
    url: HttpUrl
    submission_url: HttpUrl
    cpm_usd: Usd
    min_payout_usd: Usd = Field(default=0.0, description="null in the JSON (not known yet) is stored as 0.")
    min_views_per_post: int = Field(default=0, ge=0, description="null in the JSON is stored as 0.")
    per_clip_cap_usd: Usd | None = None
    budget_remaining_usd: Usd | None = None
    approval_rate_pct: float | None = Field(default=None, ge=0, le=100)
    allowed_platforms: list[Platform] = Field(min_length=1)
    required_tags: list[str] = Field(
        default_factory=list,
        description="Text every caption must end with (tags, or a link like a channel URL), in this order. "
        "The JSON may also call it `required_caption_tags`.",
    )
    disclosure_text: str = "#ad"
    rules_notes: str = ""
    is_political: bool = False
    priority: int = Field(default=0, description="Higher publishes first when slots are scarce.")
    source_urls: list[HttpUrl] = Field(default_factory=list)
    # Added for game/publisher campaigns (docs/CAMPAIGNS.md). All optional, so older entries stay valid.
    content_kind: Literal["talk", "game"] = "talk"
    footage_mode: Literal["supplied", "streamer_stream", "own_gameplay", "official_broadcast"] = "supplied"
    allow_stream_download: bool = Field(
        default=False,
        description="True only when the campaign rules explicitly allow downloading the streamer's Twitch VODs/clips.",
    )
    cpm_by_platform: dict[Platform, Usd] = Field(default_factory=dict, description="Overrides cpm_usd per platform.")
    min_payout_by_platform: dict[Platform, Usd] = Field(default_factory=dict)
    unpaid_viewer_countries: list[str] = Field(
        default_factory=list, description="Views from these countries earn nothing; record them from the brief."
    )
    participants: int | None = Field(default=None, ge=0)
    budget_total_usd: Usd | None = None
    # Added for campaigns with an overlay, a caption tone or stream-only footage. All optional and generic: a new
    # campaign is one JSON file (plus its assets), never a code change.
    overlay: CampaignOverlay | None = None
    copy_style_notes: str = Field(
        default="", max_length=1000, description="Tone for hooks and captions from the brief, fed to the copy prompt."
    )
    stream_channels: list[str] = Field(
        default_factory=list,
        description="Twitch channel logins whose VODs may be downloaded; empty = any registered Twitch URL.",
    )
    max_source_minutes: int | None = Field(
        default=None, ge=1, description="Download only the first N minutes of a stream source (Twitch)."
    )
    # Added for moments-v2: propose new recent VODs of `stream_channels` in Telegram (the operator taps Add to register
    # one; nothing is registered automatically). `recent_vod_days` comes from the brief's "recent VODs" rule.
    auto_propose_vods: bool = False
    recent_vod_days: int | None = Field(default=None, ge=1, le=60)
    # Added for moment selection (docs/research/clipping-gta6-moment-types.md): the name of a file in
    # config/moment_profiles/ (archetypes, weights, gates, window rules). None keeps the transcript-window ranker.
    moment_profile: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    # Added for layouts (feat/reframe): how game footage is laid out in the 9:16 frame. "auto": facecam on top of a
    # gameplay crop when a facecam is found, else a full-height gameplay crop, else the blurred-background fit.
    layout: LayoutName = "auto"
    facecam_box: FacecamBoxPct | None = Field(
        default=None, description="Manual facecam box (percent of the source frame); skips facecam detection."
    )
    # Added for finder-v3 (all optional, so older entries stay valid). `auto_register_vods`: when the chat recorder
    # sees a stream of `stream_channels` end, its archive VOD is registered as a source by itself (still through
    # compliance.assert_registered_source, invariant 1). Set only from a rule that allows recent stream VODs.
    auto_register_vods: bool = False
    min_clip_s: float | None = Field(default=None, ge=10, le=90, description="Shortest clip the brief allows.")
    max_clip_s: float | None = Field(default=None, ge=10, le=90, description="Longest clip the brief allows.")
    rules: list[CampaignRule] = Field(
        default_factory=list, description="Every rule read from the brief, with its verdict (discovery fills this)."
    )
    source_page_url: HttpUrl | None = Field(default=None, description="The page the rules were read from.")
    # Added 2026-12-08 (streamers by game): the account's niche is one game, but a streamer campaign covers every
    # stream. When set, only the parts of a stream where this Twitch category was live are clipped (category timeline
    # recorded while live, else viewer clips' categories); a VOD with none of it is not registered.
    twitch_game: str | None = Field(default=None, min_length=1, max_length=100)

    @property
    def hosted_on(self) -> HostedOn:
        return hosted_on(str(self.url))

    @model_validator(mode="after")
    def _clip_length_order(self) -> CampaignIn:
        if self.min_clip_s is not None and self.max_clip_s is not None and self.min_clip_s > self.max_clip_s:
            raise ValueError("min_clip_s is longer than max_clip_s")
        return self

    @model_validator(mode="after")
    def _auto_vods_need_channels(self) -> CampaignIn:
        if self.auto_register_vods and not (self.allow_stream_download and self.stream_channels):
            raise ValueError("auto_register_vods needs allow_stream_download and stream_channels")
        return self

    @model_validator(mode="after")
    def _layout_fits_content(self) -> CampaignIn:
        if self.content_kind == "talk" and self.layout == "stacked":
            raise ValueError("layout 'stacked' needs game footage with a facecam (content_kind 'game')")
        return self

    @model_validator(mode="after")
    def _vod_proposals_need_channels(self) -> CampaignIn:
        if self.auto_propose_vods and not (
            self.allow_stream_download and self.stream_channels and self.recent_vod_days
        ):
            raise ValueError("auto_propose_vods needs allow_stream_download, stream_channels and recent_vod_days")
        return self

    @model_validator(mode="before")
    @classmethod
    def _caption_tags_alias(cls, data: object) -> object:
        """`required_caption_tags` is another name for `required_tags` (one of the two, not both)."""
        if isinstance(data, dict) and "required_caption_tags" in data:
            if "required_tags" in data:
                raise ValueError("give required_tags or required_caption_tags, not both")
            data = {**data, "required_tags": data["required_caption_tags"]}
            del data["required_caption_tags"]
        return data

    @field_validator("min_payout_usd", "min_views_per_post", mode="before")
    @classmethod
    def _unknown_is_zero(cls, v: object) -> object:
        return 0 if v is None else v

    @field_validator("stream_channels")
    @classmethod
    def _channel_logins(cls, v: list[str]) -> list[str]:
        out = [c.strip().lower() for c in v if c.strip()]
        for c in out:
            if not re.fullmatch(r"[a-z0-9_]{1,25}", c):
                raise ValueError(f"stream_channels: {c!r} is not a Twitch login (letters, digits, underscore)")
        return out

    def cpm_for(self, platform: Platform) -> float:
        """Rate per 1,000 views on one platform (falls back to cpm_usd)."""
        return self.cpm_by_platform.get(platform, self.cpm_usd)

    def min_payout_for(self, platform: Platform) -> float:
        return self.min_payout_by_platform.get(platform, self.min_payout_usd)

    @property
    def slug(self) -> str:
        """Phase 0 addition: filesystem-safe name, used for `inbox/<slug>/`."""
        return slugify(self.name)


def slugify(text: str) -> str:
    """Phase 0 addition: lowercase ASCII words joined by '-'.

    'Some Streamer Clipping (Agency)' -> 'some-streamer-clipping-agency'.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "campaign"


class Campaign(CampaignIn):
    model_config = ConfigDict(extra="forbid")

    id: int
    status: CampaignStatus
    created_at: datetime


class Source(BaseModel):
    """Phase 0 addition: one registered footage file of a campaign (mirrors the `sources` table)."""

    id: int
    campaign_id: int
    url: str = Field(description="Normalized URL as registered (http(s) or file://inbox/...).")
    status: SourceStatus = SourceStatus.REGISTERED
    sha256: str | None = None
    local_path: str | None = None
    duration_s: float | None = Field(default=None, ge=0)
    fail_reason: str | None = Field(default=None, description="e.g. 'no_speech' (PRD F17), 'host_refused'.")
    folder_url: str | None = Field(default=None, description="Folder link this file was listed from (PRD F17).")
    downloaded_at: datetime | None = None
    purged_at: datetime | None = None
    recorded_at: datetime | None = Field(default=None, description="finder-v3: when the footage was recorded.")


# --------------------------------------------------------------------------------------------------
# Transcription
# --------------------------------------------------------------------------------------------------


class Word(BaseModel):
    text: str
    start_s: float = Field(ge=0)
    end_s: float = Field(ge=0)
    prob: float | None = Field(default=None, ge=0, le=1)


class Segment(BaseModel):
    text: str
    start_s: float = Field(ge=0)
    end_s: float = Field(ge=0)


class Transcript(BaseModel):
    source_id: int
    provider: Literal["groq", "faster_whisper"]
    model: str
    language: str | None = None
    words: list[Word]
    segments: list[Segment]
    duration_s: float = Field(ge=0)


# --------------------------------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------------------------------


class Window(BaseModel):
    window_id: str
    source_id: int
    start_s: float = Field(ge=0)
    end_s: float = Field(ge=0)
    text: str
    prescore: float = 0.0

    @model_validator(mode="after")
    def _length(self) -> Window:
        length = self.end_s - self.start_s
        if not 20.0 <= length <= 75.0:
            raise ValueError(f"window length {length:.1f}s outside 20-75s")
        return self


class WindowScore(BaseModel):
    """One item of the Haiku `score_windows` tool output."""

    window_id: str
    score: int = Field(ge=0, le=100)
    standalone: bool = Field(description="Makes sense with no prior context.")
    brief_ok: bool = Field(description="Complies with the campaign brief and rules.")
    hook_potential: int = Field(ge=0, le=10)
    trim_start_s: float | None = None
    trim_end_s: float | None = None
    reasons: str = Field(max_length=400)


class PlatformCaption(BaseModel):
    platform: Platform
    text: str


class ClipCopy(BaseModel):
    """Sonnet output for one candidate; captions are normalised by compliance.normalize_caption."""

    hook: str = Field(max_length=60, description="On-screen hook, at most 8 words.")
    youtube_title: str = Field(max_length=60)
    captions: list[PlatformCaption]

    @model_validator(mode="after")
    def _hook_words(self) -> ClipCopy:
        if len(self.hook.split()) > 8:
            raise ValueError("hook must be 8 words or fewer")
        return self


class GateResult(BaseModel):
    """Added for moment selection: one gate a moment candidate went through. `passed` None = not evaluated (the
    signal it needs was unavailable)."""

    name: str
    passed: bool | None
    detail: str = ""


# finder-v3 adds the crowd-first finders: Twitch viewer clips, our chat recording, both (crowd), the Gemini skim.
FoundBy = Literal["content", "signals", "both", "crowd_clips", "chat", "crowd", "skim"]


class MomentScore(BaseModel):
    """Added for moment selection: how the moment ranker judged a candidate (stored per candidate for calibration).

    `scores` maps each rubric criterion of the profile (e.g. hook, arc, arousal, sendability, clarity, density) to
    0-10; `weighted` is the profile-weighted sum on a 0-100 scale after skip-rule penalties. `review_flags` are content
    flags (e.g. sexual, graphic) shown on the Telegram preview: never an auto-reject.
    moments-v2: `found_by` says which finder proposed the candidate (the content pass over the transcript, the cheap
    audio/transcript signals, or both); `vision` holds the keyframe check result when one ran.
    """

    profile: str
    weights_version: str
    archetype: str
    scores: dict[str, int] = Field(default_factory=dict)
    weighted: float = Field(ge=0, le=100)
    reason: str = Field(default="", max_length=300)
    skip_flags: list[str] = Field(default_factory=list)
    review_flags: list[str] = Field(default_factory=list)
    gates: list[GateResult] = Field(default_factory=list)
    found_by: FoundBy | None = None
    content_confidence: float | None = Field(default=None, ge=0, le=1)
    vision: dict[str, Any] | None = None
    # finder-v3: crowd score (viewer clips + chat spikes, 0-100), watched score (Gemini rubric, 0-100), the crowd
    # evidence in words, and Gemini's verdict. `weighted` is then the profile blend of the two.
    crowd_score: float | None = Field(default=None, ge=0, le=100)
    watched_score: float | None = Field(default=None, ge=0, le=100)
    crowd_evidence: str = Field(default="", max_length=600)
    gemini: dict[str, Any] | None = None

    @field_validator("scores")
    @classmethod
    def _score_range(cls, v: dict[str, int]) -> dict[str, int]:
        for key, value in v.items():
            if not 0 <= value <= 10:
                raise ValueError(f"score {key} must be 0-10, got {value}")
        return v


class Candidate(BaseModel):
    id: int | None = None
    source_id: int
    start_s: float
    end_s: float
    score: int
    standalone: bool
    brief_ok: bool
    reasons: str
    copy_: ClipCopy | None = Field(default=None, alias="copy")
    prompt_version: str
    state: ClipState = ClipState.CANDIDATE
    moment: MomentScore | None = None  # set by the moment ranker only


# --------------------------------------------------------------------------------------------------
# Rendering and QA
# --------------------------------------------------------------------------------------------------


class PxBox(BaseModel):
    """A box in source pixels (x/y top-left)."""

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(gt=0)
    h: int = Field(gt=0)


class CropKeyframe(BaseModel):
    """Left edge of a moving crop at `t` seconds after the shot starts (linear in between)."""

    t: float = Field(ge=0)
    x: int = Field(ge=0)


class ShotCrop(BaseModel):
    start_s: float
    end_s: float
    mode: CropMode
    x: int = Field(ge=0, description="Left edge of the crop in source pixels (ignored for fit_blur).")
    w: int = Field(gt=0)
    h: int = Field(gt=0)
    # Layouts (feat/reframe). game_crop / stacked: the gameplay crop's top edge, its camera mode and, when it moves,
    # its path (keyframes; `x` is then the first position). stacked: the facecam box drawn in the top panel.
    y: int = Field(default=0, ge=0)
    camera: Literal["stationary", "tracking"] = "stationary"
    keyframes: list[CropKeyframe] = Field(default_factory=list)
    facecam: PxBox | None = None


class CropPlan(BaseModel):
    src_w: int
    src_h: int
    shots: list[ShotCrop]


class Rect(BaseModel):
    """Pixel rectangle in the 1080x1920 frame: x0/y0 inclusive, x1/y1 exclusive."""

    x0: int
    y0: int
    x1: int
    y1: int

    def intersects(self, other: Rect) -> bool:
        return self.x0 < other.x1 and other.x0 < self.x1 and self.y0 < other.y1 and other.y0 < self.y1


class OverlayManifest(BaseModel):
    """The campaign overlay as rendered: placed image rect, its visible (non-transparent) part, and timing."""

    image_sha256: str
    rect: Rect
    opaque_rect: Rect
    start_s: float
    end_s: float
    full_duration: bool


class RenderManifest(BaseModel):
    clip_path: str
    candidate_id: int
    account_set: str
    style_preset: str
    width: int
    height: int
    fps: float
    duration_s: float
    has_ad_label: bool
    ad_label_start_s: float
    ad_label_end_s: float
    hook_text: str
    hook_end_s: float
    audio_source_only: bool = Field(description="True when only the source audio stream is mapped.")
    sha256: str
    # Where the "Ad" label was drawn, and the campaign overlay if the campaign has one (invariant 3: never overlap).
    ad_label_rect: Rect | None = None
    overlay: OverlayManifest | None = None
    # Label layout version (compliance.AD_LABEL_LAYOUT). 1 = before 2026-11-25 (top-left corner, under the platform
    # UI); 2 = below the hook, out of the platform UI zones, on a semi-opaque dark box. Older manifests default to 1.
    ad_label_layout: int = Field(default=1, ge=1)
    ad_label_box: bool = Field(default=False, description="The label style draws a semi-opaque dark box behind it.")
    # Layouts (feat/reframe; label layout 3). Older manifests read as "fit" with no recorded geometry.
    layout: RenderedLayout = "fit"
    layout_reason: str = Field(default="", description="Why this layout (e.g. why auto skipped stacked).")
    hook_rect: Rect | None = Field(default=None, description="Box reserved for the hook (largest possible size).")
    caption_rect: Rect | None = Field(default=None, description="Band every caption line stays inside.")
    face_rect: Rect | None = Field(default=None, description="Stacked: the streamer's face in the output frame.")
    facecam_rect: Rect | None = Field(default=None, description="Stacked: the facecam panel in the output frame.")
    crop_plan: CropPlan | None = None
    max_pan_px_s: float | None = Field(default=None, description="Pan speed limit of moving crops, source px/s.")
    timings: dict[str, float] = Field(default_factory=dict, description="Render stage times in seconds.")


class QACheck(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class QAReport(BaseModel):
    clip_path: str
    checks: list[QACheck]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)


# --------------------------------------------------------------------------------------------------
# Review, publishing, tracking
# --------------------------------------------------------------------------------------------------


class Approval(BaseModel):
    clip_id: int
    decision: ApprovalDecision
    reason: RejectReason | None = None
    decided_at: datetime
    actor: Literal["operator"] = "operator"


class Slot(BaseModel):
    at: datetime  # timezone-aware, America/New_York
    clip_id: int | None = None


class Evening(BaseModel):
    """Phase 0 addition: one publishing evening (mirrors the `evenings` table). Nothing publishes unless armed."""

    date: date  # America/New_York calendar date
    armed_at: datetime | None = None
    skipped: bool = False
    slots: list[Slot] = Field(default_factory=list)

    @property
    def armed(self) -> bool:
        return self.armed_at is not None and not self.skipped


class PublishRequest(BaseModel):
    post_id: int
    clip_id: int
    platform: Platform
    upload_post_user: str
    video_path: str
    caption: str
    youtube_title: str | None = None
    mode: PublishMode


class PublishResult(BaseModel):
    post_id: int
    platform: Platform
    accepted: bool
    post_url: str | None = None
    published_at: datetime | None = None
    upload_post_ref: str | None = None
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class SubmissionNotice(BaseModel):
    """What the bot sends when a post goes live."""

    submission_id: int
    campaign_name: str
    submission_url: str
    post_url: str
    platform: Platform
    deadline_at: datetime
    publish_mode: PublishMode | None = None  # finder-v3: the mode the post was made in (auto-submit: live only)


class ReconcileRow(BaseModel):
    """CSV row for make export-reconcile / import-reconcile."""

    submission_id: int
    campaign_name: str
    platform: Platform
    post_url: str
    submitted_at: datetime | None
    brand_decision: BrandDecision
    views: int | None = Field(default=None, ge=0)
    paid_usd: Usd | None = None
    note: str = ""
