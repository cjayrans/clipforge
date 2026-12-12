"""Cost ledger and monthly spend cap (PRD F10, COMPLIANCE #12).

Every Anthropic / Groq call records its usage with `record()`. Before each paid stage the pipeline calls `guard()`,
which raises `SpendCapReached` when the pipeline is paused or month-to-date spend has reached
`monthly_api_cap_usd`. The pipeline catches it and calls `pause()`; `cf resume` calls `resume()`.

`resume()` only clears the pause flag. If month-to-date spend is still at or over the cap, the next `guard()` raises
again — to keep going in the same month, raise `monthly_api_cap_usd` in config first.

Months are calendar months in the operator's timezone (`AppConfig.timezone`).

Per-source guard (moments-v2): while the pipeline works on one source it wraps the work in `for_source(id, stage)`.
Every cost row recorded inside is tagged with that source and stage, and `guard()` also raises
`SourceSpendCapReached` once that source has cost `per_source_cap_usd`. That error stops the source, not the run.

Gemini caps (finder-v3, COMPLIANCE #17): before every Gemini call `gemini_guard()` adds the call's estimated cost to
what Gemini has already cost for this VOD (`gemini.per_vod_cap_usd`) and tonight (`gemini.per_night_cap_usd`, the
operator-timezone calendar day) and raises `GeminiCapReached` if either would be passed. It stops Gemini work only
(the source keeps what was already judged); the month is not paused.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clipforge.config import AppConfig, Price
from clipforge.db.models import CostRow, FlagRow, utcnow
from clipforge.db.transitions import Actor, record_event

PAUSE_FLAG = "pipeline_paused"

# unit_kind -> (Price field, units per priced quantity)
UNIT_PRICING: dict[str, tuple[str, float]] = {
    "input_tokens": ("input_per_mtok", 1_000_000),
    "output_tokens": ("output_per_mtok", 1_000_000),
    "audio_seconds": ("per_audio_hour", 3600),
}


class SpendCapReached(RuntimeError):
    def __init__(self, month_to_date_usd: float, cap_usd: float, *, paused_reason: str | None = None) -> None:
        self.month_to_date_usd = month_to_date_usd
        self.cap_usd = cap_usd
        self.paused_reason = paused_reason
        if paused_reason is not None:
            msg = f"pipeline is paused ({paused_reason}); run `cf resume`"
        else:
            msg = f"monthly API spend ${month_to_date_usd:.2f} reached the cap ${cap_usd:.2f}"
        super().__init__(msg)


class SourceSpendCapReached(RuntimeError):
    """One source has cost `per_source_cap_usd`. Stops work on that source only (the run goes on)."""

    def __init__(self, source_id: int, spent_usd: float, cap_usd: float) -> None:
        self.source_id = source_id
        self.spent_usd = spent_usd
        self.cap_usd = cap_usd
        super().__init__(f"source {source_id} has cost ${spent_usd:.2f}, at its cap ${cap_usd:.2f}")


class GeminiCapReached(RuntimeError):
    """A Gemini call would pass the per-VOD or per-night Gemini cap. Stops Gemini work (scope vod: this source;
    scope night: every source until tomorrow); never pauses the month."""

    def __init__(self, scope: str, spent_usd: float, estimate_usd: float, cap_usd: float) -> None:
        self.scope = scope
        self.spent_usd = spent_usd
        self.estimate_usd = estimate_usd
        self.cap_usd = cap_usd
        super().__init__(
            f"Gemini {scope} cap: ${spent_usd:.2f} spent + ${estimate_usd:.3f} for this call would pass ${cap_usd:.2f}"
        )


class GeminiFreeTier(GeminiCapReached):
    """Gemini said the key is on the Free Tier. Free Tier inputs may be used to improve Google's products, which
    licensed campaign footage must never be, so all Gemini work stops for the rest of the night (flag
    `GEMINI_FREE_TIER_FLAG`, dated by the operator-tz night) and the operator is alerted once."""

    def __init__(self, detail: str) -> None:
        self.scope = "night"
        self.spent_usd = 0.0
        self.estimate_usd = 0.0
        self.cap_usd = 0.0
        self.detail = detail
        RuntimeError.__init__(
            self,
            "Gemini key is on the Free Tier: all Gemini work stopped for tonight. Enable billing on the key's "
            f"Google project. Gemini said: {detail}"[:900],
        )


class AnthropicOutOfCredit(RuntimeError):
    """Anthropic said the account's prepaid credit is used up. Every Claude call would fail the same way, so all
    Claude work stops for the rest of the operator-tz day (flag `ANTHROPIC_NO_CREDIT_FLAG`) and the operator is
    alerted once. Not a pause: nothing to resume; the next day tries again (2026-12-12: one empty account sent 26
    failure alerts a night)."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"Anthropic account is out of credit: {detail}"[:500])


class UnknownPrice(KeyError):
    pass


