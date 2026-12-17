"""Chat spikes from our own read-only chat recording (pure; no I/O except `load_chat`).

Intensity per bin: each chatter counts for at most `per_user_per_bin` messages, bots and repeated copy-paste count
nothing, and a message that is laughter, hype, a `?` flood or a clip link counts `1 + flood_weight`. The baseline is
the stream's own: median and MAD of the intensity over `chat_baseline_s` around each bin (bins inside recording gaps
are left out, so a reconnect never looks like a spike or a lull). A bin is a spike when its robust z-score reaches
`chat_min_z` with at least `min_unique_chatters` distinct chatters. Adjacent spike bins are one spike.

Chat lags the stream (viewers react after they see it, and the player is behind live), so the moment that caused a
spike is placed `lag_max_s`..`lag_min_s` before it: the spike's window is shifted earlier by that range.
"""

from __future__ import annotations

import gzip
import json
import math
import re
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from clipforge.rank.profile import CrowdRules

CLIP_LINK_RE = re.compile(r"(?:clips\.twitch\.tv/|twitch\.tv/\w+/clip/)", re.I)
QUESTION_FLOOD_RE = re.compile(r"^[\s?¿!]*\?[\s?¿!]*$")
_WORD_RE = re.compile(r"[\w']+")


@dataclass(frozen=True)
class ChatMessage:
    t_s: float  # seconds from the start of the VOD
    user: str  # user id (or login when no id)
    text: str


@dataclass
class ChatSpike:
    peak_s: float  # start of the strongest bin, on the VOD timeline (before the lag shift)
    start_s: float  # shifted window: where the moment that caused it probably is
    end_s: float
    z: float
    messages: int
    unique: int
    laugh: int
    hype: int
    question: int
    clip_links: int
    baseline: float
    bins: list[float] = field(default_factory=list)

    def strength(self, min_z: float, full_z: float) -> float:
        """0..1 chat component of the crowd score: 0 at `min_z` (a spike that barely counts), 1 at `full_z`."""
        if full_z <= min_z:
            return 1.0 if self.z >= full_z else 0.0
        return min(1.0, max(0.0, (self.z - min_z) / (full_z - min_z)))

    def evidence(self) -> str:
        parts = [
            f"chat x{self.messages / max(self.baseline, 0.5):.1f} baseline (z {self.z:.1f}, {self.unique} chatters)"
        ]
        for label, n in (
            ("laugh", self.laugh),
            ("hype", self.hype),
            ("?", self.question),
            ("clip links", self.clip_links),
        ):
            if n:
                parts.append(f"{n} {label}")
        return ", ".join(parts)


@dataclass(frozen=True)
class _Kind:
    laugh: bool
    hype: bool
    question: bool
    clip: bool

    @property
    def flood(self) -> bool:
        return self.laugh or self.hype or self.question or self.clip


def _tokens(text: str) -> set[str]:
    return set(text.split()) | {w.lower() for w in _WORD_RE.findall(text)}


def classify(text: str, rules: CrowdRules) -> _Kind:
    """Emotes match case-sensitively as typed (KEKW) or as lower-case words (lol, lmao)."""
    toks = _tokens(text)
    lowered = {t.lower() for t in toks}

    def hit(words: Sequence[str]) -> bool:
        return any(w in toks or w.lower() in lowered for w in words)

    return _Kind(
        laugh=hit(rules.laugh_tokens),
        hype=hit(rules.hype_tokens),
        question=bool(QUESTION_FLOOD_RE.match(text)),
        clip=bool(CLIP_LINK_RE.search(text)),
    )


def clean_messages(messages: Iterable[ChatMessage], *, bots: Iterable[str], rules: CrowdRules) -> list[ChatMessage]:
    """Drop bots and repeated copy-paste (the same text from the same chatter within `copypasta_window_s`)."""
    bot_set = {b.strip().lower() for b in bots if b.strip()}
    last_text: dict[tuple[str, str], float] = {}
    out: list[ChatMessage] = []
    for m in sorted(messages, key=lambda x: x.t_s):
        if m.user.lower() in bot_set:
            continue
        key = (m.user, " ".join(m.text.lower().split()))
        prev = last_text.get(key)
        last_text[key] = m.t_s
        if prev is not None and m.t_s - prev <= rules.copypasta_window_s:
            continue
        out.append(m)
    return out


def _in_gap(t: float, gaps: Sequence[tuple[float, float]]) -> bool:
    return any(a <= t < b for a, b in gaps)


