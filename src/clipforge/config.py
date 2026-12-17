"""Settings: secrets from the environment, behaviour from config/clipforge.yaml.

- `Secrets`: API keys and tokens, read from environment variables only (Docker passes `.env` via `env_file`).
  This module never opens a `.env` file and never logs secret values; use `Secrets.secret_values()` to feed the
  log redaction filter.
- `RuntimeEnv`: non-secret environment switches (`PUBLISH_MODE`, `CLIPFORGE_CONFIG`, `CLIPFORGE_DATA_DIR`,
  `CLIPFORGE_INBOX_DIR`).
- `AppConfig`: the YAML file, validated (incl. invariant 11: every slot inside the operator window).

Phase 0 owns this file; Phase 1 branches must not edit it (see docs/TASKS.md).
"""

from __future__ import annotations

from datetime import date, time
from functools import cached_property
from pathlib import Path
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from clipforge import compliance
from clipforge.schemas import Platform, PublishMode

DEFAULT_CONFIG_PATH = Path("config/clipforge.yaml")
EXAMPLE_CONFIG_PATH = Path("config/clipforge.example.yaml")

DayType = Literal["weekdays", "saturday", "sunday"]
FootageMode = Literal["supplied", "streamer_stream", "own_gameplay", "official_broadcast"]
ProfileName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]  # as CampaignIn.moment_profile


class ConfigError(ValueError):
    """Configuration file missing or invalid."""


# --------------------------------------------------------------------------------------------------
# Environment
# --------------------------------------------------------------------------------------------------


class Secrets(BaseSettings):
    """Secrets from environment variables. All optional so tests and CI run without any; clients check at use."""

    # Empty values (KEY= in .env) count as unset.
    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False, env_ignore_empty=True)

    anthropic_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None
    upload_post_api_key: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_owner_chat_id: int | None = None
    youtube_api_key: SecretStr | None = None
    # moments-v2: Twitch Helix app credentials, only to look up recent VODs to propose (never to download)
    twitch_client_id: SecretStr | None = None
    twitch_client_secret: SecretStr | None = None
    # finder-v3: Gemini watches candidate windows (rank/crowd). Use a key on a paid (billing) project: free-tier
    # prompts are used to improve Google's products, which licensed campaign footage must never be.
    gemini_api_key: SecretStr | None = None

    def secret_values(self) -> list[str]:
        """Non-empty secret strings, for the log redaction filter. Never print the result."""
        values: list[str] = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr) and value.get_secret_value():
                values.append(value.get_secret_value())
        return values


SECRET_ENV_VARS: tuple[str, ...] = tuple(name.upper() for name in Secrets.model_fields)


