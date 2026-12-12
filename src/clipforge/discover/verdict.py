"""The verdict on each campaign rule, decided in code (pure; COMPLIANCE invariant 16).

A rule is *supported* only when its quote is on the page, its capability exists, the parameters the model read make
sense and, for account rules, the operator's own facts meet it (or the operator confirmed it in Telegram). Operator
rules (a one-time action only the account owner can do) are supported once the operator confirmed them
(`JudgeContext.confirmed`, keys from `rule_key`); until then they are *unclear* with a reason starting with
`OPERATOR_WHY`, and they never block a join (the campaign is paused until confirmed). A rule the model could not read
clearly or a quote that is not on the page is *unclear*. Everything else is *unsupported*. Supported rules are what
`campaign_gen` turns into the campaign JSON; anything else blocks the campaign and goes to the rule-gap log.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from clipforge.compliance import quote_on_page
from clipforge.config import AccountFacts
from clipforge.discover.capabilities import (
    BY_ID,
    MET_TOPIC_STEMS,
    NEGATIVE_SKIP_RULE,
    NEGATIVE_TOPIC_STEMS,
    TOPIC_REVIEW_FLAGS,
    TOPIC_SKIP_RULES,
)
from clipforge.schemas import CampaignRule, Platform, RuleCategory, RuleVerdict

LOGIN_RE = re.compile(r"^[a-z0-9_]{1,25}$")
TWITCH_LINK_RE = re.compile(r"(?:https?://)?(?:www\.|m\.)?twitch\.tv/([A-Za-z0-9_]{3,25})(?![A-Za-z0-9_])", re.I)
TWITCH_NOT_LOGINS = {
    "videos",
    "directory",
    "settings",
    "downloads",
    "p",
    "jobs",
    "search",
    "subscriptions",
    "inventory",
}
OPERATOR_WHY = "needs your one-time confirmation: "
OVERLAY_LATER = "the image is fetched and placed after joining"
OTHER_HOSTS = ("youtube.com", "youtu.be", "kick.com", "tiktok.com", "instagram.com", "x.com", "twitter.com")
# A footage rule that names a platform we never download from (CLAUDE.md: never YouTube or Kick, even if registered).
OTHER_PLATFORM_RE = re.compile(
    r"kick\.com|\b(?:on|from|via|at) kick\b|\bkick (?:stream|vod|live|channel|broadcast)|"
    r"\b(?:on|from|via) youtube\b|youtube\.com|youtu\.be|\byoutube (?:video|vod|stream|live|channel)",
    re.I,
)
NEVER_DOWNLOADED = "footage on a platform we never download from (YouTube, Kick, socials)"
# Footage from one dated stream ("streams on November 29th", "co-stream on Dec 7th", "the stream on 12/07"). The
# pipeline clips the streamer's new streams; it cannot pick one past stream (2026-12-12). "from <date>" is a recency
# start date (recency_days), not this.
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
ONE_STREAM_DATE_RE = re.compile(
    rf"\bstreams?\s+(?:on|of)\s+(?:the\s+)?(?:{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?"
    rf"{_MONTH}|\d{{1,2}}[/.]\d{{1,2}}(?:[/.]\d{{2,4}})?)\b",
    re.I,
)
ONE_STREAM = "footage only from one dated stream: the pipeline clips new streams, it cannot pick one past stream"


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
    docs_read: frozenset[str] = frozenset()  # doc_key of every linked document whose text is in page_text
    docs_failed: tuple[str, ...] = ()  # "url: why" of linked documents that could not be read
    confirmed: frozenset[str] = frozenset()  # rule_key of operator rules the operator confirmed
    overlay_ok: bool | None = None  # None: not prepared (before joining); True: image found and placed
    overlay_problem: str = ""
    today: date = field(default_factory=lambda: datetime.now(UTC).date())
    skip_rules: frozenset[str] = frozenset()  # skip rule ids of the moment profile discovered campaigns use
    niche_games: tuple[str, ...] = ()  # names of the niche game (discovery.twitch_game + niche_keywords)


def rule_key(text: str) -> str:
    """Stable key of a rule's quote (case and spacing ignored), for operator confirmations."""
    norm = " ".join(text.lower().split())
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


