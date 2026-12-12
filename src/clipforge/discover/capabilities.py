# ruff: noqa: E501  (the catalogue reads best one capability per line)
"""What the pipeline can do for a campaign rule (pure). The rule-extraction model maps each rule to one of these ids;
`verdict.judge` then decides in code whether the rule is supported, with the parameters the model read.

Kinds:
- field: maps to a CampaignIn setting the pipeline enforces (tags, platforms, footage source, length, ...);
- policy: something the pipeline always does (never deletes posts, never automates engagement, ...);
- fact: compared with the operator's account facts in config (`account_sets.<name>.facts`);
- operator: a one-time action or statement only the operator can make (join a community, put links in a bio, send
  analytics when asked, confirm the campaign accepts our tooling). Supported once the operator confirms it in Telegram
  (`discover/confirm.py`); never done or assumed by code;
- none: no capability today. Always unsupported, with an enhancement idea for the weekly gap report.

`CATALOGUE_VERSION` goes up whenever a capability is added or changes kind: discovery then re-checks the campaigns it
paused with an older catalogue (`discover/recheck.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from clipforge.schemas import RuleCategory

Kind = Literal["field", "policy", "fact", "operator", "none"]
CATALOGUE_VERSION = 6  # 2026-12-08: streamer_focus (field), same_niche_audience (policy), connected_socials (fact); v4 2026-12-04: requirements_doc, creative_quality, show_streamer_face, overlay_image (field),
# original_clips, no_platform_branding, operator_action (operator); v3: no_ai_editing policy, audience facts assumed met


@dataclass(frozen=True)
class Capability:
    id: str
    kind: Kind
    category: RuleCategory
    meaning: str  # shown to the extraction model


C = RuleCategory
CATALOGUE: tuple[Capability, ...] = (
    Capability("caption_text", "field", C.CAPTION_TAGS, "Text every caption must contain: hashtags, @handles, a link (params.texts)."),
    Capability("disclosure_tag", "field", C.DISCLOSURE, "A paid-content disclosure in the caption, e.g. #ad (params.texts)."),
    Capability("platforms", "field", C.PLATFORMS, "Which platforms clips may be posted on (params.platforms)."),
    Capability("twitch_vods", "field", C.FOOTAGE_SOURCE, "Clip the named streamer's Twitch streams/VODs; downloading them is allowed (params.channels = Twitch logins; params.game = the game the clips must show, when the rule or page names one)."),
    Capability("supplied_files", "field", C.FOOTAGE_SOURCE, "Footage is supplied by the campaign as Google Drive, Dropbox or direct file links (params.urls if shown; params.game = the game it shows, when named)."),
    Capability("recency_days", "field", C.RECENCY_WINDOW, "Only footage from the last N days / recent streams (params.days; 7 when it only says 'recent')."),
    Capability("clip_length", "field", C.CLIP_LENGTH, "Clip length limits (params.min_s, params.max_s)."),
    Capability("copy_style", "field", C.OTHER, "Tone or style for captions and hooks (params.text)."),
    Capability("creative_quality", "policy", C.OTHER, "A quality bar: creative, viral, high-quality, engaging edits with strong hooks, not basic or low-effort clips (every clip is judged by a model watching it and needs a minimum score; hooks and captions are written per clip)."),
    Capability("show_streamer_face", "field", C.REQUIRED_OVERLAY, "The streamer's face / facecam must be visible in every video (rendered facecam-on-top layout)."),
    Capability("streamer_focus", "field", C.OTHER, "Videos must feature the streamer (or the named creators) as the primary focus, or must contain them throughout and not only in the intro (rendered facecam-on-top layout: the streamer is on screen for the whole clip; a clip without the facecam is never made)."),
    Capability("same_niche_audience", "policy", C.ACCOUNT_REQUIREMENTS, "The account's usual audience must not be in a vastly different niche from the campaign. Met: the account posts only its one niche (a game) and discovery joins only campaigns whose footage is that niche."),
    Capability("overlay_image", "field", C.REQUIRED_OVERLAY, "A supplied image (banner, logo, watermark) must be visible on every video (params.urls: links to the image or the assets folder, if shown)."),
    Capability("requirements_doc", "policy", C.OTHER, "A pointer to an external requirements document (Google Doc, Notion, web page) with more rules (params.urls). Its text is read and its rules are listed separately."),
    Capability("original_clips", "policy", C.BANNED_CONTENT, "Clips must be original: cut by us from the source, not stolen from or recycled from other clippers or the streamer's own pages, no fake reactions."),
    Capability("no_platform_branding", "policy", C.OTHER, "No logos or UI of other platforms (YouTube, TikTok, Instagram, Snapchat) in the edit."),
    Capability("operator_action", "none", C.ACCOUNT_REQUIREMENTS, "Never asked of Carson (2026-12-04: he does no manual tasks; such campaigns are skipped). Something the account owner would do by hand: join a community/Discord/Whop, put links in the bio, tag accounts on the profile, send analytics or screen recordings when asked."),
    Capability("banned_topics", "field", C.BANNED_CONTENT, "Content clips must not show (params.topics, short words like spoilers, cutscenes, nudity)."),
    Capability("vertical_hd", "policy", C.OTHER, "Vertical 9:16, HD quality, no black bars, no watermark of another app."),
    Capability("never_delete_posts", "policy", C.POSTING_LIMITS, "Posts must stay up for N days or must not be deleted (params.days)."),
    Capability("no_engagement_bait", "policy", C.BANNED_CONTENT, "No engagement bait, fake engagement, bots, view buying, follow-for-follow."),
    Capability("one_campaign_per_post", "policy", C.POSTING_LIMITS, "A post may be submitted to one campaign only / no reposting others' clips."),
    Capability("max_similar_clips", "policy", C.POSTING_LIMITS, "At most N near-identical clips of the same moment (params.count)."),
    Capability("max_posts_per_day", "policy", C.POSTING_LIMITS, "At most N posts per day for this campaign (params.count)."),
    Capability("submit_within_minutes", "policy", C.SUBMISSION_TIMING, "Submit each post within N minutes of posting (params.minutes)."),
    Capability("english", "policy", C.OTHER, "Captions or content in English."),
    Capability("audience_tier1_min", "fact", C.ACCOUNT_REQUIREMENTS, "Minimum share of viewers from tier-1 countries such as US/UK/CA/AU (params.percent)."),
    Capability("engagement_min", "fact", C.ACCOUNT_REQUIREMENTS, "Minimum engagement rate of the account (params.percent)."),
    Capability("connected_socials", "fact", C.ACCOUNT_REQUIREMENTS, "Verify your Content Rewards account by connecting your social accounts (TikTok, Instagram, YouTube) before you can be paid: a one-time account setting, not a per-campaign task."),
    Capability("followers_min", "fact", C.ACCOUNT_REQUIREMENTS, "Minimum followers (params.count, params.platforms when given)."),
    Capability("dedicated_account", "none", C.ACCOUNT_REQUIREMENTS, "A themed or dedicated account only for this streamer/campaign/game."),
    Capability("required_sound", "none", C.AUDIO_REQUIREMENTS, "A specific song or sound must be used or added."),
    Capability("on_video_cta", "none", C.REQUIRED_OVERLAY, "A call to action spoken or shown in the video itself (not only the caption)."),
    Capability("end_card_video", "none", C.REQUIRED_OVERLAY, "A supplied video clip (intro, outro, end card video, product demo) must be added to every video."),
    Capability("posting_quota", "none", C.POSTING_LIMITS, "A minimum number of posts per day/week."),
    Capability("no_ai_editing", "policy", C.OTHER, "No AI tools / AI clipping platforms (e.g. Opus, Vizard), automated or AI-assisted editing. Treated as met (Carson, 2026-12-04): we cut every clip ourselves from the source and he approves each one; we use no third-party AI clipping platform."),
    Capability("application", "none", C.ACCOUNT_REQUIREMENTS, "You must apply and be accepted before posting."),
    Capability("other_platform_footage", "none", C.FOOTAGE_SOURCE, "Footage from YouTube, Kick or anywhere other than Twitch or supplied files."),
    Capability("manual_editing_style", "none", C.OTHER, "A specific edit style the pipeline does not make (memes with stock footage, split screens with other videos, voice-overs)."),
)  # fmt: skip
BY_ID = {c.id: c for c in CATALOGUE}

# Banned topics the pipeline can keep out (profile skip rules) or put in front of the human reviewer (review flags).
TOPIC_SKIP_RULES = {
    "spoiler": "story_reveal", "spoilers": "story_reveal", "story": "story_reveal", "ending": "story_reveal",
    "cutscene": "cutscene", "cutscenes": "cutscene", "menu": "no_event", "menus": "no_event", "loading": "no_event",
}  # fmt: skip
# Topics a brief bans that the `negative_portrayal` skip rule and the copy prompt cover (2026-12-08): matched by these
# word stems, because briefs name them in many ways ("negative portrayal of <creator>", "hate farming", "drama").
NEGATIVE_TOPIC_STEMS = (
    "negative", "hate farm", "hatefarm", "drama", "rage-bait", "rage bait", "ragebait", "pile-on", "pile on",
    "false narrative", "controvers", "defam", "mocking", "humiliat", "bad light",
)  # fmt: skip
NEGATIVE_SKIP_RULE = "negative_portrayal"
# Banned topics we never produce by construction (2026-12-08): no custom thumbnails are uploaded (the platforms pick a
# frame of the clip), and every caption is English (prompt clip_copy).
MET_TOPIC_STEMS = (
    "thumbnail", "japanese", "non-english", "non english", "foreign language", "other language", "other languages",
)  # fmt: skip
TOPIC_REVIEW_FLAGS = {
    "nudity": "sexual", "sexual": "sexual", "nsfw": "sexual", "gore": "graphic", "graphic": "graphic", "violence": "graphic",
}  # fmt: skip
