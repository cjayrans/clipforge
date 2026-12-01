"""Synthetic Content Rewards pages for tests. They copy the structure of the real pages (Next.js flight payload with
the campaign objects, read 2026-11-27) with made-up campaigns: no real campaign, streamer or brand data."""

from __future__ import annotations

import json
from typing import Any

BASE = "https://contentrewards.com"


def _page(objects: list[dict[str, Any]], visible: str = "") -> str:
    flight = "0:" + json.dumps({"children": objects}) + "\n"
    push = json.dumps(flight)
    return (
        "<html><head><title>Discover</title></head><body><main>"
        f"{visible}</main><script>self.__next_f.push([1,{push}])</script></body></html>"
    )


def card(cid: str, **over: Any) -> dict[str, Any]:
    c: dict[str, Any] = {
        "availableBudgetRaw": 4000.0,
        "id": cid,
        "title": f"Streamer {cid} GTA 6 Clipping",
        "brand": "Example Agency",
        "category": "GTA",
        "description": "Clip the streamer's GTA 6 streams.",
        "platforms": ["instagram", "tiktok", "youtube"],
        "payoutSortRaw": 1.0,
        "budgetSpentRaw": 1000.0,
        "budgetTotalRaw": 5000.0,
        "creatorCountRaw": 20,
        "requiresApplication": False,
        "type": "cpm",
    }
    c.update(over)
    return c


def directory(*cards: dict[str, Any]) -> str:
    return _page(list(cards))


def detail_page(
    cid: str,
    *,
    description: str,
    status: str = "active",
    payouts: list[tuple[str, int, int, int]] | None = None,
    content_type: str = "clipping",
    hidden: tuple[int, int, int] = (1, 2, 0),
    visible: str = "",
) -> str:
    payouts = payouts or [("tiktok", 100, 100, 10000), ("instagram", 100, 100, 10000), ("youtube", 50, 100, 10000)]
    camp = {
        "id": cid,
        "name": f"Streamer {cid} GTA 6 Clipping",
        "description": description,
        "status": status,
        "budgetCents": 500000,
        "metrics": {"budgetSpentCents": 100000, "creatorCount": 20},
        "organizationName": "Example Agency",
        "platforms": [p[0] for p in payouts],
        "payoutType": "cpm",
        "requiresApplication": False,
        "payouts": [
            {"platform": p, "rateCents": r, "minPayoutCents": mn, "maxPayoutCents": mx, "payoutType": "cpm"}
            for p, r, mn, mx in payouts
        ],
        "briefCounts": {"creatorRequirements": hidden[0], "references": hidden[1], "contentRules": hidden[2]},
    }
    config = {
        "id": cid,
        "configuration": {"content": {"contentTypes": [{"id": content_type, "name": content_type.title()}]}},
    }
    text = f"<h1>{camp['name']}</h1><p>{description}</p>{visible}<span>Accepting clips</span>"
    return _page([config, camp], text)


def url(cid: str) -> str:
    return f"{BASE}/c/campaigns/{cid}"