class RuntimeEnv(BaseSettings):
    """Non-secret environment switches."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False, env_ignore_empty=True)

    publish_mode: PublishMode | None = None
    clipforge_config: Path = DEFAULT_CONFIG_PATH
    clipforge_data_dir: Path = Path("data")
    clipforge_inbox_dir: Path = Path("inbox")


# --------------------------------------------------------------------------------------------------
# YAML config
# --------------------------------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TimeWindow(_Strict):
    start: time
    end: time

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.start >= self.end:
            raise ValueError(f"window start {self.start} must be before end {self.end}")
        return self


class OperatorWindow(_Strict):
    weekdays: TimeWindow
    saturday: TimeWindow
    sunday: TimeWindow


class SlotTimes(_Strict):
    weekdays: list[time]
    saturday: list[time]
    sunday: list[time]


class AccountFacts(_Strict):
    """finder-v3: the operator's own numbers for an account set, entered by hand from the platforms' analytics.
    Campaign audience rules (tier-1 share, engagement, followers) are compared against these. An unknown tier-1 share
    or engagement rate is assumed met (Carson, 2026-12-04); an unknown follower count is asked in Telegram."""

    tier1_audience_pct: float | None = Field(default=None, ge=0, le=100)
    engagement_rate_pct: float | None = Field(default=None, ge=0, le=100)
    followers: dict[Platform, int] = Field(default_factory=dict)
    as_of: date | None = None
    socials_connected: bool | None = Field(
        default=None,
        description="The posting accounts are connected/verified on the operator's Content Rewards profile (one-time "
        "account setup that briefs require before paying). None = not known yet.",
    )


class AccountSet(_Strict):
    upload_post_user: str = Field(min_length=1)
    platforms: list[Platform] = Field(min_length=1)
    style_preset: str
    facts: AccountFacts = Field(default_factory=AccountFacts)


class DiscoveryConfig(_Strict):
    """finder-v3: read of the public Content Rewards discover directory every 2 hours (no login, plain HTTP)."""

    enabled: bool = False
    directory_urls: list[str] = Field(default_factory=list, description="Public discover pages of the niche.")
    niche_keywords: list[str] = Field(default_factory=list, description="Lower-case words a niche campaign mentions.")
    exclude_title_keywords: list[str] = Field(
        default_factory=list, description="Campaign types we never clip, by title (sound, music, logo campaigns)."
    )
    gambling_keywords: list[str] = Field(
        default_factory=list,
        description="Gambling sponsors (brand names, lower case) on top of the generic gambling words in code: a "
        "campaign naming one is never checked or joined (docs/CAMPAIGNS.md screening rule 9).",
    )
    min_rate_per_1k: float = Field(default=0.75, ge=0)
    min_budget_left_usd: float = Field(default=500.0, ge=0, description="Dollars left (Carson 2026-12-06: $500).")
    rules_cap_usd_per_day: float = Field(
        default=2.0, gt=0, le=20, description="Rule-check (Sonnet) spend per day; no count limit (2026-12-06)."
    )
    page_delay_s: tuple[float, float] = (3.0, 10.0)
    every_minutes: int = Field(default=120, ge=30, le=1440, description="Run every N minutes (Carson: every 2 h).")
    jitter_minutes: int = Field(default=15, ge=0, le=60)
    account_set: str | None = Field(default=None, description="Account set discovered campaigns post from.")
    moment_profile: str | None = Field(default=None, description="Profile for discovered stream-clipping campaigns.")
    rules_model: str = "claude-sonnet-5-5"
    # Streamers by game (2026-12-08): most streamer campaigns never name a game. With `twitch_game` set, a campaign in
    # one of `streamer_categories` that fails only the niche keywords still counts when a Twitch channel it links has
    # at least `game_share_min_pct` % of its last `game_share_days` days of viewer clips in that category; streamer
    # campaigns are then clipped only where that category was live (`CampaignIn.twitch_game`).
    twitch_game: str | None = Field(default=None, description="The niche's Twitch category name, e.g. a game title.")
    game_share_min_pct: float = Field(default=20.0, gt=0, le=100)
    game_share_days: int = Field(default=7, ge=1, le=30)
    streamer_categories: list[str] = Field(
        default_factory=lambda: ["Streamer", "Gaming", "Entertainment", "Twitch", "Content Creator", "PC Gaming"],
        description="Directory categories whose campaigns get the Twitch category check.",
    )
    exclude_categories: list[str] = Field(
        default_factory=lambda: ["Music", "Sound Campaign"],
        description="Directory categories that are never stream clipping (song and sound promotions), filtered for "
        "free from the card before any page or Sonnet read (2026-12-17: 15 of the 19 campaigns re-read every 2 hours "
        "at ~$2 a day were in these categories).",
    )
    max_pages: int = Field(default=10, ge=1, le=30, description="Pages followed per directory URL (100 cards each).")
    accept_pools: bool = Field(
        default=False,
        description="Also check pool campaigns (a fixed budget split by views when the pool ends; no rate per 1K).",
    )
    game_check_hours: int = Field(
        default=24, ge=1, le=168, description="A streamer found not playing the game is checked again after this."
    )

    @model_validator(mode="after")
    def _delay_order(self) -> Self:
        if not 0 <= self.page_delay_s[0] <= self.page_delay_s[1]:
            raise ValueError("discovery.page_delay_s must be [low, high] with 0 <= low <= high")
        return self


class CRWebConfig(_Strict):
    """finder-v3: browser automation on contentrewards.com only (COMPLIANCE invariants 14-15). Off until the
    selectors have been checked on a logged-in page with the operator (`cf cr inspect`)."""

    enabled: bool = False
    profile_dir: str = "browser/cr-profile"  # under the data dir
    selectors_path: str = "config/crweb_selectors.yaml"
    headless: bool = True
    delay_s: tuple[float, float] = (4.0, 15.0)
    nav_timeout_s: float = Field(default=30.0, gt=0, le=120)
    # Invariant 15 (2026-12-06): no count limit; each gap between two joins is drawn at random from this range.
    join_spacing_s: tuple[float, float] = (180.0, 480.0)
    min_submit_spacing_s: float = Field(default=90.0, ge=30)
    submit_margin_minutes: int = Field(default=4, ge=1, le=20, description="Stop trying this long before deadline.")

    @model_validator(mode="after")
    def _delay_order(self) -> Self:
        if not 1 <= self.delay_s[0] <= self.delay_s[1]:
            raise ValueError("crweb.delay_s must be [low, high] with 1 <= low <= high")
        if not 120 <= self.join_spacing_s[0] <= self.join_spacing_s[1]:  # compliance.MIN_JOIN_GAP_S
            raise ValueError("crweb.join_spacing_s must be [low, high] with 120 <= low <= high")
        return self


class ChatConfig(_Strict):
    """finder-v3: read-only Twitch chat recording (anonymous IRC over TLS) for the streamers of active campaigns."""

    enabled: bool = False
    host: str = "irc.chat.twitch.tv"
    port: int = 6697
    poll_s: float = Field(default=60.0, ge=15)
    max_channels: int = Field(default=100, gt=0, le=100)
    joins_per_10s: int = Field(default=20, gt=0, le=20)
    vod_wait_hours: float = Field(default=6.0, gt=0, le=48, description="Give up finding the VOD after this.")
    bot_logins: list[str] = Field(default_factory=list, description="Chat bots excluded from crowd signals.")
    keep_days: int = Field(
        default=30, ge=1, le=90, description="Chat logs (other people's messages) are deleted after."
    )


class AssistantConfig(_Strict):
    """Ask Clipforge (review/assistant.py): Carson types a question in the Telegram chat and gets a short answer from
    a guide, a read-only snapshot, the recent chat and read-only tools (2026-12-17). It changes nothing itself; an
    action runs only after he taps Confirm (2026-12-06)."""

    enabled: bool = True
    model: str = "claude-sonnet-5-5"
    max_questions_per_day: int = Field(default=40, ge=0)
    daily_cap_usd: float = Field(default=1.0, ge=0)
    # Sonnet 5.5 thinks by default (effort high): a chat answer at `low` effort, with room for the thinking tokens
    # (checked 2026-12-06 against the claude-api skill: output_config.effort; thinking adaptive is the default).
    effort: Literal["low", "medium", "high"] = "low"
    max_tokens: int = Field(default=4000, ge=500, le=16000)
    # 2026-12-17: it investigates with read-only tools before answering (review/tools.py); rounds per answer.
    max_tool_rounds: int = Field(default=8, ge=0, le=20)


class GeminiConfig(_Strict):
    """finder-v3: Gemini watches candidate windows (judge) and skims the whole VOD at low resolution (skim).
    Names verified against google-genai 3.6.1 and aistudio.google.com/docs on 2026-11-28 (Interactions API)."""

    judge_model: str = "gemini-3.8-flash"
    skim_model: str = "gemini-3.5-flash-lite"
    per_vod_cap_usd: float = Field(default=2.0, gt=0, le=2.0)  # COMPLIANCE #17: config may lower, never raise
    per_night_cap_usd: float = Field(default=4.0, gt=0, le=4.0)
    thinking_level: Literal["minimal", "low", "medium", "high"] = "low"
    judge_fps: float = Field(default=1.0, gt=0, le=24)
    skim_fps: float = Field(default=0.5, gt=0, le=24)
    judge_resolution: Literal["low", "medium", "high"] = "medium"
    skim_resolution: Literal["low", "medium", "high"] = "low"
    judge_height: int = Field(default=480, ge=144, le=1080)
    skim_height: int = Field(default=240, ge=144, le=720)
    skim_chunk_s: float = Field(default=1200.0, ge=120, le=3600)
    skim_overlap_s: float = Field(default=60.0, ge=0, le=300)
    inline_max_mb: float = Field(default=18.0, gt=0, le=19.5)
    max_output_tokens: int = Field(default=4096, ge=512, le=32768)
    skim_enabled: bool = True
    # Fallback only (2026-12-04): the blind whole-VOD skim runs only when the crowd (viewer clips + chat spikes) gives
    # fewer than this many candidates, e.g. a VOD whose chat was not recorded. 0 = always skim.
    skim_fallback_below: int = Field(default=5, ge=0, le=100)
    # The final score a watched moment needs, when higher than the moment profile's `gates.min_score` (0 = the
    # profile's bar). Carson (2026-12-04): only strong moments reach review.
    min_score: float = Field(default=0, ge=0, le=100)
    # Overload handling (2026-11-30, after the source-2 dry run hung for 30 h on a server Retry-After inside the SDK's
    # own retries). The SDK never retries; only GeminiClient does, within these limits. One stuck call never holds a
    # night: every call, every candidate and the watch stage have a hard limit.
    call_limit_s: float = Field(default=120.0, gt=0, le=600, description="Per call, all attempts and waits included.")
    max_attempts: int = Field(default=3, ge=1, le=3)
    backoff_max_s: float = Field(default=10.0, gt=0, le=60)
    max_retry_after_s: float = Field(default=60.0, ge=0, le=60, description="Longer server Retry-After: give up.")
    candidate_limit_s: float = Field(default=360.0, gt=0, le=1800, description="Per candidate: cut, upload, judge.")
    watch_parallel: int = Field(default=4, ge=1, le=8)
    watch_stage_limit_s: float = Field(default=3600.0, gt=0, description="Unwatched candidates: watch_timeout.")
    # Judges a candidate after `fallback_after_overloads` overloaded (503) replies, or a timed-out call, on the judge.
    # Never a Flash-Lite model: Flash-Lite only skims. Verified 2026-11-30 (models page + models.list on the key):
    # gemini-3.6-flash is the stable previous-generation Flash, video input, same price as 3.8 Flash.
    fallback_model: str | None = "gemini-3.6-flash"
    fallback_after_overloads: int = Field(default=2, ge=1, le=3)

    @model_validator(mode="after")
    def _lite_never_judges(self) -> Self:
        for name, model in (("judge_model", self.judge_model), ("fallback_model", self.fallback_model)):
            if model and "lite" in model.lower():
                raise ValueError(f"gemini.{name} {model!r}: Flash-Lite models only skim, they never judge")
        if self.fallback_model == self.judge_model:
            raise ValueError("gemini.fallback_model must differ from gemini.judge_model")
        return self


class Style(BaseModel):
    """Caption style preset. Extra keys are allowed so render (Phase 1 C) can add style options in YAML."""

    model_config = ConfigDict(extra="allow", frozen=True)

    font: str
    size: int = Field(gt=0)
    primary: str
    highlight: str
    outline: int | None = Field(default=None, ge=0)
    box: str | None = None
    y_pct: float = Field(gt=0, lt=100)


class PipelineConfig(_Strict):
    nightly_candidate_target: int = Field(gt=0)
    max_sources_per_night: int = Field(gt=0)
    window_min_s: float = Field(ge=20)
    window_max_s: float = Field(le=75)
    windows_scored_per_source: int = Field(gt=0)
    top_n_per_source: int = Field(gt=0)
    max_clip_s: float = Field(le=compliance.MAX_CLIP_S)
    min_clip_s: float = Field(ge=compliance.MIN_CLIP_S)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.window_min_s >= self.window_max_s:
            raise ValueError("pipeline.window_min_s must be < window_max_s")
        if self.min_clip_s >= self.max_clip_s:
            raise ValueError("pipeline.min_clip_s must be < max_clip_s")
        return self


class RenderConfig(_Strict):
    width: Literal[1080]
    height: Literal[1920]
    fps: int = Field(gt=0)
    preset: str
    crf: int = Field(ge=0, le=51)
    loudnorm_i: float
    hook_seconds: float = Field(gt=0)
    ad_label_seconds: float = Field(ge=compliance.AD_LABEL_MIN_END_S)
    ad_label_text: str = Field(min_length=1)

    @field_validator("ad_label_text")
    @classmethod
    def _label_not_blank(cls, v: str) -> str:
        # Invariant 3: a whitespace-only label would render invisibly (docs/contract-requests/render.md 2b).
        text = v.strip()
        if not text:
            raise ValueError("render.ad_label_text must not be blank (COMPLIANCE #3)")
        return text


class TranscribeConfig(_Strict):
    """Optional `transcribe:` block (docs/contract-requests/ingest-transcribe.md CR-A2)."""

    local_fallback: bool = True  # faster-whisper on CPU when Groq fails twice (slow)
    local_model: str = Field(default="large-v3-turbo", min_length=1)  # faster-whisper size name
    language: str | None = Field(default="en", min_length=2, max_length=16)  # None lets the model detect it


class ModelsConfig(_Strict):
    rank: str
    copy_: str = Field(alias="copy")
    transcribe: str


class Price(_Strict):
    input_per_mtok: float | None = Field(default=None, ge=0)
    output_per_mtok: float | None = Field(default=None, ge=0)
    per_audio_hour: float | None = Field(default=None, ge=0)


class CampaignFilter(_Strict):
    min_approval_rate_pct: float = Field(ge=0, le=100)
    min_budget_to_cap_ratio: float = Field(ge=0)
    max_views_to_min_payout: int = Field(gt=0)
    min_budget_remaining_usd: float = Field(ge=0)
    max_participants: int = Field(gt=0)
    allowed_footage_modes: list[Literal["supplied", "streamer_stream", "own_gameplay", "official_broadcast"]]


class YoutubeConfig(_Strict):
    category_id: str


class RetentionConfig(_Strict):
    source_days_after_terminal: int = Field(gt=0)
    clip_days: int = Field(gt=0)
    backups_keep: int = Field(gt=0)


class AppConfig(_Strict):
    timezone: str
    operator_window: OperatorWindow
    slots: SlotTimes
    arm_message_minutes_before_first_slot: int = Field(ge=0)
    # A fixed local time for the arm message (Carson 2026-12-04: noon, so it is easy to tap; clips approved after
    # arming still fill tonight's slots). Unset, or not before the first slot: the minutes rule above applies.
    arm_message_at: time | None = None
    submission_window_minutes: int = Field(gt=0)
    submission_reminder_minutes: int = Field(gt=0)
    publish_mode: PublishMode = PublishMode.DRY_RUN
    account_sets: dict[str, AccountSet] = Field(min_length=1)
    styles: dict[str, Style] = Field(min_length=1)
    pipeline: PipelineConfig
    render: RenderConfig
    models: ModelsConfig
    prices: dict[str, Price]
    monthly_api_cap_usd: float = Field(ge=0)
    # moments-v2: spend guard per source (download -> rank of one VOD), and free disk needed before a download.
    per_source_cap_usd: float = Field(default=1.50, gt=0)
    min_free_gb: float = Field(default=15.0, ge=0)
    # Moment profile (config/moment_profiles/<name>.yaml) for a game campaign whose JSON leaves moment_profile unset,
    # keyed by footage_mode. Applied at `cf campaign add` (ingest.registry.apply_campaign_defaults). The default
    # names the niche's profile, never a streamer: per-streamer settings live only in the campaign JSON.
    default_moment_profiles: dict[FootageMode, ProfileName] = Field(
        default_factory=lambda: {"streamer_stream": "gta6-streamer"}
    )
    campaign_filter: CampaignFilter
    youtube: YoutubeConfig
    retention: RetentionConfig
    transcribe: TranscribeConfig = Field(default_factory=TranscribeConfig)
    # finder-v3 (all optional with safe defaults: discovery, browser automation and chat recording start off)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    crweb: CRWebConfig = Field(default_factory=CRWebConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    gemini: GeminiConfig = Field(default_factory=GeminiConfig)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {v!r}") from exc
        return v

    @model_validator(mode="after")
    def _cross_checks(self) -> Self:
        # Invariant 11: every slot inside its day's operator window, strictly increasing.
        for day in ("weekdays", "saturday", "sunday"):
            window: TimeWindow = getattr(self.operator_window, day)
            times: list[time] = getattr(self.slots, day)
            for t in times:
                if not window.start <= t < window.end:
                    raise ValueError(
                        f"slot {t:%H:%M} on {day} is outside the operator window "
                        f"{window.start:%H:%M}-{window.end:%H:%M} (COMPLIANCE #11)"
                    )
            if any(b <= a for a, b in zip(times, times[1:], strict=False)):
                raise ValueError(f"slots on {day} must be strictly increasing")
        if self.submission_reminder_minutes >= self.submission_window_minutes:
            raise ValueError("submission_reminder_minutes must be less than submission_window_minutes")
        for name, acct in self.account_sets.items():
            if acct.style_preset not in self.styles:
                raise ValueError(f"account set {name!r} uses unknown style preset {acct.style_preset!r}")
        for model in (self.models.rank, self.models.copy_, self.models.transcribe):
            if model not in self.prices:
                raise ValueError(f"no price configured for model {model!r}")
        if self.discovery.enabled:
            if self.discovery.rules_model not in self.prices:
                raise ValueError(f"no price configured for discovery.rules_model {self.discovery.rules_model!r}")
            if self.discovery.account_set and self.discovery.account_set not in self.account_sets:
                raise ValueError(f"discovery.account_set {self.discovery.account_set!r} is not an account set")
        if self.gemini.per_vod_cap_usd > self.gemini.per_night_cap_usd:
            raise ValueError("gemini.per_vod_cap_usd must not exceed gemini.per_night_cap_usd")
        return self

    def model_priced(self, model: str) -> bool:
        p = self.prices.get(model)
        return p is not None and p.input_per_mtok is not None and p.output_per_mtok is not None

    def gemini_priced(self) -> bool:
        """Both Gemini models have a price (the crowd finder refuses to spend without one). The fallback judge is
        only used when it has a price too (GeminiClient.fallback_model)."""
        return all(self.model_priced(m) for m in (self.gemini.judge_model, self.gemini.skim_model))

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @staticmethod
    def day_type(d: date) -> DayType:
        wd = d.weekday()
        return "saturday" if wd == 5 else "sunday" if wd == 6 else "weekdays"

    def window_for(self, d: date) -> TimeWindow:
        window: TimeWindow = getattr(self.operator_window, self.day_type(d))
        return window

    def slots_for(self, d: date) -> list[time]:
        times: list[time] = getattr(self.slots, self.day_type(d))
        return list(times)


def load_app_config(path: Path | str) -> AppConfig:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"config file not found: {p} (copy {EXAMPLE_CONFIG_PATH} to {DEFAULT_CONFIG_PATH})")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{p} must contain a mapping")
    try:
        return AppConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(f"invalid config {p}:\n{exc}") from exc


# --------------------------------------------------------------------------------------------------
# Combined settings
# --------------------------------------------------------------------------------------------------


class Settings:
    """Everything a process needs: validated config, secrets, effective publish mode and paths."""

    def __init__(self, app: AppConfig, secrets: Secrets, env: RuntimeEnv) -> None:
        self.app = app
        self.secrets = secrets
        self.env = env

    @property
    def publish_mode(self) -> PublishMode:
        """`PUBLISH_MODE` env var overrides the YAML; default dry_run."""
        return self.env.publish_mode or self.app.publish_mode

    @property
    def data_dir(self) -> Path:
        return self.env.clipforge_data_dir

    @property
    def inbox_dir(self) -> Path:
        return self.env.clipforge_inbox_dir

    @property
    def db_path(self) -> Path:
        return self.data_dir / "clipforge.db"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    @property
    def heartbeat_dir(self) -> Path:
        return self.data_dir / "heartbeat"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"


def load_secrets() -> Secrets:
    """Load secrets; on error report only the variable names and error kinds, never the values."""
    try:
        return Secrets()
    except ValidationError as exc:
        problems = ", ".join(f"{'.'.join(str(p) for p in e['loc']).upper()} ({e['type']})" for e in exc.errors())
        raise ConfigError(f"invalid secret environment variables: {problems}") from None


def load_settings(config_path: Path | str | None = None) -> Settings:
    try:
        env = RuntimeEnv()
    except ValidationError as exc:
        raise ConfigError(f"invalid environment: {exc}") from None
    app = load_app_config(config_path or env.clipforge_config)
    return Settings(app=app, secrets=load_secrets(), env=env)
