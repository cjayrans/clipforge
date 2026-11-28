"""`cf report gaps [--since 7d]` and the weekly rule-gap digest (Sunday 09:00 ET): what campaign rules blocked us,
grouped by category, sorted by the money they left on the table (the combined remaining budget of the campaigns each
category blocked), with the average rate, example rule texts and the suggested enhancement. The weekly file is written
to `docs/reports/rule-gaps-YYYY-MM-DD.md` (compose mounts ./docs/reports there) for the enhancement release."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import RuleGapRow, utcnow

DIGEST_TOP = 5
DEFERRED_STAGES = ("deferred", "join_outcome")


@dataclass
class GapGroup:
    category: str
    rules: int = 0
    campaigns: dict[str, tuple[float | None, float | None, str]] = field(
        default_factory=dict
    )  # url -> budget, rate, name
    examples: list[str] = field(default_factory=list)
    enhancements: Counter[str] = field(default_factory=Counter)
    verdicts: Counter[str] = field(default_factory=Counter)
    stages: Counter[str] = field(default_factory=Counter)

    @property
    def budget_blocked(self) -> float:
        return sum(b or 0.0 for b, _, _ in self.campaigns.values())

    @property
    def avg_rate(self) -> float | None:
        rates = [r for _, r, _ in self.campaigns.values() if r is not None]
        return sum(rates) / len(rates) if rates else None

    @property
    def enhancement(self) -> str:
        return self.enhancements.most_common(1)[0][0] if self.enhancements else ""


def parse_since(text: str) -> timedelta:
    m = re.fullmatch(r"\s*(\d+)\s*([dhw])\s*", text.lower())
    if not m:
        raise ValueError(f"--since must look like 7d, 48h or 2w, not {text!r}")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(days=n) if unit == "d" else timedelta(hours=n) if unit == "h" else timedelta(weeks=n)


def gap_groups(session: Session, *, since: timedelta, now: datetime | None = None) -> list[GapGroup]:
    now = now or utcnow()
    rows = session.scalars(
        select(RuleGapRow).where(RuleGapRow.last_seen_at >= now - since).order_by(RuleGapRow.id)
    ).all()
    groups: dict[str, GapGroup] = {}
    for r in rows:
        if r.stage in DEFERRED_STAGES:
            continue  # joined anyway: not money blocked (see deferred_joins)
        g = groups.setdefault(r.category, GapGroup(category=r.category))
        g.rules += 1
        g.campaigns[r.campaign_url] = (r.budget_remaining_usd, r.rate_usd, r.campaign_name)
        if len(g.examples) < 3 and r.rule_text not in g.examples:
            g.examples.append(r.rule_text)
        if r.enhancement:
            g.enhancements[r.enhancement] += 1
        g.verdicts[r.verdict] += 1
        g.stages[r.stage] += 1
    return sorted(groups.values(), key=lambda g: (-g.budget_blocked, -len(g.campaigns), g.category))


def deferred_joins(session: Session, *, since: timedelta, now: datetime | None = None) -> list[tuple[str, str, str]]:
    """(campaign, outcome, rules) for campaigns joined with rules checked after joining. Outcome: resolved, paused,
    or pending (deferred, no post-join check yet)."""
    now = now or utcnow()
    rows = session.scalars(
        select(RuleGapRow).where(RuleGapRow.last_seen_at >= now - since, RuleGapRow.stage.in_(DEFERRED_STAGES))
    ).all()
    names: dict[str, str] = {}
    outcomes: dict[str, str] = {}
    texts: dict[str, list[str]] = {}
    for r in rows:
        names[r.campaign_url] = r.campaign_name
        outcomes.setdefault(r.campaign_url, "pending")
        if r.stage == "join_outcome":
            outcomes[r.campaign_url] = r.verdict
        if r.rule_text not in texts.setdefault(r.campaign_url, []):
            texts[r.campaign_url].append(r.rule_text)
    return [(names[u], outcomes[u], "; ".join(texts[u])[:300]) for u in names]


def _money(v: float) -> str:
    return f"${v:,.0f}"


def render_markdown(
    groups: list[GapGroup], *, since: timedelta, now: datetime, joins: list[tuple[str, str, str]] | None = None
) -> str:
    days = since.total_seconds() / 86400
    total = sum(g.budget_blocked for g in groups)
    lines = [
        f"# Rule gaps, last {days:g} days ({now:%Y-%m-%d})",
        "",
        f"{sum(g.rules for g in groups)} rules in {len(groups)} categories blocked campaigns with "
        f"{_money(total)} of remaining budget (a campaign blocked in two categories counts in both).",
        "",
        "| # | category | campaigns | money blocked | avg rate | rules | stage | suggested enhancement |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for i, g in enumerate(groups, 1):
        rate = f"${g.avg_rate:.2f}/1K" if g.avg_rate is not None else "?"
        stage = ", ".join(f"{k} {v}" for k, v in g.stages.most_common())
        lines.append(
            f"| {i} | {g.category} | {len(g.campaigns)} | {_money(g.budget_blocked)} | {rate} | {g.rules} | {stage} | "
            f"{g.enhancement.replace('|', '/')} |"
        )
    for g in groups:
        lines += ["", f"## {g.category}", ""]
        lines += ["- Campaigns: " + "; ".join(sorted(n for _, _, n in g.campaigns.values()))]
        lines += [f'- Example: "{t[:200]}"' for t in g.examples]
        if len(g.enhancements) > 1:
            lines += ["- Other ideas: " + "; ".join(e for e, _ in g.enhancements.most_common()[1:4])]
    if not groups:
        lines += ["", "No rule gaps in this period."]
    if joins:
        lines += [
            "",
            "## Joined with rules checked after joining",
            "",
            "| campaign | outcome | rules |",
            "|---|---|---|",
        ]
        lines += [f"| {n} | {o} | {t.replace('|', '/')} |" for n, o, t in joins]
    return "\n".join(lines) + "\n"


def render_digest(groups: list[GapGroup], *, since: timedelta) -> str:
    if not groups:
        return f"Rule gaps (last {since.days} days): none."
    lines = [f"Rule gaps, last {since.days} days: top {min(DIGEST_TOP, len(groups))} by money blocked"]
    for i, g in enumerate(groups[:DIGEST_TOP], 1):
        rate = f", avg ${g.avg_rate:.2f}/1K" if g.avg_rate is not None else ""
        lines.append(f"{i}. {g.category}: {len(g.campaigns)} campaign(s), {_money(g.budget_blocked)} left{rate}")
        if g.examples:
            lines.append(f'   e.g. "{g.examples[0][:120]}"')
        if g.enhancement:
            lines.append(f"   -> {g.enhancement[:160]}")
    return "\n".join(lines)


def report_gaps(session: Session, settings: Settings, since: str = "7d") -> str:
    """`cf report gaps`: the markdown report on stdout."""
    window = parse_since(since)
    now = utcnow()
    joins = deferred_joins(session, since=window, now=now)
    return render_markdown(gap_groups(session, since=window, now=now), since=window, now=now, joins=joins)


def reports_root() -> Path:
    from clipforge.render.assets import project_root

    return project_root() / "docs" / "reports"


def weekly_gap_report(
    session: Session, settings: Settings, *, now: datetime | None = None, out_dir: Path | None = None
) -> tuple[Path, str]:
    """Write docs/reports/rule-gaps-YYYY-MM-DD.md (operator date) and return (path, Telegram digest)."""
    now = now or utcnow()
    window = timedelta(days=7)
    groups = gap_groups(session, since=window, now=now)
    out = (out_dir or reports_root()) / f"rule-gaps-{now.astimezone(settings.app.tz):%Y-%m-%d}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    joins = deferred_joins(session, since=window, now=now)
    out.write_text(render_markdown(groups, since=window, now=now, joins=joins), encoding="utf-8")
    return out, render_digest(groups, since=window)
