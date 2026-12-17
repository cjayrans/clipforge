"""Which directory campaigns are worth a rule check (pure): the niche, accepting clips, a good enough rate on a
platform we post to, enough budget left, and no application step."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from clipforge.config import DiscoveryConfig
from clipforge.discover.directory import Detail, Listing
from clipforge.schemas import Platform


@dataclass(frozen=True)
class Screen:
    ok: bool
    reasons: list[str]


NOT_NICHE = "not the niche"
# Screening rule 9 (docs/CAMPAIGNS.md): never a gambling-sponsored campaign. Generic words only; brand names come from
# config (discovery.gambling_keywords). Not "casino" alone: GTA has casino heists.
GAMBLING_WORDS = (
    "gambling", "sportsbook", "bookmaker", "sports betting", "betting site", "betting app", "betting platform",
    "betting brand", "online casino", "crypto casino", "casino bonus", "casino promo", "casino sponsor",
)  # fmt: skip


def gambling_hit(text: str, cfg: DiscoveryConfig) -> str | None:
    """The gambling word or sponsor the text names, else None (whole words, case ignored)."""
    low = text.lower()
    for word in (*GAMBLING_WORDS, *(k.lower() for k in cfg.gambling_keywords)):
        if word and re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", low):
            return word
    return None


def niche_match(listing: Listing, keywords: Sequence[str]) -> bool:
    text = f"{listing.title} {listing.description} {listing.category}".lower()
    return any(k.lower() in text for k in keywords)


def screen_listing(listing: Listing, cfg: DiscoveryConfig, ours: Sequence[Platform]) -> Screen:
    reasons: list[str] = []
    if not niche_match(listing, cfg.niche_keywords):
        reasons.append(NOT_NICHE)
    hit = gambling_hit(f"{listing.title} {listing.org} {listing.description}", cfg)
    if hit is not None:
        reasons.append(f"gambling-sponsored ({hit!r})")
    pool = listing.is_pool and cfg.accept_pools  # split by views: no rate to compare (2026-12-08)
    if listing.kind not in ("cpm", "") and not pool:
        reasons.append(f"{listing.kind} campaign (only per-view campaigns)")
    if listing.category.strip().lower() in {c.strip().lower() for c in cfg.exclude_categories}:
        reasons.append(f"category {listing.category!r} is never stream clipping (discovery.exclude_categories)")
    if listing.requires_application:
        reasons.append("requires an application")
    shared = [p for p in listing.platforms if p in {o.value for o in ours}]
    if not shared:
        reasons.append("none of our platforms")
    if not pool and listing.rate_per_1k is not None and listing.rate_per_1k < cfg.min_rate_per_1k:
        reasons.append(f"rate ${listing.rate_per_1k:.2f}/1K < ${cfg.min_rate_per_1k:.2f}")
    left = listing.budget_left_usd
    if left is None or left < cfg.min_budget_left_usd:
        reasons.append(f"budget left ${left or 0:,.0f} < ${cfg.min_budget_left_usd:,.0f}")
    return Screen(not reasons, reasons)


def screen_detail(detail: Detail, cfg: DiscoveryConfig, ours: Sequence[Platform], kind: str) -> Screen:
    """After reading the page: accepting clips, stream clipping, and the best rate on our platforms."""
    reasons: list[str] = []
    hit = gambling_hit(detail.page_text, cfg)
    if hit is not None:
        reasons.append(f"gambling-sponsored ({hit!r})")
    if not detail.accepting:
        reasons.append(f"not accepting clips (status {detail.status or 'unknown'})")
    if kind != "stream_clipping":
        reasons.append(f"a {kind.replace('_', ' ')} campaign, not stream clipping")
    best = best_rate(detail, ours)
    if detail.listing.is_pool and cfg.accept_pools:
        pass  # a pool has no rate; its budget was screened on the card
    elif best is None or best < cfg.min_rate_per_1k:
        reasons.append(f"best rate on our platforms ${best or 0:.2f}/1K < ${cfg.min_rate_per_1k:.2f}")
    return Screen(not reasons, reasons)


def best_rate(detail: Detail, ours: Sequence[Platform]) -> float | None:
    rates = [p.rate_per_1k for p in detail.payouts if p.platform in {o.value for o in ours}]
    return max(rates) if rates else detail.listing.rate_per_1k