GEMINI_SERVICE = "gemini"
GEMINI_FREE_TIER_FLAG = "gemini_free_tier"  # value: the operator-tz night (YYYY-MM-DD) it was seen
ANTHROPIC_NO_CREDIT_FLAG = "anthropic_no_credit"  # value: the operator-tz night (YYYY-MM-DD) it was seen


@dataclass(frozen=True)
class Attribution:
    source_id: int | None  # None: work not done for one source (e.g. discovery rule checks), tagged by stage only
    stage: str


_CURRENT: contextvars.ContextVar[Attribution | None] = contextvars.ContextVar("cost_attribution", default=None)
_EXTRA_GUARD: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar("cost_guard", default=None)


@contextmanager
def extra_guard(check: Callable[[], None]) -> Iterator[None]:
    """Inside, every `guard()` also runs `check` (it raises SpendCapReached). Used when work runs on a database copy
    so the live database's monthly total and pause flag are still enforced (`cf source shadow-rank --ledger-url`)."""
    token = _EXTRA_GUARD.set(check)
    try:
        yield
    finally:
        _EXTRA_GUARD.reset(token)


@contextmanager
def for_source(source_id: int, stage: str) -> Iterator[None]:
    """Tag every cost row recorded inside with `source_id`/`stage`, and enforce the per-source cap in `guard()`."""
    token = _CURRENT.set(Attribution(source_id, stage))
    try:
        yield
    finally:
        _CURRENT.reset(token)


@contextmanager
def labelled(stage: str) -> Iterator[None]:
    """Tag every cost row recorded inside with `stage` and no source (spend caps by stage, e.g. discovery rules)."""
    token = _CURRENT.set(Attribution(None, stage))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def stage_spend(session: Session, stage: str, *, since: datetime) -> float:
    """USD recorded under `stage` since a time."""
    query = select(func.coalesce(func.sum(CostRow.usd), 0.0)).where(CostRow.stage == stage, CostRow.at >= since)
    return float(session.scalar(query) or 0.0)


def current_attribution() -> Attribution | None:
    return _CURRENT.get()


@contextmanager
def stage(name: str) -> Iterator[None]:
    """Inside `for_source`, tag cost rows with a finer stage (e.g. content, score, vision); otherwise a no-op."""
    current = _CURRENT.get()
    if current is None or current.source_id is None:
        yield
        return
    token = _CURRENT.set(Attribution(current.source_id, name))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def price_usd(app: AppConfig, model: str, units: float, unit_kind: str) -> float:
    """USD for `units` of `unit_kind` on `model`, from `config.prices`."""
    if units < 0:
        raise ValueError("units must be >= 0")
    price: Price | None = app.prices.get(model)
    if price is None:
        raise UnknownPrice(f"no price configured for model {model!r}")
    try:
        field, per = UNIT_PRICING[unit_kind]
    except KeyError as exc:
        raise UnknownPrice(f"unknown unit_kind {unit_kind!r}; expected one of {sorted(UNIT_PRICING)}") from exc
    rate = getattr(price, field)
    if rate is None:
        raise UnknownPrice(f"model {model!r} has no {field} price")
    return float(rate) * units / per


def record(
    session: Session,
    app: AppConfig,
    service: str,
    model: str,
    units: float,
    unit_kind: str,
    *,
    at: datetime | None = None,
) -> CostRow:
    """Append a cost row priced from config, tagged with the current source (if any). Flushes; the caller commits."""
    attribution = _CURRENT.get()
    row = CostRow(
        source_id=attribution.source_id if attribution else None,
        stage=attribution.stage if attribution else None,
        at=at or utcnow(),
        service=service,
        model=model,
        units=units,
        unit_kind=unit_kind,
        usd=price_usd(app, model, units, unit_kind),
    )
    session.add(row)
    session.flush()
    return row


def month_start_utc(now: datetime, tz: ZoneInfo) -> datetime:
    local = now.astimezone(tz)
    start_local = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(UTC)


def month_to_date(session: Session, app: AppConfig, *, now: datetime | None = None) -> float:
    now = now or utcnow()
    start = month_start_utc(now, app.tz)
    total = session.scalar(
        select(func.coalesce(func.sum(CostRow.usd), 0.0)).where(CostRow.at >= start, CostRow.at <= now)
    )
    return float(total or 0.0)


def source_spend(session: Session, source_id: int, *, stage: str | None = None) -> float:
    """USD recorded for one source (optionally one stage), all time."""
    query = select(func.coalesce(func.sum(CostRow.usd), 0.0)).where(CostRow.source_id == source_id)
    if stage is not None:
        query = query.where(CostRow.stage == stage)
    return float(session.scalar(query) or 0.0)


def is_paused(session: Session) -> str | None:
    """The pause reason, or None when not paused."""
    flag = session.get(FlagRow, PAUSE_FLAG)
    return flag.value if flag is not None else None


