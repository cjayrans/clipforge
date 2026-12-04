"""Operator confirmations (finder-v3, 2026-12-04): campaign rules only the account owner can satisfy, once, by hand
(join the campaign's community, put links in the bio, send analytics when asked, an account fact we have no number
for, accepting a "no AI tools" rule). Code never does or assumes them.

A joined campaign whose only open rules are these stays PAUSED and the operator gets one Telegram message listing
exactly what to do, with a Confirm button (`review/discovery.py`). Confirming stores one flag per rule
(`rule_ok:<campaign id>:<rule key>`, actor operator) and re-checks the campaign from its saved page text: it becomes
ACTIVE only if every rule is now supported (invariant 16; `campaign_gen.register(allow_resume=True)`).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import CampaignRow, record_event
from clipforge.discover import campaign_gen
from clipforge.discover.verdict import needs_operator, rule_key
from clipforge.review.service import get_flag, set_flag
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


def message(row: CampaignRow) -> str:
    lines = [
        f"ALMOST READY: {row.name}",
        "Joined and checked. Everything else is supported; these need you once (we never do them for you):",
    ]
    for i, r in enumerate(pending(row), 1):
        task = r.why.split(": ", 1)[-1]
        lines.append(f"{i}. {task}")
    lines.append("Do them, then tap Confirm: the campaign turns ACTIVE and its streams get clipped.")
    return "\n".join(lines)


def confirm_all(session: Session, settings: Settings, campaign_id: int) -> str:
    """The operator confirmed every pending rule of the campaign: store it and re-check (ACTIVE only if every rule
    is then supported). Returns a one-line result."""
    row = session.get(CampaignRow, campaign_id)
    if row is None:
        return f"No campaign {campaign_id}."
    todo = pending(row)
    if not todo:
        return f"{row.name}: nothing waits for a confirmation ({row.status.value})."
    for r in todo:
        set_flag(session, flag_key(campaign_id, rule_key(r.text)), "confirmed")
    record_event(
        session, "campaign", campaign_id, row.status.value, row.status.value, actor="operator",
        detail=f"confirmed {len(todo)} rule(s): " + "; ".join(r.text[:60] for r in todo),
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


def already_confirmed(session: Session, campaign_id: int, rule: CampaignRule) -> bool:
    return get_flag(session, flag_key(campaign_id, rule_key(rule.text))) is not None
