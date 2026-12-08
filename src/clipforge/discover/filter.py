"""Which directory campaigns are worth a rule check (pure): the niche, accepting clips, a good enough rate on a
platform we post to, enough budget left, and no application step."""

from __future__ import annotations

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


def niche_match(listing: Listing, keywords: Sequence[str]) -> bool:
    text = f"{listing.title} {listing.description} {listing.category}".lower()
    return any(k.lower() in text for k in keywords)


def screen_listing(listing: Listing, cfg: DiscoveryConfig, ours: Sequence[Platform]) -> Screen:
    reasons: list[str] = []
    if not niche_match(listing, cfg.niche_keywords):
        reasons.append(NOT_NICHE)
    pool = listing.is_pool and cfg.accept_pools  # split by views: no rate to compare (2026-12-08)
    if listing.kind not in ("cpm", "") and not pool:
        reasons.append(f"{listing.kind} campaign (only per-view campaigns)")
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
