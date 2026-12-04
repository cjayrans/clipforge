"""finder-v3 in Telegram: a Join button for each discovered campaign whose visible rules are all supported but that the
browser does not join (Whop-hosted, automation off or paced out), and `/brief <id>` to check a pasted brief."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from clipforge.db import CampaignRow, DiscoveredCampaignRow, session_scope
from clipforge.discover import confirm
from clipforge.review import keyboards
from clipforge.review.notify import Notifier, NotifyError
from clipforge.review.service import get_flag, set_flag
from clipforge.schemas import CampaignStatus

log = logging.getLogger(__name__)


def join_flag(row_id: int) -> str:
    return f"join_sent:{row_id}"


def join_text(row: DiscoveredCampaignRow) -> str:
    rate = f"${row.rate_usd:.2f}/1K" if row.rate_usd is not None else "rate ?"
    left = ""
    if row.budget_total_usd and row.budget_paid_usd is not None:
        left = f", {(row.budget_total_usd - row.budget_paid_usd) / row.budget_total_usd * 100:.0f}% budget left"
    return (
        f"JOIN? {row.title}\n{rate}{left}, {row.participants or 0} creators, {', '.join(row.platforms)}\n"
        f"Every visible rule is supported{_deferred_note(row)}. Join it on the site, then send:\n"
        f"/brief {row.id} <paste the full brief>\n"
        "The brief is checked again (some rules only show after joining); any rule we cannot follow pauses it."
    )


def _deferred_note(row: DiscoveredCampaignRow) -> str:
    n = sum(1 for r in row.rules_json or [] if isinstance(r, dict) and r.get("deferred"))
    return f" except {n} detail(s) shown only after joining" if n else ""


def join_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Open campaign", url=url)]])


def confirm_flag(campaign_id: int, gid: str) -> str:
    """One message per campaign and group of pending rules (a new rule after a re-check sends a new message)."""
    return f"confirm_sent:{campaign_id}:{gid}"


async def send_pending_confirmations(factory: sessionmaker[Session], notifier: Notifier) -> int:
    """For each PAUSED campaign whose only open rules wait for the operator: one message listing them, with a
    Confirm button (`discover/confirm.py`)."""
    with session_scope(factory) as session:
        rows = session.scalars(select(CampaignRow).where(CampaignRow.status == CampaignStatus.PAUSED)).all()
        todo = []
        for r in rows:
            if not confirm.only_operator_left(r):
                continue
            for group in confirm.groups(r):
                gid = confirm.group_id(group)
                if get_flag(session, confirm_flag(r.id, gid)) is None:
                    ai = group[0].capability == confirm.AI_CAPABILITY
                    todo.append((r.id, gid, ai, confirm.message(r, group), r.source_page_url or r.url))
    sent = 0
    for campaign_id, gid, ai, text, url in todo:
        flag = confirm_flag(campaign_id, gid)
        try:
            await notifier.send_text(text, keyboards.rules_confirm_keyboard(campaign_id, gid, url, risk=ai))
        except NotifyError as exc:
            log.warning("confirm message for campaign %s not sent (%s); will retry", campaign_id, exc)
            continue
        with session_scope(factory) as session:
            set_flag(session, flag, "sent")
        sent += 1
    return sent


async def send_pending_join_buttons(factory: sessionmaker[Session], notifier: Notifier) -> int:
    with session_scope(factory) as session:
        rows = session.scalars(
            select(DiscoveredCampaignRow)
            .where(DiscoveredCampaignRow.decision == "join_button")
            .order_by(DiscoveredCampaignRow.id)
        ).all()
        todo = [(r.id, join_text(r), r.url) for r in rows if get_flag(session, join_flag(r.id)) is None]
    sent = 0
    for row_id, text, url in todo:
        try:
            message_id = await notifier.send_text(text, join_keyboard(url))
        except NotifyError as exc:
            log.warning("join button %s not sent (%s); will retry", row_id, exc)
            continue
        with session_scope(factory) as session:
            row = session.get(DiscoveredCampaignRow, row_id)
            if row is not None:
                row.message_id = message_id
            set_flag(session, join_flag(row_id), "sent")
        sent += 1
    return sent
