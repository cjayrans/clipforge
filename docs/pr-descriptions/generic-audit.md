# Generic audit: no streamer- or campaign-specific hardcoding (`chore/generic-audit` → `feat/moments-v2`)

The pipeline must work for any streamer and any campaign. GTA 6 is the niche, but no one streamer may be special-cased.
This PR audits `src/`, `config/`, `prompts/` and the guidance docs on top of Moments v2, fixes what it found, adds a
config default for the moment profile, and adds a test that fails if a streamer, campaign, agency or channel name
comes back.

## What the audit found

| Where | Finding | Fix |
|---|---|---|
| `config/moment_profiles/gta6-streamer.yaml:1` | Header named the three campaigns (Boeshi, Dylan Page, AsianJeff) | Generic header, plus a note that per-streamer settings go in the campaign JSON |
| same, `bit` archetype | "negotiating like a loan shark" in the description and as the only example: one streamer's bit from the source-2 VOD | "The streamer's own deadpan or roleplay bit"; examples: staying in character with an NPC, a deadpan remark on something absurd |
| same, `npc_absurd` | "an NPC holding your necklace until you pay": the same source-2 clip (old clip 24 / shadow #5) | "an NPC who keeps following the streamer around" |
| same, `ranker_notes` | "English-language moments travel best" came from one brief's 40%+ tier-1 audience rule (research note) | Removed. That campaign's `rules_notes` already carries the audience rule, and `campaign_brief()` feeds it to every ranker prompt |
| same, `bit` / `chat_interplay` | "he cracks", "he ignores it" assumed a male streamer | "the streamer" |
| `prompts/clip_copy.md` | Style example "humor or meme captions… a relatable reaction" repeats one campaign's `copy_style_notes` | "write in that style, and only that style"; otherwise plain and curious |
| `src/clipforge/schemas.py:349` | `slugify` docstring example was a real campaign name | `'Some Streamer Clipping (Agency)'` (**contract file, docstring only; no field or type change**) |
| `CLAUDE.md`, `README.md`, `docs/PROMPTS.md`, `docs/CLAUDE_CHAT_PROMPTS.md` | Guidance pinned `campaigns/dylan-page-gta6.json` | `campaigns/<slug>.json`; CLAUDE.md points to CAMPAIGNS.md and states the generic-code rule |

Checked and clean: the other prompts (`propose_moments`, `score_moments`, `judge_frames`, `score_windows`), all of `src/`
(no names, channels, tags, overlay or facecam boxes, or thresholds copied from a brief), and `config/clipforge.example.yaml`.
The other catalogue examples (misclicked purchase, selfie-stick NPC, pulled into a wall, egg off the tower) come from
launch-week clips across many streamers (`docs/research/clipping-gta6-moment-types.md`) and stay.
`AD_LABEL_POS` and the facecam constants are geometry that every overlay is checked against, not values from one campaign.

Not changed on purpose: `docs/CAMPAIGNS.md`, `docs/research/` and `docs/pr-descriptions/` (records of real campaigns),
`campaigns/*.json`, and the marketplace names Content Rewards and Vyro (the refused-domain list and the `Marketplace`
enum need them).

## Default moment profile

On Moments v2, a campaign with no `moment_profile` used the old transcript-window ranker even for streamer footage.
Now:

- `AppConfig.default_moment_profiles` (`config.py`, shown in `clipforge.example.yaml`) maps `footage_mode` to a
  profile. The default is `{streamer_stream: gta6-streamer}`, so the git-ignored live `config/clipforge.yaml` needs no
  edit.
- `ingest.registry.apply_campaign_defaults` fills it in at `cf campaign add`, before `validate_campaign_setup`, so an
  unknown default fails registration like an explicit one would. It prints what it chose, and the value is stored on
  the campaign row.
- Only for `content_kind: game`. A talk campaign (including `streamer_stream` talk) keeps the transcript-window
  ranker, because the profiles describe game footage. An explicit `moment_profile` always wins.
- All three existing campaign files set `moment_profile` explicitly, so nothing changes for them.

## Versions

- `gta6-streamer-v2` → `gta6-streamer-v3` (catalogue wording changed, as the profile header requires). Weights, gates
  and rubric are unchanged.
- `clip_copy` 3 → 4.
- `cf report moments` keeps v2 and v3 rows apart.

## Tests

- `tests/test_no_campaign_hardcoding.py` scans every text file under `src/`, `config/`, `prompts/` (except the
  operator's git-ignored `config/clipforge.yaml`). The banned terms are a static list (streamers, agencies, the
  loan-shark/necklace bits, `leonida`) plus values read from each `campaigns/*.json`: file stem, full name, stream
  channels, tag and link tokens, and the overlay asset folder. A new campaign file extends the check without a code
  change. A self-test plants names in a tmp dir. Run against the unfixed base it reports the five hits above.
- `tests/ingest/test_campaign_setup.py`: a new streamer_stream game campaign gets `gta6-streamer`; an explicit
  profile wins; talk or supplied campaigns get none; an unknown default is refused before anything is saved.
- Version pins updated in the rank and pipeline tests.

`make lint test`: 1558 passed, 17 skipped. `mypy --strict` on `schemas.py` and `compliance.py`: clean.

Nothing here publishes, approves or touches `PUBLISH_MODE`. No compliance rule changes.
