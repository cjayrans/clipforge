"""Nothing in src/, config/ or prompts/ may name a streamer, a campaign, an agency or a channel.

The pipeline must work for any streamer and any campaign. Per-streamer style, tags, overlays, facecam boxes and humor
belong only in the campaign JSON (copy_style_notes, required_caption_tags, overlay, facecam_box). The banned terms are
a static list (streamers, agencies and one-streamer bits seen so far) plus values read from every campaigns/*.json, so
a new campaign file extends the check by itself. campaigns/, docs/ and tests/ are not scanned: they hold the real
campaign data and records.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[1]
SCANNED = ("src", "config", "prompts")
# The operator's local config is git-ignored and never in CI; it is theirs to edit.
SKIPPED = {REPO / "config" / "clipforge.yaml"}

STATIC_TERMS = (
    "boeshi",
    "darealboeshi",
    "dylan",
    "dylan page",
    "dylanpage",
    "asianjeff",
    "asian jeff",
    "newsdaddy",
    "cliplaunch",
    "klipzy",
    "diegoloveless",
    "lucky latvian",
    "dasgasd3m",
    "kai cenat",
    "leonida",
    "loan shark",
    "loan-shark",
    "necklace",
)
_TAG_TOKEN = re.compile(r"[A-Za-z0-9_]{4,}")


def campaign_terms(campaign_dir: Path) -> set[str]:
    """Identifying values from each campaign JSON: name, file stem, stream channels, caption tags/links, asset dir."""
    terms: set[str] = set()
    for path in sorted(campaign_dir.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        terms.add(path.stem)
        if isinstance(data.get("name"), str):
            terms.add(data["name"])
        terms.update(str(c) for c in data.get("stream_channels") or [])
        for tag in (data.get("required_tags") or []) + (data.get("required_caption_tags") or []):
            tag = str(tag)
            if "/" in tag or "." in tag:  # a link such as twitch.tv/<channel>: the last path part names the channel
                last = urlsplit(tag if "//" in tag else f"//{tag}").path.rstrip("/").rsplit("/", 1)[-1]
                if last:
                    terms.add(last)
            else:
                terms.update(_TAG_TOKEN.findall(tag))
        overlay = data.get("overlay") or {}
        if isinstance(overlay.get("path"), str):
            parts = Path(overlay["path"]).parts
            if len(parts) >= 3 and parts[:2] == ("campaigns", "assets"):
                terms.add(parts[2])
    return {t.strip().lower() for t in terms if len(t.strip()) >= 4}


def _pattern(terms: Iterable[str]) -> re.Pattern[str]:
    alts = sorted({re.escape(t.lower()) for t in terms}, key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(alts) + r")(?![a-z0-9])", re.IGNORECASE)


def find_hits(roots: Iterable[Path], terms: Iterable[str], skip: Iterable[Path] = ()) -> list[str]:
    """`<root name>/<path>:<line>: '<match>'` for every line of a text file under `roots` that names a term."""
    pattern = _pattern(terms)
    skipped = set(skip)
    hits: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path in skipped or "__pycache__" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue  # binary
            for n, line in enumerate(text.splitlines(), 1):
                m = pattern.search(line)
                if m:
                    hits.append(f"{root.name}/{path.relative_to(root).as_posix()}:{n}: {m[0]!r}")
    return hits


def test_terms_include_every_campaign_file() -> None:
    terms = campaign_terms(REPO / "campaigns")
    assert len(list((REPO / "campaigns").glob("*.json"))) >= 1
    for path in (REPO / "campaigns").glob("*.json"):
        assert path.stem in terms


def test_no_streamer_or_campaign_names_in_src_config_prompts() -> None:
    terms = set(STATIC_TERMS) | campaign_terms(REPO / "campaigns")
    hits = find_hits([REPO / d for d in SCANNED], terms, SKIPPED)
    assert not hits, (
        "streamer/campaign-specific text found; move it to the campaign JSON or make it generic:\n" + "\n".join(hits)
    )


def test_scanner_finds_planted_names(tmp_path: Path) -> None:
    camp = tmp_path / "campaigns"
    camp.mkdir()
    (camp / "some-streamer-gta6.json").write_text(
        json.dumps(
            {
                "name": "Some Streamer Clipping (Agency)",
                "stream_channels": ["somechannel"],
                "required_caption_tags": ["twitch.tv/somechannel", "#SomeTag"],
                "overlay": {"path": "campaigns/assets/someasset/o.png"},
            }
        ),
        encoding="utf-8",
    )
    terms = campaign_terms(camp)
    assert {"some-streamer-gta6", "some streamer clipping (agency)", "somechannel", "sometag", "someasset"} <= terms
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("x = 1\nURL = 'twitch.tv/SomeChannel'\n", encoding="utf-8")
    (src / "b.yaml").write_text("note: the streamer's own deadpan or roleplay bit\n", encoding="utf-8")
    (src / "c.md").write_text("e.g. negotiating like a Loan Shark\n", encoding="utf-8")
    (src / "d.py").write_text("pan_speed = 1  # dylanesque is a different word only when bounded\n", encoding="utf-8")
    (src / "e.bin").write_bytes(b"\xff\xfe\x00boeshi")
    hits = find_hits([src], terms | set(STATIC_TERMS))
    assert [h.split(":")[0] for h in hits] == ["src/a.py", "src/c.md"]
    assert "'SomeChannel'" in hits[0]
