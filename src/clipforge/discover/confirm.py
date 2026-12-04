"""Operator confirmations (finder-v3, 2026-12-04): campaign rules only the account owner can satisfy, once, by hand
(join the campaign's community, put links in the bio, send analytics when asked, an account fact we have no number
for, accepting a "no AI tools" rule). Code never does or assumes them.

A joined campaign whose only open rules are these stays PAUSED and the operator gets a Telegram message listing
exactly what to do, with a Confirm button (`review/discovery.py`); a "no AI tools" rule always gets its own message
and button (a decision about risk, never bundled). A button confirms only the rules of its own message. Confirming
stores one flag per rule
(`rule_ok:<campaign id>:<rule key>`, actor operator) and re-checks the campaign from its saved page text: it becomes
ACTIVE only if every rule is now supported (invariant 16; `campaign_gen.register(allow_resume=True)`).
"""

from __future__ import annotations

import hashlib

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import CampaignRow, record_event
from clipforge.discover import campaign_gen
from clipforge.discover.verdict import needs_operator, rule_key
from clipforge.review.service import set_flag
from clipforge.schemas import CampaignRule, CampaignStatus, RuleVerdict


def flag_key(campaign_id: int, key: str) -> str:
    return f"rule_ok:{campaign_id}:{key}"


def confirmed_keys(session: Session, campaign_id: int | None) -> frozenset[str]:
    if campaign_id is None:
        return frozenset()
    from clipforge.db import FlagRow

    prefix = f"rule_ok:{campaign_id}:"
    keys = session.scalars(select(FlagRow.key).where(FlagRow.key.like(prefix + "%"))).all()
    return frozenset(k[len(prefix) :] for k in keys)


def campaign_rules(row: CampaignRow) -> list[CampaignRule]:
    return [CampaignRule.model_validate(r) for r in row.rules_json or []]


def pending(row: CampaignRow) -> list[CampaignRule]:
    """The rules waiting for the operator."""
    return [r for r in campaign_rules(row) if needs_operator(r)]


def only_operator_left(row: CampaignRow) -> bool:
    """Paused, and every rule that is not supported waits for the operator (nothing else blocks it)."""
    rules = campaign_rules(row)
    open_rules = [r for r in rules if r.verdict is not RuleVerdict.SUPPORTED]
    return row.status is CampaignStatus.PAUSED and bool(open_rules) and all(needs_operator(r) for r in open_rules)


AI_CAPABILITY = "no_ai_editing"


def group_id(rules: list[CampaignRule]) -> str:
    return hashlib.sha256(",".join(sorted(rule_key(r.text) for r in rules)).encode()).hexdigest()[:8]


def groups(row: CampaignRow) -> list[list[CampaignRule]]:
    """The pending rules, as the operator decides them: every "no AI tools" rule on its own (a real decision about
    risk, never bundled with "done" tasks), the one-time tasks together."""
    todo = pending(row)
    ai = [[r] for r in todo if r.capability == AI_CAPABILITY]
    rest = [r for r in todo if r.capability != AI_CAPABILITY]
    return ([rest] if rest else []) + ai


def message(row: CampaignRow, group: list[CampaignRule]) -> str:
    if group and group[0].capability == AI_CAPABILITY:
        return (
            f'DECISION NEEDED: {row.name}\nThis campaign forbids AI clipping tools: "{group[0].text[:200]}"\n'
            "clipforge uses AI to find moments and write hooks (you approve every clip). If the campaign treats that "
            'as an AI clipping tool, clips can be rejected or pay clawed back. Tap "I accept this risk" only if '
            "you decide it is fine for this campaign; otherwise ignore this message and it stays paused."
        )
    lines = [
        f"ALMOST READY: {row.name}",
        "Joined and checked. These need you once (we never do them for you):",
    ]
    for i, r in enumerate(group, 1):
        lines.append(f"{i}. {r.why.split(': ', 1)[-1]}")
    lines.append("Do them, then tap Confirm. The campaign turns ACTIVE once every rule is supported.")
    return "\n".join(lines)


def confirm_group(session: Session, settings: Settings, campaign_id: int, gid: str) -> str:
    """The operator confirmed exactly the rules of one message (`gid`): store it and re-check the campaign (ACTIVE
    only if every rule is then supported). An outdated button confirms nothing."""
    row = session.get(CampaignRow, campaign_id)
    if row is None:
        return f"No campaign {campaign_id}."
    group = next((g for g in groups(row) if group_id(g) == gid), None)
    if group is None:
        return f"{row.name}: this button is outdated (the rules changed); use the newest message."
    for r in group:
        set_flag(session, flag_key(campaign_id, rule_key(r.text)), "confirmed")
    record_event(
        session, "campaign", campaign_id, row.status.value, row.status.value, actor="operator",
        detail=f"confirmed {len(group)} rule(s): " + "; ".join(r.text[:60] for r in group),
    )  # fmt: skip
    return recheck_saved(session, settings, row)


def recheck_saved(session: Session, settings: Settings, row: CampaignRow) -> str:
    """Re-judge the saved campaign with the stored confirmations and register it again (may resume it)."""
    saved = campaign_gen.load_checked(settings.data_dir, row.slug)
    if saved is None:
        return f"{row.name}: its checked brief is not saved; run `cf discover recheck {row.id}`."
    campaign, page_text = saved
    ok = confirmed_keys(session, row.id)
    rules = [
        r.model_copy(update={"verdict": RuleVerdict.SUPPORTED, "why": "confirmed by the operator", "enhancement": ""})
        if needs_operator(r) and rule_key(r.text) in ok
        else r
        for r in campaign.rules
    ]
    campaign = campaign.model_copy(update={"rules": rules})
    campaign_gen.save_checked(campaign, page_text, settings.data_dir)
    new_row, status, why = campaign_gen.register(session, settings, campaign, page_text=page_text, allow_resume=True)
    if status is CampaignStatus.ACTIVE:
        return f"{new_row.name}: ACTIVE. All {len(rules)} rules supported; its streams will be clipped."
    left = [r for r in rules if r.verdict is not RuleVerdict.SUPPORTED]
    return f"{new_row.name}: still PAUSED: " + ("; ".join(f"{r.text[:70]} ({r.why[:80]})" for r in left) or why)[:400]