def doc_key(url: str) -> str:
    """A linked document's identity: the Google file id when there is one, else the URL without query/fragment."""
    m = re.search(r"/(?:document|spreadsheets|presentation|file)/d/([A-Za-z0-9_-]{10,})", url)
    if m:
        return "gdoc:" + m.group(1)
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/").lower()


def twitch_logins(text: str) -> list[str]:
    """Twitch channel logins linked on the page (twitch.tv/<login>), in order, without duplicates."""
    out: list[str] = []
    for m in TWITCH_LINK_RE.finditer(text):
        login = m.group(1).lower()
        if login not in TWITCH_NOT_LOGINS and login not in out:
            out.append(login)
    return out


GENERIC_WORDS = {"streamer", "streamers", "stream", "streams", "clip", "clips", "content", "gaming", "twitch",
                 "recent", "only", "from", "their", "videos", "vods", "highlights", "channel", "creator"}  # fmt: skip


def linked_channel_for(rule_text: str, page_text: str) -> list[str]:
    """The one Twitch channel linked on the page, when the rule names it: a name in the rule (4+ letters, possessive
    and plural 's' dropped, not a generic word) starts the login, e.g. "Clip Danas Content" and twitch.tv/danaplays.
    Anything else (no link, several links, a rule naming someone else) gives no channel."""
    linked = twitch_logins(page_text)
    if len(linked) != 1:
        return []
    login = linked[0]
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", rule_text.replace("'", "").replace("’", "")):
        w = word.lower()
        if w in GENERIC_WORDS:
            continue
        for stem in {w, w[:-1] if w.endswith("s") else w}:
            if len(stem) >= 4 and login.startswith(stem):
                return [login]
    return []


# A rule that asks for something ("must use a custom thumbnail", "add Japanese subtitles") is not a ban.
REQUIRE_WORDS = ("must use", "must add", "must include", "must have", "required", "add a", "use a custom", "upload a")


def _doc_was_read(url: str, read: frozenset[str]) -> bool:
    """A link the brief shows shortened ("…/d/1E6aK…") counts as read when a read document's key starts with it."""
    short = url.split("\u2026", 1)[0].removesuffix("...")
    key = doc_key(short)
    if short != url:
        return any(k.startswith(key) for k in read)
    return key in read


def negative_topic(topic: str, ctx: JudgeContext) -> bool:
    """A banned "negative portrayal / drama / hate farming" topic: covered when the moment profile discovered
    campaigns use has the `negative_portrayal` skip rule (Gemini rejects such moments) - the copy prompt never
    writes it either."""
    t = topic.lower()
    return NEGATIVE_SKIP_RULE in ctx.skip_rules and any(stem in t for stem in NEGATIVE_TOPIC_STEMS)


def needs_operator(rule: CampaignRule) -> bool:
    return rule.verdict is RuleVerdict.UNCLEAR and rule.why.startswith(OPERATOR_WHY)


def quote_found(quote: str, page_text: str) -> bool:
    """The quote is on the page (compliance.quote_on_page: ignoring case, quote marks and spacing; '...' splits)."""
    return quote_on_page(quote, page_text)


