"""Every visible rule of a campaign page, read by Sonnet 5.5 with structured outputs (prompt `rules_extract`).

The model extracts and maps; `verdict.judge` decides in code. The page text is escaped and fenced so a campaign page
cannot pass itself off as instructions. Costs are recorded by the Claude client (service anthropic).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from clipforge.discover.capabilities import CATALOGUE
from clipforge.discover.verdict import ExtractedRule
from clipforge.rank.claude_client import ClaudeClient, RankError, nullable, strict_object
from clipforge.rank.prompts import Prompt, escape_text, load_prompt
from clipforge.schemas import RuleCategory

PROMPT_NAME = "rules_extract"
KINDS = ("stream_clipping", "talk_clipping", "sound", "logo", "ugc", "edits", "other")
PAGE_MAX_CHARS = 30_000
# Long briefs (20-30 rules with quotes and reasons) ran past 8000 output tokens on 2026-12-06. 16000 stays under
# the SDK's non-streaming ceiling.
MAX_TOKENS = 16_000


class RulesError(RuntimeError):
    pass


@dataclass
class Extraction:
    kind: str
    channels: list[str]
    summary: str
    rules: list[ExtractedRule] = field(default_factory=list)
    prompt_tag: str = ""


def _strs() -> dict[str, Any]:
    return nullable({"type": "array", "items": {"type": "string"}})


def _n() -> dict[str, Any]:
    return nullable({"type": "number"})


def schema() -> dict[str, Any]:
    params = strict_object(
        {
            "texts": _strs(), "platforms": _strs(), "channels": _strs(), "urls": _strs(), "topics": _strs(),
            "days": _n(), "min_s": _n(), "max_s": _n(), "minutes": _n(), "count": _n(), "percent": _n(),
            "text": nullable({"type": "string"}), "game": nullable({"type": "string"}),
        }
    )  # fmt: skip
    rule = strict_object(
        {
            "text": {"type": "string"},
            "category": {"type": "string", "enum": [c.value for c in RuleCategory]},
            "capability": {"type": "string", "enum": [c.id for c in CATALOGUE] + ["none"]},
            "params": params,
            "unclear": {"type": "boolean"},
            "after_join": {"type": "boolean"},
            "why": {"type": "string"},
            "enhancement": {"type": "string"},
        }
    )
    return strict_object(
        {
            "campaign_kind": {"type": "string", "enum": list(KINDS)},
            "streamer_channels": {"type": "array", "items": {"type": "string"}},
            "summary": {"type": "string"},
            "rules": {"type": "array", "items": rule},
        }
    )


def render_catalogue() -> str:
    return "\n".join(f"- {c.id}: {c.meaning}" for c in CATALOGUE) + "\n- none: nothing above fits."


def extract_rules(client: ClaudeClient, page: str, *, model: str, prompt: Prompt | None = None) -> Extraction:
    prompt = prompt or load_prompt(PROMPT_NAME)
    user = prompt.render_user(
        catalogue=render_catalogue(),
        categories=", ".join(c.value for c in RuleCategory),
        page=escape_text(page[:PAGE_MAX_CHARS]),
    )
    system = prompt.system.replace("$catalogue", render_catalogue()).replace(
        "$categories", ", ".join(c.value for c in RuleCategory)
    )
    try:
        res = client.json_output(model=model, system=system, user=user, schema=schema(), max_tokens=MAX_TOKENS)
    except RankError as exc:
        raise RulesError(f"rule extraction failed: {exc}") from exc
    data = res.data if isinstance(res.data, dict) else {}
    rules = []
    for r in data.get("rules") or []:
        if not isinstance(r, dict) or not str(r.get("text") or "").strip():
            continue
        cap = r.get("capability")
        rules.append(
            ExtractedRule(
                text=str(r["text"]).strip(),
                category=str(r.get("category") or "other"),
                capability=None if cap in (None, "none") else str(cap),
                params={k: v for k, v in (r.get("params") or {}).items() if v is not None},
                unclear=bool(r.get("unclear")),
                after_join=bool(r.get("after_join")),
                why=str(r.get("why") or "")[:400],
                enhancement=str(r.get("enhancement") or "")[:300],
            )
        )
    kind = str(data.get("campaign_kind") or "other")
    return Extraction(
        kind=kind if kind in KINDS else "other",
        channels=[str(c).lower().lstrip("@") for c in data.get("streamer_channels") or []],
        summary=str(data.get("summary") or "")[:600],
        rules=rules,
        prompt_tag=prompt.tag,
    )
