"""Inline keyboards and callback-data encoding (pure).

Callback data is `<action>:<part>[:<part>...]` and must be at most 64 bytes (Telegram's limit for
InlineKeyboardButton.callback_data; per docs/ARCHITECTURE.md §4.6). Every id in it is an integer or an ISO date.
"""

from __future__ import annotations

from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from clipforge.schemas import BrandDecision, RejectReason

MAX_CALLBACK_BYTES = 64

APPROVE = "ap"
REJECT = "rj"  # open the reason menu
REJECT_REASON = "rr"
NEW_HOOK = "nh"
SHORTER = "sh"
BETTER_MOMENT = "bm"  # reject this clip and render a different moment of the same VOD
ARM = "arm"
SKIP = "skp"
SUBMITTED = "sub"
MISSED = "mis"
RECONCILE = "rc"
VOD_ADD = "va"  # moments-v2: register a proposed VOD as a source
VOD_DISMISS = "vd"
HAND_DONE = "hd"  # Submit-by-hand message: every open submission of the clip was submitted
HAND_MISSED = "hm"
ACTION_OK = "aok"  # Confirm under an action the chat assistant proposed (review/actions.py)
ACTION_NO = "ano"
RULES_CONFIRM = "rok"  # the operator did the one-time rule actions of a joined campaign (discover/confirm.py)

ACTIONS = frozenset(
    {
        APPROVE,
        REJECT,
        REJECT_REASON,
        NEW_HOOK,
        SHORTER,
        BETTER_MOMENT,
        ARM,
        SKIP,
        SUBMITTED,
        MISSED,
        RECONCILE,
        VOD_ADD,
        VOD_DISMISS,
        RULES_CONFIRM,
        HAND_DONE,
        HAND_MISSED,
        ACTION_OK,
        ACTION_NO,
    }  # fmt: skip
)

REASON_LABELS: dict[RejectReason, str] = {
    RejectReason.OFF_BRIEF: "Off-brief",
    RejectReason.BORING: "Boring",
    RejectReason.BAD_CROP: "Bad crop",
    RejectReason.BAD_CAPTIONS: "Bad captions",
    RejectReason.OTHER: "Other",
}


def encode(action: str, *parts: object) -> str:
    if action not in ACTIONS:
        raise ValueError(f"unknown callback action {action!r}")
    data = ":".join([action, *(str(p) for p in parts)])
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback data over {MAX_CALLBACK_BYTES} bytes: {data!r}")
    return data


def decode(data: str) -> tuple[str, list[str]]:
    """Split callback data into (action, parts). Raises ValueError for anything we did not produce."""
    if not data or len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError("bad callback data")
    action, *parts = data.split(":")
    if action not in ACTIONS or any(not p for p in parts):
        raise ValueError("bad callback data")
    return action, parts


def int_part(parts: list[str], index: int = 0) -> int:
    try:
        return int(parts[index])
    except (IndexError, ValueError) as exc:
        raise ValueError("bad callback id") from exc


def _btn(label: str, action: str, *parts: object) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=encode(action, *parts))


def review_keyboard(clip_id: int, stamp: int) -> InlineKeyboardMarkup:
    """Approve / Reject / Better moment carry the render stamp, so a button on an old preview cannot act on a newer
    render. New hook keeps the moment and changes the text on screen; Better moment drops the moment for another."""
    return InlineKeyboardMarkup(
        [
            [_btn("Approve", APPROVE, clip_id, stamp), _btn("Reject", REJECT, clip_id, stamp)],
            [_btn("New hook", NEW_HOOK, clip_id), _btn("Shorter", SHORTER, clip_id)],
            [_btn("Better moment", BETTER_MOMENT, clip_id, stamp)],
        ]
    )


def vod_keyboard(proposal_id: int) -> InlineKeyboardMarkup:
    """Add registers the VOD as a source (the only way a proposed VOD is ever downloaded); Dismiss forgets it."""
    return InlineKeyboardMarkup([[_btn("Yes, clip it", VOD_ADD, proposal_id), _btn("No", VOD_DISMISS, proposal_id)]])


def rules_confirm_keyboard(campaign_id: int, group_id: str, url: str) -> InlineKeyboardMarkup:
    """Confirm stores the operator's confirmation of exactly the rules of this message and re-checks the campaign."""
    return InlineKeyboardMarkup(
        [
            [
                _btn("Confirm: all done", RULES_CONFIRM, campaign_id, group_id),
                InlineKeyboardButton("Open campaign", url=url),
            ]
        ]
    )


def reject_reason_keyboard(clip_id: int, stamp: int) -> InlineKeyboardMarkup:
    buttons = [_btn(label, REJECT_REASON, clip_id, stamp, reason.value) for reason, label in REASON_LABELS.items()]
    return InlineKeyboardMarkup([buttons[:3], buttons[3:]])


def arm_keyboard(day: date) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[_btn("Post tonight", ARM, day.isoformat()), _btn("Skip tonight", SKIP, day.isoformat())]]
    )


def submit_keyboard(submission_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("Submitted", SUBMITTED, submission_id), _btn("Missed", MISSED, submission_id)]])


def hand_keyboard(clip_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("Done", HAND_DONE, clip_id), _btn("Couldn't", HAND_MISSED, clip_id)]])


def action_keyboard(nonce: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("Confirm", ACTION_OK, nonce), _btn("Cancel", ACTION_NO, nonce)]])


def reconcile_keyboard(submission_id: int) -> InlineKeyboardMarkup:
    labels = [
        ("Approved", BrandDecision.APPROVED),
        ("Rejected", BrandDecision.REJECTED),
        ("Pending", BrandDecision.PENDING),
        ("Paid", BrandDecision.PAID),
    ]
    return InlineKeyboardMarkup([[_btn(label, RECONCILE, submission_id, d.value) for label, d in labels]])
