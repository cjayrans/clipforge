"""The verdict on each campaign rule, decided in code (pure; COMPLIANCE invariant 16).

A rule is *supported* only when its quote is on the page, its capability exists, the parameters the model read make
sense and, for account rules, the operator's own facts meet it. A rule the model could not read clearly, a quote that
is not on the page, or a missing account fact is *unclear*. Everything else is *unsupported*. Supported rules are what
`campaign_gen` turns into the campaign JSON; anything else blocks the campaign and goes to the rule-gap log.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from clipforge.compliance import quote_on_page
from clipforge.config import AccountFacts
from clipforge.discover.capabilities import BY_ID, TOPIC_REVIEW_FLAGS, TOPIC_SKIP_RULES
from clipforge.schemas import CampaignRule, Platform, RuleCategory, RuleVerdict

LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
OTHER_HOSTS = ("youtube.com", "youtu.be", "kick.com", "tiktok.com", "instagram.com", "x.com", "twitter.com")


@dataclass(frozen=True)
class ExtractedRule:
    text: str
    category: str
    capability: str | None
    params: dict[str, Any] = field(default_factory=dict)
    unclear: bool = False
    why: str = ""
    enhancement: str = ""
    after_join: bool = False  # the model: unclear only because the details show after joining


@dataclass(frozen=True)
class JudgeContext:
    page_text: str
    our_platforms: Sequence[Platform]
    facts: AccountFacts
    min_clip_s: float = 12.0
    max_clip_s: float = 45.0
    submit_minutes: int = 30
    posts_per_evening: int = 3


def quote_found(quote: str, page_text: str) -> bool:
    """The quote is on the page (compliance.quote_on_page: ignoring case, quote marks and spacing; '...' splits)."""
    return quote_on_page(quote, page_text)


def _strs(v: Any) -> list[str]:
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _rule(r: ExtractedRule, verdict: RuleVerdict, why: str = "", params: dict[str, Any] | None = None) -> CampaignRule:
    cap = BY_ID.get(r.capability or "")
    try:
        category = RuleCategory(r.category)
    except ValueError:
        category = cap.category if cap else RuleCategory.OTHER
    enhancement = r.enhancement.strip() or (
        f"Support: {cap.meaning}" if cap else "Add a pipeline capability for this rule"
    )
    return CampaignRule(
        text=r.text[:1000],
        category=category,
        capability=cap.id if cap else None,
        params=params if params is not None else dict(r.params),
        verdict=verdict,
        why=why[:400],
        enhancement="" if verdict is RuleVerdict.SUPPORTED else enhancement[:300],
    )


# A policy or style capability is SUPPORTED without parameters, so its quote must read like it (the model picks the
# capability; this keeps "use the trending sound" mapped to copy_style from activating a campaign).
POLICY_WORDS: dict[str, tuple[str, ...]] = {
    "never_delete_posts": ("delete", "remove", "stay up", "stay live", "keep", "days", "live for"),
    "no_engagement_bait": ("engagement", "bait", "bot", "fake", "buy", "view farm", "follow for follow"),
    "one_campaign_per_post": ("one campaign", "other campaign", "another campaign", "only once", "repost", "reupload"),
    "max_similar_clips": ("similar", "identical", "same clip", "same moment", "duplicate"),
    "english": ("english",),
    "vertical_hd": ("9:16", "vertical", "hd", "1080", "quality", "watermark", "black bar"),
    "copy_style": ("tone", "style", "caption", "funny", "humor", "humour", "meme", "vibe", "hook", "voice"),
}
STYLE_TRAPS = ("sound", "song", "music", "audio", "overlay", "logo", "voice-over", "voiceover", "account")


def _reads_like(capability: str, text: str) -> bool:
    low = text.lower()
    words = POLICY_WORDS.get(capability)
    if words is None:
        return True
    if capability == "copy_style" and any(t in low for t in STYLE_TRAPS):
        return False
    return any(w in low for w in words)


# Unclear rules whose missing detail is the kind the full brief shows after joining (code safety net next to the
# model's `after_join` flag).
AFTER_JOIN_RE = re.compile(
    r"after join|once you join|visible (?:once|after)|join to (?:see|unlock)|hidden until|requirements? doc|"
    r"requirements? document|reference (?:file|material|doc)|creator requirement|see the brief|check the brief",
    re.I,
)
NEVER_DEFERRED = ("not on the campaign page", "does not read like", "in config")


def deferrable(r: ExtractedRule, rule: CampaignRule) -> bool:
    """An UNCLEAR rule whose only problem is that its details show after joining. Unsupported rules, invented quotes,
    quotes that do not fit their capability and missing account facts are never deferred."""
    if rule.verdict is not RuleVerdict.UNCLEAR or any(n in rule.why for n in NEVER_DEFERRED):
        return False
    if rule.capability == "twitch_vods" and rule.why.startswith("no valid Twitch channel login"):
        return True
    return bool(r.unclear and (r.after_join or AFTER_JOIN_RE.search(f"{r.text} {r.why}")))


def judge(r: ExtractedRule, ctx: JudgeContext) -> CampaignRule:
    """The verdict on one rule; an after-join-only unclear rule is marked `deferred` (pre-join use only)."""
    rule = _judge(r, ctx)
    return rule.model_copy(update={"deferred": True}) if deferrable(r, rule) else rule


def _judge(r: ExtractedRule, ctx: JudgeContext) -> CampaignRule:
    U, S, Q = RuleVerdict.UNSUPPORTED, RuleVerdict.SUPPORTED, RuleVerdict.UNCLEAR
    if not quote_found(r.text, ctx.page_text):
        return _rule(r, Q, "the quoted rule is not on the campaign page (model paraphrased or invented it)")
    if r.unclear:
        return _rule(r, Q, r.why or "the model could not read this rule clearly")
    cap = BY_ID.get(r.capability or "")
    if cap is None:
        return _rule(r, U, r.why or "no pipeline capability matches this rule")
    if cap.kind == "none":
        return _rule(r, U, f"not supported yet: {cap.meaning}")
    if not _reads_like(cap.id, r.text):
        return _rule(r, Q, f"the quote does not read like '{cap.meaning}'")
    p = r.params
    ours = {pl.value for pl in ctx.our_platforms}
    match cap.id:
        case "caption_text" | "disclosure_tag":
            texts = [t for t in _strs(p.get("texts")) if len(t) <= 100]
            return _rule(r, S, params={"texts": texts}) if texts else _rule(r, Q, "no caption text given")
        case "platforms":
            allowed = [x.lower() for x in _strs(p.get("platforms"))]
            both = sorted(ours & set(allowed))
            if not allowed:
                return _rule(r, Q, "no platforms named")
            return _rule(r, S, params={"platforms": both}) if both else _rule(r, U, "none of the platforms we post to")
        case "twitch_vods":
            channels = [c.lower().lstrip("@") for c in _strs(p.get("channels"))]
            bad = [c for c in channels if not LOGIN_RE.match(c)]
            if not channels or bad:
                return _rule(r, Q, "no valid Twitch channel login named" + (f" ({', '.join(bad)})" if bad else ""))
            return _rule(r, S, params={"channels": channels})
        case "supplied_files":
            urls = _strs(p.get("urls"))
            if any(h in u.lower() for u in urls for h in OTHER_HOSTS):
                return _rule(r, U, "footage on a platform we never download from (YouTube, Kick, socials)")
            return _rule(r, S, params={"urls": urls})
        case "recency_days":
            days = _num(p.get("days"))
            if days is None:
                return _rule(r, Q, "no number of days given")
            return _rule(r, S, params={"days": int(days)}) if 1 <= days <= 60 else _rule(r, Q, f"recency {days} days")
        case "clip_length":
            lo, hi = _num(p.get("min_s")), _num(p.get("max_s"))
            if lo is None and hi is None:
                return _rule(r, Q, "no length given")
            if lo is not None and lo > ctx.max_clip_s:
                return _rule(r, U, f"clips must be at least {lo:g}s; ours are at most {ctx.max_clip_s:g}s")
            if hi is not None and hi < ctx.min_clip_s:
                return _rule(r, U, f"clips must be at most {hi:g}s; ours are at least {ctx.min_clip_s:g}s")
            return _rule(r, S, params={"min_s": lo, "max_s": hi})
        case "copy_style":
            return _rule(r, S, params={"text": str(p.get("text") or r.text)[:500]})
        case "banned_topics":
            topics = [t.lower() for t in _strs(p.get("topics"))]
            unknown = [t for t in topics if t not in TOPIC_SKIP_RULES and t not in TOPIC_REVIEW_FLAGS]
            if not topics:
                return _rule(r, Q, "no topics named")
            if unknown:
                return _rule(r, U, f"cannot detect: {', '.join(unknown)}")
            return _rule(r, S, params={"topics": topics})
        case "max_posts_per_day":
            n = _num(p.get("count"))
            if n is None:
                return _rule(r, Q, "no number given")
            if n < ctx.posts_per_evening:
                return _rule(r, U, f"at most {n:g} posts a day; an evening can publish {ctx.posts_per_evening}")
            return _rule(r, S)
        case "submit_within_minutes":
            n = _num(p.get("minutes"))
            if n is not None and n < ctx.submit_minutes:
                return _rule(r, U, f"must submit within {n:g} min; we guarantee {ctx.submit_minutes}")
            return _rule(r, S)
        case (
            "max_similar_clips"
            | "never_delete_posts"
            | "no_engagement_bait"
            | "one_campaign_per_post"
            | "english"
            | "vertical_hd"
        ):
            return _rule(r, S)
        case "audience_tier1_min" | "engagement_min":
            need = _num(p.get("percent"))
            have = ctx.facts.tier1_audience_pct if cap.id == "audience_tier1_min" else ctx.facts.engagement_rate_pct
            if need is None:
                return _rule(r, Q, "no percentage given")
            if have is None:
                return _rule(
                    r,
                    Q,
                    "enter account_sets.<set>.facts."
                    + ("tier1_audience_pct" if cap.id == "audience_tier1_min" else "engagement_rate_pct")
                    + " in config",
                )
            return _rule(r, S) if have >= need else _rule(r, U, f"needs {need:g}%, the account has {have:g}%")
        case "followers_min":
            need = _num(p.get("count"))
            plats = [x.lower() for x in _strs(p.get("platforms"))] or sorted(ours)
            if need is None:
                return _rule(r, Q, "no follower count given")
            missing = [pl for pl in plats if pl in ours and Platform(pl) not in ctx.facts.followers]
            if missing:
                return _rule(r, Q, f"enter follower counts for {', '.join(missing)} in config")
            low = [pl for pl in plats if pl in ours and ctx.facts.followers[Platform(pl)] < need]
            return _rule(r, U, f"needs {need:g} followers on {', '.join(low)}") if low else _rule(r, S)
    return _rule(r, U, f"no verdict logic for {cap.id}")  # pragma: no cover - every catalogue id is handled above


def judge_all(rules: Sequence[ExtractedRule], ctx: JudgeContext) -> list[CampaignRule]:
    return [judge(r, ctx) for r in rules]


def blocking(rules: Sequence[CampaignRule]) -> list[CampaignRule]:
    """Every rule that is not supported (after joining, all of these block)."""
    return [r for r in rules if r.verdict is not RuleVerdict.SUPPORTED]


def blocking_before_join(rules: Sequence[CampaignRule]) -> tuple[list[CampaignRule], list[CampaignRule]]:
    """(rules that block the join, rules deferred to the post-join check)."""
    blocked = blocking(rules)
    return [r for r in blocked if not r.deferred], [r for r in blocked if r.deferred]
