# finder-v3 dry run, Boeshi source 2: no moments (Gemini key is on the Free Tier)

Run 2026-11-30 10:26–12:32 ET on a2d73c1 (one-off container, `clipforge:finder-v3`, copy of the live DB,
`caffeinate`). It finished on its own in 99 min, so the overload fixes held: no hang, no call past its limits.
**No moments were judged.** Every judge call was refused by quota or overload, so all 52 candidates were dropped.

## Why: the key is a Free Tier key

A text-only probe right after the run (a 429 costs nothing) returned:

- `gemini-3.8-flash`: **429** `Rate limit exceeded for model gemini-3.8-flash (limit: 20 requests per day on Free
  Tier). Please retry in 14h27m12s or upgrade your tier at https://ai.dev/rate-limit.` (`retry-after: 52032`)
- `gemini-3.6-flash`: **503** `gemini-3.6-flash is currently experiencing high demand ...` (`retry-after: 30`)

So the key's Google project has no billing: the judge allows 20 requests a day. The skim (Flash-Lite) got through,
and the watch stage hit the daily cap. **Free Tier prompts and media may be used by Google to improve its
products. The plan requires a paid project for licensed footage.** Runs 1–3 and the timing probe sent 240p skim
proxies and moment windows of Boeshi's VOD on this key. No more Gemini runs until the project has billing
(Tier 1).

The ledger amounts below are our price-table estimates. On the Free Tier Google charged nothing.

## Overload handling, as observed

- 70 Gemini judge attempts: 21 overloaded (503), the rest 429s. 0 client timeouts.
- A 429 asking for ~53,600 s was refused at once (limit 60 s). Before the fix the SDK would have slept 14.9 h.
- 3 candidates went to the fallback `gemini-3.6-flash` after 2 overloaded replies. It was overloaded too (503 ×3)
  and they were dropped.
- Watch stage 28.9 min with 4 in parallel (limit 60 min). No `watch_timeout` drops. Per candidate: median 123 s,
  max 286 s (limit 360 s).

## Generated report


Campaign: Boeshi GTA 6 Clipping (ClipLaunch). Source: https://www.twitch.tv/videos/2939185858 (4.77 h). Dry run on a copy of the live database: no candidates, clips or posts were written; only the cost rows were mirrored to the live ledger.

Crowd: 81 viewer clips of this VOD, no chat log. 52 candidates (12 from the skim), 52 watched by Gemini, 0 picked. Dropped: {'gemini': 52}.

## Top 10

Scores: final = 0.4 crowd + 0.6 watched (0-100); rubric hook arc arousal sendability clarity density (0-10).

| # | window | final | crowd | watched | archetype | rubric | found by | viewer clip | judged by | what happens | crowd evidence | Gemini verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|

**Viewer clips:** 0 of the top 0 overlap a real viewer clip of this VOD (0 were found from one; 81 viewer clips in all).

## Watch stage: models, timeouts, drops

- Candidates: 52; watched (an answer or a drop): 52.
- Judged by: none.
- Fallbacks: 3 (gemini-3.8-flash: 2 overloaded replies).
- Gemini attempts 70: 21 overloaded (503) replies, 0 client timeouts.
- Time per candidate: median 123s, max 286s.
- Drops: gemini 52.
  - 3 x gemini: Gemini call failed after 3 attempt(s): overloaded: InternalServerError 503
  - 1 x gemini: Gemini call failed after 1 attempt(s): RateLimitError 429 (server asked to wait 53622s, over 60s)
  - 1 x gemini: Gemini call failed after 2 attempt(s): RateLimitError 429 (server asked to wait 53589s, over 60s)
  - 1 x gemini: Gemini call failed after 1 attempt(s): RateLimitError 429 (server asked to wait 53596s, over 60s)
  - 1 x gemini: Gemini call failed after 1 attempt(s): RateLimitError 429 (server asked to wait 53533s, over 60s)
  - 1 x gemini: Gemini call failed after 2 attempt(s): RateLimitError 429 (server asked to wait 53494s, over 60s)
  - 1 x gemini: Gemini call failed after 1 attempt(s): RateLimitError 429 (server asked to wait 53418s, over 60s)
  - 1 x gemini: Gemini call failed after 2 attempt(s): RateLimitError 429 (server asked to wait 53433s, over 60s)

## Cost and time per stage

| stage | wall time | cost |
|---|---|---|
| download | 12.4 min | |
| viewer clips (Helix) | 0.0 min | |
| finder: crowd | 0.0 min | |
| finder: skim | 57.5 min | |
| finder: watch | 28.9 min | |
| gemini skim (gemini-3.5-flash-lite) | | $0.319 |
| total | 99.3 min | $0.319 |

Token check: window 86s: count_tokens 8,848 vs estimate 8,182 (0.92x).
Cost rows mirrored to the live ledger: 30.

## Notes

- no chat recording exists for this VOD (recorded before the chat recorder): crowd = viewer clips only