def _strs(v: Any) -> list[str]:
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _date(v: Any) -> date | None:
    """An ISO date (YYYY-MM-DD) the model read from a 'from <date>' footage rule."""
    if not isinstance(v, str):
        return None
    m = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})\s*", v)
    if m is None:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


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
# capability; this keeps "use the trending sound" mapped to copy_style from activating a campaign). `streamer_focus`
# has no guard: a wrong match only forces the facecam-on-top layout (stricter, never looser).
POLICY_WORDS: dict[str, tuple[str, ...]] = {
    "never_delete_posts": ("delete", "remove", "stay up", "stay live", "keep", "days", "live for"),
    "no_engagement_bait": ("engagement", "bait", "bot", "fake", "buy", "view farm", "follow for follow"),
    "one_campaign_per_post": ("one campaign", "other campaign", "another campaign", "only once", "repost", "reupload"),
    "max_similar_clips": ("similar", "identical", "same clip", "same moment", "duplicate"),
    "english": ("english", "language", "japanese", "spanish", "french", "german", "foreign"),
    "vertical_hd": ("9:16", "vertical", "hd", "1080", "quality", "watermark", "black bar"),
    "copy_style": ("tone", "style", "caption", "funny", "humor", "humour", "meme", "vibe", "hook", "voice"),
    "creative_quality": ("creative", "viral", "quality", "basic", "low effort", "low-effort", "engaging",
                         "entertaining", "hook", "pacing", "trend", "optimi"),
    "original_clips": ("original", "stolen", "steal", "recycle", "reupload", "re-upload", "fake reaction",
                       "make your own"),
    "no_platform_branding": ("logo", "ui element", "branding", "watermark"),
    "show_streamer_face": ("face", "facecam", "webcam", "camera"),
    "connected_socials": ("connect", "verify", "verif", "link your"),
    "same_niche_audience": ("niche", "audience", "similar content", "same content", "same type"),
}  # fmt: skip
STYLE_TRAPS = ("sound", "song", "music", "audio", "overlay", "logo", "voice-over", "voiceover", "account")


def _reads_like(capability: str, text: str) -> bool:
    low = text.lower()
    words = POLICY_WORDS.get(capability)
    if words is None:
        return True
    if capability == "copy_style" and any(t in low for t in STYLE_TRAPS):
        return False
    # Whole words or word starts only ("hd" never matches inside "shdw", "face" never inside "surface").
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w), low) for w in words)


# Unclear rules whose missing detail is the kind the full brief shows after joining (code safety net next to the
# model's `after_join` flag).
AFTER_JOIN_RE = re.compile(
    r"after join|once you join|visible (?:once|after)|join to (?:see|unlock)|hidden until|requirements? doc|"
    r"requirements? document|reference (?:file|material|doc)|creator requirement|see the brief|check the brief",
    re.I,
)
NEVER_DEFERRED = ("not on the campaign page", "does not read like")


def footage_elsewhere(r: ExtractedRule) -> bool:
    """A footage rule whose only source is YouTube, Kick or socials: the model's `other_platform_footage`, or a
    footage-source quote that names such a platform and not Twitch (2026-12-12: "live on Kick" came back unclear,
    was deferred to after joining, and the campaign was queued to join)."""
    if r.capability == "other_platform_footage":
        return True
    if r.category != RuleCategory.FOOTAGE_SOURCE.value and r.capability not in ("twitch_vods", "supplied_files"):
        return False
    return bool(OTHER_PLATFORM_RE.search(r.text)) and "twitch" not in r.text.lower()


ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}


def one_dated_stream(r: ExtractedRule) -> bool:
    """A footage rule limited to the stream(s) of one date, however the model mapped it (footage or recency)."""
    footage = r.category in (RuleCategory.FOOTAGE_SOURCE.value, RuleCategory.RECENCY_WINDOW.value) or r.capability in (
        "twitch_vods", "supplied_files", "recency_days",
    )  # fmt: skip
    return footage and bool(ONE_STREAM_DATE_RE.search(r.text))


def _norm_game(text: str) -> str:
    """Lower case, roman numeral words as digits, no spaces or punctuation: "Grand Theft Auto VI" -> grandtheftauto6."""
    return "".join(ROMAN.get(t, t) for t in re.findall(r"[a-z0-9]+", text.lower()))


def _same_game(game: str, name: str) -> bool:
    """`game` is the niche game `name`: equal, a shorter form of it ("GTA"), or it plus a suffix that is not another
    version number ("GTA 6 Online" yes, "Grand Theft Auto V" no for the keyword "grand theft auto")."""
    g, n = _norm_game(game), _norm_game(name)
    if not g or not n:
        return False
    if g == n or (len(g) >= 3 and g in n):
        return True
    i = g.find(n)
    return i >= 0 and not re.match(r"\d", g[i + len(n) :])


