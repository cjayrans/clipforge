"""`cf source crowd-replay ID [--top 15]`: the crowd stage of the finder on a ranked source, with no Gemini call.

Gathers the source's viewer clips (Twitch Helix, free) and its chat recording, detects chat spikes and merges them
exactly as tonight's run would (current profile: scaling, `clip_min_views`, off-game spans excluded before the cap),
and prints the strongest crowd moments: VOD time, crowd score, who found it, the evidence, and the candidates stored
for that footage before (their old crowd score and review outcome). Writes nothing. Use it to check that the top of
the list is where the stream actually popped off (2026-12-16).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipforge.config import Settings
from clipforge.db import CampaignRow, CandidateRow, ChatStreamRow, SourceRow
from clipforge.ingest.twitch_helix import HelixClient
from clipforge.publish.queries import campaign_model
from clipforge.rank.crowd import inputs as crowd_inputs
from clipforge.rank.crowd.crowd import CrowdCandidate, merge_crowd, overlaps
from clipforge.rank.crowd.finder import min_score
from clipforge.rank.crowd.spikes import clean_messages, detect_spikes
from clipforge.rank.profile import load_profile
from clipforge.track.picks_report import outcome, vod_time


def _before(session: Session, cand: CrowdCandidate, stored: list[CandidateRow]) -> str:
    hits = [c for c in stored if overlaps((c.start_s, c.end_s), cand.span) > 0]
    if not hits:
        return ""
    parts = [
        f"#{c.id} crowd {c.crowd_score:.0f} → {outcome(session, c).value}"
        if c.crowd_score is not None
        else f"#{c.id} → {outcome(session, c).value}"
        for c in hits
    ]
    return "picked before: " + ", ".join(parts)


def crowd_replay(
    session: Session, settings: Settings, source_id: int, top: int = 15, helix: HelixClient | None | str = "auto"
) -> str:
    src = session.get(SourceRow, source_id)
    if src is None:
        return f"source {source_id} not found"
    camp_row = session.get(CampaignRow, src.campaign_id)
    assert camp_row is not None
    campaign = campaign_model(camp_row)
    if campaign.moment_profile is None:
        return f"source {source_id}: campaign {campaign.name!r} has no moment profile"
    profile = load_profile(campaign.moment_profile)
    client = HelixClient.from_settings(settings) if helix == "auto" else helix
    assert not isinstance(client, str)
    inputs = crowd_inputs.gather(
        session, source_id=source_id, url=src.url, helix=client, min_views=profile.crowd.clip_min_views,
        data_dir=settings.data_dir,
    )  # fmt: skip
    duration = src.duration_s or (inputs.vod.duration_s if inputs.vod is not None else 0.0) or 0.0
    exclude: list[tuple[float, float]] = []
    notes = list(inputs.notes)
    if campaign.twitch_game:
        timeline: list[object] = []
        if inputs.chat_stream_id is not None:
            row = session.get(ChatStreamRow, inputs.chat_stream_id)
            timeline = list(row.games_json or []) if row is not None else []
        off, how = crowd_inputs.off_game_for(campaign.twitch_game, client, inputs, list(timeline), duration)
        notes.append(how)
        exclude = off or []
    cleaned = clean_messages(inputs.chat, bots=settings.app.chat.bot_logins, rules=profile.crowd)
    spikes = detect_spikes(cleaned, duration, profile.crowd, gaps=inputs.gaps)
    cands = merge_crowd(inputs.clips, spikes, profile.crowd, duration_s=duration, exclude=exclude)
    stored = list(session.scalars(select(CandidateRow).where(CandidateRow.source_id == source_id)))

    top_views = max((c.views for c in inputs.clips), default=0)
    out = [
        f"Crowd replay, source {source_id} ({campaign.name}, {duration / 3600:.1f} h, profile "
        f"{profile.weights_version}, no Gemini)",
        f"  {len(inputs.clips)} viewer clips (>= {profile.crowd.clip_min_views} views, top {top_views:,}), "
        f"{len(inputs.chat)} chat messages, {len(spikes)} chat spikes, {len(cands)} crowd moments",
    ]
    out += [f"  note: {n}" for n in notes]
    gate = min_score(settings.app.gemini.min_score, profile.gates.min_score)
    bar = (gate - 100 * profile.blend.watched) / max(profile.blend.crowd, 1e-9)
    out.append(f"  a moment needs crowd >= {max(0.0, bar):.0f} to pass min_score {gate:g} (even with Gemini at 100)")
    out.append("")
    for i, c in enumerate(cands[:top], 1):
        out.append(
            f"{i:>2}. {vod_time(c.start_s)}-{vod_time(c.end_s)} crowd {c.score:>5.1f} · {c.found_by} · {c.evidence()}"
        )
        before = _before(session, c, stored)
        if before:
            out.append(f"      {before}")
    missed = [c for c in stored if not any(overlaps((c.start_s, c.end_s), k.span) > 0 for k in cands[:top])]
    if missed:
        out += ["", "Stored candidates outside this top list:"]
        out += [
            f"  #{c.id} {vod_time(c.start_s)} crowd {'-' if c.crowd_score is None else f'{c.crowd_score:.0f}'} "
            f"→ {outcome(session, c).value}"
            for c in missed
        ]
    return "\n".join(out)