def guard(session: Session, app: AppConfig, *, now: datetime | None = None) -> float:
    """Raise SpendCapReached if paused or at/over the monthly cap; inside `for_source`, raise SourceSpendCapReached
    when that source is at/over `per_source_cap_usd`. Otherwise return month-to-date USD."""
    mtd = month_to_date(session, app, now=now)
    reason = is_paused(session)
    if reason is not None:
        raise SpendCapReached(mtd, app.monthly_api_cap_usd, paused_reason=reason)
    if mtd >= app.monthly_api_cap_usd:
        raise SpendCapReached(mtd, app.monthly_api_cap_usd)
    extra = _EXTRA_GUARD.get()
    if extra is not None:
        extra()
    attribution = _CURRENT.get()
    if attribution is not None and attribution.source_id is not None:
        spent = source_spend(session, attribution.source_id)
        if spent >= app.per_source_cap_usd:
            raise SourceSpendCapReached(attribution.source_id, spent, app.per_source_cap_usd)
    return mtd


def day_start_utc(now: datetime, tz: ZoneInfo) -> datetime:
    local = now.astimezone(tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def night_key(now: datetime, tz: ZoneInfo) -> str:
    """The operator-tz date a Gemini night belongs to (the same night as `day_start_utc`)."""
    return now.astimezone(tz).date().isoformat()


def mark_gemini_free_tier(session: Session, app: AppConfig, *, now: datetime | None = None) -> bool:
    """Stop Gemini for the rest of tonight. Returns True the first time tonight (the caller alerts once)."""
    key = night_key(now or utcnow(), app.tz)
    flag = session.get(FlagRow, GEMINI_FREE_TIER_FLAG)
    if flag is not None and flag.value == key:
        return False
    if flag is None:
        session.add(FlagRow(key=GEMINI_FREE_TIER_FLAG, value=key))
    else:
        flag.value = key
    session.flush()
    return True


def mark_anthropic_no_credit(session: Session, app: AppConfig, *, now: datetime | None = None) -> bool:
    """Stop Claude calls for the rest of today. Returns True the first time today (the caller alerts once)."""
    key = night_key(now or utcnow(), app.tz)
    flag = session.get(FlagRow, ANTHROPIC_NO_CREDIT_FLAG)
    if flag is not None and flag.value == key:
        return False
    if flag is None:
        session.add(FlagRow(key=ANTHROPIC_NO_CREDIT_FLAG, value=key))
    else:
        flag.value = key
    session.flush()
    return True


def anthropic_no_credit_today(session: Session, app: AppConfig, *, now: datetime | None = None) -> bool:
    flag = session.get(FlagRow, ANTHROPIC_NO_CREDIT_FLAG)
    return flag is not None and flag.value == night_key(now or utcnow(), app.tz)


def gemini_spend(session: Session, *, source_id: int | None = None, since: datetime | None = None) -> float:
    """USD recorded for Gemini, for one source and/or since a time."""
    query = select(func.coalesce(func.sum(CostRow.usd), 0.0)).where(CostRow.service == GEMINI_SERVICE)
    if source_id is not None:
        query = query.where(CostRow.source_id == source_id)
    if since is not None:
        query = query.where(CostRow.at >= since)
    return float(session.scalar(query) or 0.0)


def gemini_guard(session: Session, app: AppConfig, *, estimate_usd: float, now: datetime | None = None) -> float:
    """Before a Gemini call: the usual `guard()` (month cap, pause, per-source cap), then the Gemini caps with this
    call's estimated cost added (COMPLIANCE #17). Returns tonight's Gemini spend so far."""
    now = now or utcnow()
    guard(session, app, now=now)
    flag = session.get(FlagRow, GEMINI_FREE_TIER_FLAG)
    if flag is not None and flag.value == night_key(now, app.tz):
        raise GeminiFreeTier("seen earlier tonight")
    night = gemini_spend(session, since=day_start_utc(now, app.tz))
    if night + estimate_usd > app.gemini.per_night_cap_usd:
        raise GeminiCapReached("night", night, estimate_usd, app.gemini.per_night_cap_usd)
    attribution = _CURRENT.get()
    if attribution is not None:
        vod = gemini_spend(session, source_id=attribution.source_id)
        if vod + estimate_usd > app.gemini.per_vod_cap_usd:
            raise GeminiCapReached("vod", vod, estimate_usd, app.gemini.per_vod_cap_usd)
    return night


def pause(session: Session, reason: str, *, actor: Actor = "system") -> None:
    """Set the pause flag and write an events row. Idempotent."""
    flag = session.get(FlagRow, PAUSE_FLAG)
    if flag is None:
        session.add(FlagRow(key=PAUSE_FLAG, value=reason))
    else:
        flag.value = reason
    record_event(session, "pipeline", "nightly", "running", "paused", actor=actor, detail=reason)
    session.flush()


def resume(session: Session, *, actor: Actor = "operator") -> bool:
    """Clear the pause flag. Returns False if it was not paused."""
    flag = session.get(FlagRow, PAUSE_FLAG)
    if flag is None:
        return False
    session.delete(flag)
    record_event(session, "pipeline", "nightly", "paused", "running", actor=actor, detail="cf resume")
    session.flush()
    return True