def other_game(value: object, ctx: JudgeContext) -> str | None:
    """Why the footage rule is unsupported when it names a game other than the niche game, else None. A campaign
    that clips a named streamer may still want another game (2026-12-12: a Fortnite co-stream campaign of streamers
    who also play GTA 6 was joined for the GTA 6 niche; our accounts post the niche game only)."""
    game = value.strip() if isinstance(value, str) else ""
    if not game or not ctx.niche_games:
        return None
    if any(_same_game(game, name) for name in ctx.niche_games):
        return None
    return f"the footage must show {game}, not the niche game ({ctx.niche_games[0]})"


def deferrable(r: ExtractedRule, rule: CampaignRule) -> bool:
    """An UNCLEAR rule whose only problem is that its details show after joining. Unsupported rules, invented quotes,
    quotes that do not fit their capability and missing account facts are never deferred."""
    if rule.verdict is not RuleVerdict.UNCLEAR or any(n in rule.why for n in NEVER_DEFERRED):
        return False
    if rule.why.startswith((OPERATOR_WHY, OVERLAY_LATER)):  # operator confirms after joining; image after joining
        return True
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
    cap = BY_ID.get(r.capability or "")
    if footage_elsewhere(r):  # before the model's `unclear` flag: never deferred to after joining (2026-12-12)
        return _rule(r, U, NEVER_DOWNLOADED)
    if one_dated_stream(r):
        return _rule(r, U, ONE_STREAM)
    decided_in_code = cap is not None and (cap.kind in ("operator", "fact") or cap.id == "requirements_doc")
    if r.unclear and not decided_in_code:
        return _rule(r, Q, r.why or "the model could not read this rule clearly")
    if cap is None or cap.kind == "none" or cap.id == "banned_topics":
        # Wording we never produce or always prevent, however the model mapped it (2026-12-08: the same thumbnail
        # rule came back as banned_topics on one read and as no capability on the next).
        low = r.text.lower()
        if any(stem in low for stem in MET_TOPIC_STEMS) and not any(w in low for w in REQUIRE_WORDS):
            return _rule(r, S, "never produced: no custom thumbnails are uploaded and every caption is English")
        if negative_topic(low, ctx):
            return _rule(r, S, "prevented: moments that portray anyone negatively are rejected (skip rule)")
    if cap is None:
        return _rule(r, U, r.why or "no pipeline capability matches this rule")
    if cap.kind == "none":
        return _rule(r, U, f"not supported yet: {cap.meaning}")
    if cap.kind == "operator":
        if rule_key(r.text) in ctx.confirmed:
            return _rule(r, S, "confirmed by the operator")
        return _rule(r, Q, OPERATOR_WHY + _operator_task(cap.id, r.text))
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
            game = other_game(p.get("game"), ctx)
            if game is not None:
                return _rule(r, U, game)
            channels = [c.lower().lstrip("@") for c in _strs(p.get("channels"))]
            if not channels:  # the page links the channel (twitch.tv/<login>) without naming the login in the rule
                channels = linked_channel_for(r.text, ctx.page_text)
            bad = [c for c in channels if not LOGIN_RE.match(c)]
            if not channels or bad:
                return _rule(r, Q, "no valid Twitch channel login named" + (f" ({', '.join(bad)})" if bad else ""))
            return _rule(r, S, params={"channels": channels})
        case "supplied_files":
            game = other_game(p.get("game"), ctx)
            if game is not None:
                return _rule(r, U, game)
            urls = _strs(p.get("urls"))
            if any(h in u.lower() for u in urls for h in OTHER_HOSTS):
                return _rule(r, U, NEVER_DOWNLOADED)
            return _rule(r, S, params={"urls": urls})
        case "recency_days":
            since = _date(p.get("text"))
            if since is not None:  # "from <date> to campaign end": never older than the date, at most 7 days
                age = (ctx.today - since).days
                if age < 1:
                    return _rule(r, Q, f"footage allowed only from {since.isoformat()}, under a day ago")
                return _rule(r, S, params={"days": min(7, age), "text": since.isoformat()})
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
        case "creative_quality":
            return _rule(r, S, params={"text": r.text[:500]})
        case "show_streamer_face" | "streamer_focus":
            return _rule(r, S)
        case "overlay_image":
            if ctx.overlay_ok is None:
                return _rule(r, Q, OVERLAY_LATER)
            if ctx.overlay_ok:
                return _rule(r, S, params={"urls": _strs(p.get("urls"))})
            return _rule(r, U, ctx.overlay_problem or "no usable image found for the overlay")
        case "requirements_doc":
            urls = [u for u in _strs(p.get("urls")) if u.startswith("http")]
            missing = [u for u in urls if not _doc_was_read(u, ctx.docs_read)]
            if (urls and not missing) or (not urls and ctx.docs_read and not ctx.docs_failed):
                return _rule(r, S, "the linked document was read; its rules are checked one by one")
            failed = "; ".join(ctx.docs_failed)[:300]
            return _rule(r, Q, f"linked document not read: {', '.join(missing) or failed or 'no link found'}")
        case "banned_topics":
            topics = [t.lower() for t in _strs(p.get("topics"))]
            unknown = [
                t
                for t in topics
                if t not in TOPIC_SKIP_RULES
                and t not in TOPIC_REVIEW_FLAGS
                and not negative_topic(t, ctx)
                and not any(stem in t for stem in MET_TOPIC_STEMS)
            ]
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
            | "original_clips"
            | "no_platform_branding"
            | "no_ai_editing"
            | "same_niche_audience"
        ):
            return _rule(r, S)
        case "audience_tier1_min" | "engagement_min":
            need = _num(p.get("percent"))
            have = ctx.facts.tier1_audience_pct if cap.id == "audience_tier1_min" else ctx.facts.engagement_rate_pct
            if need is None:
                return _rule(r, Q, "no percentage given")
            if have is None:  # Carson, 2026-12-04: treat as met until real analytics numbers are in config
                return _rule(r, S, f"assumed met (needs {need:g}%): no analytics number entered yet")
            return _rule(r, S) if have >= need else _rule(r, U, f"needs {need:g}%, the account has {have:g}%")
        case "connected_socials":
            if ctx.facts.socials_connected is True:
                return _rule(r, S, "the posting accounts are connected on Content Rewards (operator, account facts)")
            if ctx.facts.socials_connected is False:
                return _rule(r, U, "the posting accounts are not connected on Content Rewards")
            # Carson 2026-12-08: never asked; assumed met (like follower counts) until the fact says otherwise
            return _rule(r, S, "assumed met: posting accounts connected on Content Rewards (not recorded yet)")
        case "followers_min":
            need = _num(p.get("count"))
            plats = [x.lower() for x in _strs(p.get("platforms"))] or sorted(ours)
            if need is None:
                return _rule(r, Q, "no follower count given")
            missing = [pl for pl in plats if pl in ours and Platform(pl) not in ctx.facts.followers]
            if missing:  # Carson, 2026-12-04: never asked; assumed met until counts are in config
                return _rule(r, S, f"assumed met (needs {need:g} followers): no count entered yet")
            low = [pl for pl in plats if pl in ours and ctx.facts.followers[Platform(pl)] < need]
            return _rule(r, U, f"needs {need:g} followers on {', '.join(low)}") if low else _rule(r, S)
    return _rule(r, U, f"no verdict logic for {cap.id}")  # pragma: no cover - every catalogue id is handled above


def _operator_task(capability: str, text: str) -> str:
    return "do it yourself once, or check that it is true for your account: " + text[:240]


def judge_all(rules: Sequence[ExtractedRule], ctx: JudgeContext) -> list[CampaignRule]:
    return [judge(r, ctx) for r in rules]


def blocking(rules: Sequence[CampaignRule]) -> list[CampaignRule]:
    """Every rule that is not supported (after joining, all of these block)."""
    return [r for r in rules if r.verdict is not RuleVerdict.SUPPORTED]


def blocking_before_join(rules: Sequence[CampaignRule]) -> tuple[list[CampaignRule], list[CampaignRule]]:
    """(rules that block the join, rules deferred to the post-join check)."""
    blocked = blocking(rules)
    return [r for r in blocked if not r.deferred], [r for r in blocked if r.deferred]
