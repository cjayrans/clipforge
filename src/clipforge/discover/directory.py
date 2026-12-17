"""Read the public Content Rewards discover directory and campaign pages (plain HTTP, no login).

robots.txt (read 2026-11-27) allows `/c/discover` and `/c/campaigns/`; it disallows `/api/`, which is never called.
The pages are server-rendered Next.js: the campaign data is in the page's flight payload (`self.__next_f.push`), so
the parser reads those JSON objects rather than the markup. Directory cards carry `availableBudgetRaw`, `id`,
`title`, `platforms`, `payoutSortRaw` (rate per 1K), `budgetSpentRaw`/`budgetTotalRaw`, `creatorCountRaw`,
`requiresApplication`, `type`, `category`, `description`. A campaign page carries its `payouts` per platform
(`rateCents`, `minPayoutCents`, `maxPayoutCents`), `status`, `configuration.content.contentTypes`, `metrics` and
`briefCounts` (requirements and files shown only after joining). If the format changes and nothing parses,
`DirectoryError` is raised (the nightly job alerts; it never guesses).

Pace: one page at a time, `discovery.page_delay_s` random seconds apart, a timeout and at most 3 attempts per page.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
import urllib.robotparser
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from clipforge.schemas import HostedOn, hosted_on

BASE = "https://contentrewards.com"
USER_AGENT = "Mozilla/5.0 (compatible; clipforge-discovery/1.0; one operator, a few pages a night)"
TIMEOUT_S = 20.0
# Live counters on a campaign page (see Detail.rules_hash): "3h ago" / "12 minutes ago", then "1,234", "$3.2K", "12m".
# Also "an hour ago", "a day ago", "yesterday", "just now" (no digit: number masking alone missed them, so a page read
# at 15:00 and at 17:00 hashed differently and was paid for again; 2026-12-17).
_AGO_RE = re.compile(r"(?:\d[\d,.]*|\ban?\b|\bone\b)\s*[a-z]{0,7}\s+ago\b|\byesterday\b|\bjust now\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d[\d,.]*[kmb]?\b", re.IGNORECASE)
_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[\d+,\s*("(?:[^"\\]|\\.)*")\]\)')


class DirectoryError(RuntimeError):
    pass


@dataclass(frozen=True)
class PlatformPay:
    platform: str
    rate_per_1k: float
    min_payout_usd: float | None
    max_payout_usd: float | None


@dataclass
class Listing:
    campaign_id: str
    url: str
    title: str
    org: str
    category: str
    description: str
    platforms: list[str]
    rate_per_1k: float | None
    budget_total_usd: float | None
    budget_spent_usd: float | None
    creators: int | None
    requires_application: bool
    kind: str  # cpm, pool, bounty, ...
    available_usd: float | None = None  # `availableBudgetRaw`: the only budget a pool card shows

    @property
    def hosted_on(self) -> HostedOn:
        return hosted_on(self.url)

    @property
    def budget_left_pct(self) -> float | None:
        if not self.budget_total_usd or self.budget_spent_usd is None:
            return None
        return max(0.0, (self.budget_total_usd - self.budget_spent_usd) / self.budget_total_usd * 100)

    @property
    def budget_left_usd(self) -> float | None:
        if self.budget_total_usd is None or self.budget_spent_usd is None:
            return self.available_usd
        return max(0.0, self.budget_total_usd - self.budget_spent_usd)

    @property
    def is_pool(self) -> bool:
        """A pool campaign: a fixed budget split by views when it ends (no rate per 1K)."""
        return self.kind == "pool"


@dataclass
class Detail:
    listing: Listing
    status: str
    payouts: list[PlatformPay]
    content_types: list[str]
    hidden_requirements: int
    hidden_references: int
    hidden_content_rules: int
    visible_text: str
    links: list[str] = field(default_factory=list)

    @property
    def accepting(self) -> bool:
        return self.status == "active"

    @property
    def page_text(self) -> str:
        """The text the rule model reads and every rule quote is checked against (one text for both): the page's
        structured facts (title, platforms, payouts, status), its description and its visible text."""
        lst = self.listing
        pays = "; ".join(
            f"{p.platform}: ${p.rate_per_1k:.2f} per 1K views, "
            f"min ${p.min_payout_usd or 0:.2f}, max ${p.max_payout_usd or 0:.2f}"
            for p in self.payouts
        )
        return (
            f"Title: {lst.title}\nOrganization: {lst.org}\nPlatforms: {', '.join(lst.platforms)}\nPayouts: {pays}\n"
            f"Content types: {', '.join(self.content_types) or 'unknown'}\nStatus: {self.status}\n\n"
            f"Description:\n{lst.description}\n\nPage text:\n{self.visible_text}"
        )

    @property
    def page_hash(self) -> str:
        return hashlib.sha256(self.page_text.encode("utf-8")).hexdigest()

    @property
    def rules_hash(self) -> str:
        """Whether the rules may have changed: `page_hash` with every number in the visible page text masked. That
        text carries live counters (budget paid, creators, views) that change between two runs, so the exact hash
        never matched and every campaign's rules were read again every 2 hours (2026-12-12: the Anthropic credit ran
        out). The structured header (title, payout rates, status) and the description stay exact."""
        text = self.page_text
        head = text[: len(text) - len(self.visible_text)]
        masked = _NUMBER_RE.sub("#", _AGO_RE.sub("# ago", self.visible_text))
        return hashlib.sha256((head + masked).encode("utf-8")).hexdigest()

    def pay_for(self, platform: str) -> PlatformPay | None:
        return next((p for p in self.payouts if p.platform == platform), None)


def flight_objects(html: str) -> Iterator[dict[str, Any]]:
    """Every JSON object in the page's Next.js flight payload."""
    try:
        flight = "".join(json.loads(p) for p in _PUSH_RE.findall(html))
    except json.JSONDecodeError as exc:
        raise DirectoryError("campaign page flight payload is not valid JSON strings") from exc
    dec = json.JSONDecoder()
    for m in re.finditer(r'\{"', flight):
        try:
            obj, _ = dec.raw_decode(flight, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def _f(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse_directory(html: str, *, base: str = BASE) -> list[Listing]:
    out: dict[str, Listing] = {}
    for o in flight_objects(html):
        if not ("availableBudgetRaw" in o and "id" in o and "title" in o):
            continue
        cid = str(o["id"])
        out[cid] = Listing(
            campaign_id=cid,
            url=urljoin(base, f"/c/campaigns/{cid}"),
            title=str(o.get("title") or "")[:200],
            org=str(o.get("brand") or o.get("organizationProfileHandle") or "")[:120],
            category=str(o.get("category") or ""),
            description=str(o.get("description") or "")[:4000],
            platforms=[str(p).lower() for p in o.get("platforms") or []],
            rate_per_1k=_f(o.get("payoutSortRaw")),
            budget_total_usd=_f(o.get("budgetTotalRaw")),
            budget_spent_usd=_f(o.get("budgetSpentRaw")),
            creators=int(o["creatorCountRaw"]) if isinstance(o.get("creatorCountRaw"), int) else None,
            requires_application=bool(o.get("requiresApplication")),
            kind=str(o.get("type") or ""),
            available_usd=_f(o.get("availableBudgetRaw")),
        )
    if not out:
        raise DirectoryError("no campaigns found on the discover page (page format changed?)")
    return list(out.values())


def next_page_url(html: str, *, base: str = BASE) -> str | None:
    """The directory's next page (`nextPageHref` in the flight payload, e.g. `/c/discover/clipping?page=2`), or None
    on the last page. Only a same-site discover path is followed."""
    for o in flight_objects(html):
        href = o.get("nextPageHref")
        if isinstance(href, str) and href.startswith("/c/discover"):
            return urljoin(base, href)
    return None


TWITCH_LOGIN_RE = re.compile(r"twitch\.tv/(?!videos\b|directory\b|p/|search\b)([A-Za-z0-9_]{3,25})\b", re.I)


def twitch_logins(text: str) -> list[str]:
    """Twitch channel logins linked in a campaign's text, lower case, first seen first."""
    out: list[str] = []
    for m in TWITCH_LOGIN_RE.finditer(text):
        login = m.group(1).lower()
        if login not in out:
            out.append(login)
    return out


_TITLE_NOISE = re.compile(
    r"\$+[\d,.]+k?|\b(?:clip(?:s|ping|pers)?|campaign|pool|official|twitch|streams?|vods?|cpm|per|1k|views?|"
    r"the|my|and|get|paid|to)\b",
    re.I,
)


def name_from_title(title: str) -> str:
    """The streamer's name a campaign title most likely starts with: the part before the first separator, without
    amounts and clipping words ('$$2,500 Pilat Clipping Campaign' -> 'Pilat'; 'Clip Astrid Wett – $1.25 per 1K
    views' -> 'Astrid Wett'). Only used for an exact Twitch name match."""
    head = re.split(r"\s[|–—:\-]\s|\s[x×]\s|[|–—(\[]", title, maxsplit=1)[0]
    return re.sub(r"\s+", " ", _TITLE_NOISE.sub(" ", head)).strip(" .,!-$")


def visible_text(html: str) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>|<svg.*?</svg>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", "\n", text)
    text = re.sub(r"&amp;", "&", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(dict.fromkeys(lines))[:20000]


def parse_detail(html: str, listing: Listing) -> Detail:
    """The page holds the campaign in two objects (one with `payouts`, one with `configuration`); both are read."""
    camp: dict[str, Any] | None = None
    config: dict[str, Any] = {}
    for o in flight_objects(html):
        if str(o.get("id")) != listing.campaign_id:
            continue
        if camp is None and isinstance(o.get("payouts"), list):
            camp = o
        if not config and isinstance(o.get("configuration"), dict):
            config = o["configuration"]
    if camp is None:
        raise DirectoryError(f"campaign {listing.campaign_id}: no campaign data on its page (format changed?)")
    pays = []
    for p in camp.get("payouts") or []:
        if not isinstance(p, dict) or not p.get("platform"):
            continue
        rate = _f(p.get("rateCents"))
        pays.append(
            PlatformPay(
                platform=str(p["platform"]).lower(),
                rate_per_1k=(rate or 0.0) / 100,
                min_payout_usd=(_f(p.get("minPayoutCents")) or 0.0) / 100
                if p.get("minPayoutCents") is not None
                else None,
                max_payout_usd=(_f(p.get("maxPayoutCents")) or 0.0) / 100
                if p.get("maxPayoutCents") is not None
                else None,
            )
        )
    counts: dict[str, Any] = camp["briefCounts"] if isinstance(camp.get("briefCounts"), dict) else {}
    content: dict[str, Any] = config["content"] if isinstance(config.get("content"), dict) else {}
    types = [str(t.get("id")) for t in content.get("contentTypes") or [] if isinstance(t, dict)]
    if not types:
        types = [str(c.get("id")) for c in camp.get("contentTypes") or [] if isinstance(c, dict)]
    metrics: dict[str, Any] = camp["metrics"] if isinstance(camp.get("metrics"), dict) else {}
    if isinstance(camp.get("description"), str):
        listing.description = camp["description"][:4000]
    if metrics.get("budgetSpentCents") is not None and camp.get("budgetCents") is not None:
        listing.budget_spent_usd = float(metrics["budgetSpentCents"]) / 100
        listing.budget_total_usd = float(camp["budgetCents"]) / 100
    if isinstance(metrics.get("creatorCount"), int):
        listing.creators = metrics["creatorCount"]
    page = visible_text(html)
    links = sorted(set(re.findall(r"https?://[^\s\"'<>)]+", listing.description)))
    return Detail(
        listing=listing,
        status=str(camp.get("status") or ""),
        payouts=pays,
        content_types=types,
        hidden_requirements=int(counts.get("creatorRequirements") or 0),
        hidden_references=int(counts.get("references") or 0),
        hidden_content_rules=int(counts.get("contentRules") or 0),
        visible_text=page,
        links=links,
    )


def _same_site(request: httpx.Request) -> None:
    if hosted_on(str(request.url)) != "contentrewards":
        raise DirectoryError(f"refused a request to {request.url.host} (discovery reads contentrewards.com only)")


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError)


class DirectoryClient:
    """The one HTTP client for the public directory (timeouts, 3 attempts, human pace, robots.txt honoured)."""

    def __init__(
        self,
        *,
        delay_s: tuple[float, float] = (3.0, 10.0),
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        backoff_s: float = 2.0,
    ) -> None:
        self.http = http or httpx.Client(timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        # Every hop, redirects included, must stay on contentrewards.com (Whop's terms ban automated access).
        self.http.event_hooks.setdefault("request", []).append(_same_site)
        self.delay_s = delay_s
        self.sleep = sleep
        self.rng = rng or random.Random()
        self.backoff_s = backoff_s
        self._robots: urllib.robotparser.RobotFileParser | None = None
        self._first = True
        self.fetched: list[str] = []

    def _allowed(self, url: str) -> bool:
        if self._robots is None:
            rp = urllib.robotparser.RobotFileParser()
            parts = urlsplit(url)
            try:
                resp = self.http.get(f"{parts.scheme}://{parts.netloc}/robots.txt")
                rp.parse(resp.text.splitlines() if resp.status_code == 200 else [])
            except httpx.HTTPError:
                rp.parse([])
            self._robots = rp
        return self._robots.can_fetch(USER_AGENT, url)

    def get(self, url: str) -> str:
        if hosted_on(url) != "contentrewards":
            raise DirectoryError(f"discovery only reads contentrewards.com, not {urlsplit(url).netloc}")
        if "/api/" in urlsplit(url).path or not self._allowed(url):
            raise DirectoryError(f"robots.txt disallows {urlsplit(url).path}")
        if not self._first:
            self.sleep(self.rng.uniform(*self.delay_s))
        self._first = False
        for attempt in Retrying(
            retry=retry_if_exception(_retryable),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=self.backoff_s, max=30),
            sleep=self.sleep,
            reraise=True,
        ):
            with attempt:
                resp = self.http.get(url)
                resp.raise_for_status()
        self.fetched.append(url)
        return resp.text