@dataclass
class _Bin:
    intensity: float = 0.0
    messages: int = 0
    users: set[str] = field(default_factory=set)
    laugh: int = 0
    hype: int = 0
    question: int = 0
    clip: int = 0


def _bins(messages: Sequence[ChatMessage], rules: CrowdRules, n: int) -> list[_Bin]:
    bins = [_Bin() for _ in range(n)]
    per_user: dict[tuple[int, str], int] = defaultdict(int)
    for m in messages:
        i = int(m.t_s // rules.chat_bin_s)
        if not 0 <= i < n:
            continue
        per_user[(i, m.user)] += 1
        if per_user[(i, m.user)] > rules.per_user_per_bin:
            continue
        kind = classify(m.text, rules)
        b = bins[i]
        b.messages += 1
        b.users.add(m.user)
        b.intensity += 1.0 + (rules.flood_weight if kind.flood else 0.0)
        b.laugh += kind.laugh
        b.hype += kind.hype
        b.question += kind.question
        b.clip += kind.clip
    return bins


def detect_spikes(
    messages: Sequence[ChatMessage],
    duration_s: float,
    rules: CrowdRules,
    *,
    gaps: Sequence[tuple[float, float]] = (),
) -> list[ChatSpike]:
    """Chat spikes of one stream, strongest first. `messages` should already be `clean_messages`."""
    if duration_s <= 0 or not messages:
        return []
    n = int(math.ceil(duration_s / rules.chat_bin_s))
    bins = _bins(messages, rules, n)
    valid = [not _in_gap(i * rules.chat_bin_s, gaps) for i in range(n)]
    half = max(1, int(rules.chat_baseline_s / rules.chat_bin_s / 2))
    zs = [0.0] * n
    base = [0.0] * n
    for i in range(n):
        if not valid[i]:
            continue
        window = [bins[j].intensity for j in range(max(0, i - half), min(n, i + half + 1)) if valid[j] and j != i]
        if len(window) < 6:
            continue
        med = statistics.median(window)
        mad = statistics.median(abs(x - med) for x in window)
        scale = max(1.4826 * mad, math.sqrt(max(med, 1.0)), 1.0)  # Poisson floor: a quiet chat's +2 is not a spike
        base[i] = med
        zs[i] = (bins[i].intensity - med) / scale
    hot = [
        i
        for i in range(n)
        if valid[i] and zs[i] >= rules.chat_min_z and len(bins[i].users) >= rules.min_unique_chatters
    ]
    groups: list[list[int]] = []
    for i in hot:
        if groups and i - groups[-1][-1] <= 1:
            groups[-1].append(i)
        else:
            groups.append([i])
    spikes: list[ChatSpike] = []
    for g in groups:
        peak = max(g, key=lambda i: zs[i])
        first_s = g[0] * rules.chat_bin_s
        last_s = (g[-1] + 1) * rules.chat_bin_s
        users: set[str] = set()
        for i in g:
            users |= bins[i].users
        spike = ChatSpike(
            peak_s=peak * rules.chat_bin_s,
            start_s=max(0.0, first_s - rules.lag_max_s),
            end_s=max(0.0, last_s - rules.lag_min_s),
            z=zs[peak],
            messages=sum(bins[i].messages for i in g),
            unique=len(users),
            laugh=sum(bins[i].laugh for i in g),
            hype=sum(bins[i].hype for i in g),
            question=sum(bins[i].question for i in g),
            clip_links=sum(bins[i].clip for i in g),
            baseline=base[peak] * len(g),
            bins=[i * rules.chat_bin_s for i in g],
        )
        if spike.end_s > spike.start_s:
            spikes.append(spike)
    return sorted(spikes, key=lambda s: -s.z)


def load_chat(path: Path, vod_start: datetime) -> list[ChatMessage]:
    """Messages of a recording (`chat.recorder`: gzip JSONL, one {"ts": epoch ms, "u": user id, "m": text} per
    line) on the VOD's timeline. Lines that do not parse are skipped."""
    origin = vod_start.timestamp() * 1000.0
    out: list[ChatMessage] = []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
                out.append(
                    ChatMessage(t_s=(float(row["ts"]) - origin) / 1000.0, user=str(row["u"]), text=str(row["m"]))
                )
            except (ValueError, KeyError, TypeError):
                continue
    return [m for m in out if m.t_s >= 0]
