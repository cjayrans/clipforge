# finder-v3: discovery → rule check → join → live chat → crowd + Gemini moments → post → submit

Base: `feat/moments-v2`. Keeps its whole-VOD scan, stall watchdog, spend guard, VOD handling, cross-source selection
and calibration. Nothing merged, nothing restarted, `.env` never read, `PUBLISH_MODE` untouched.

## Approved by Carson (2026-11-28)

Carson approved, in this session on 2026-11-28: the relaxed Content Rewards rule in CLAUDE.md, invariants
13-17, the `schemas.py` contract change, and the $50 monthly cap. The items below are what was approved.
The follow-up adds one more optional field on that contract (`CampaignRule.deferred`) and one on
`SubmissionNotice` (`publish_mode`), both for the two changes he asked for.

## Policy changes (approved)

1. **Content Rewards automation (CLAUDE.md non-negotiable and PRD §3 changed).** The current Creator Terms (17 Nov
   2026) have no clause on automated access, joining or submitting. Whop's Terms (9 Oct 2026, §5) explicitly ban
   "accessing or monitoring any material or information from the Service using any automated means". So, as you
   chose: the browser works **only on contentrewards.com**. Whop-hosted campaigns (Boeshi's is joined there) get a
   Telegram Join message and keep the manual Submit-now flow. Campaigns joined on the Whop experience stay under the
   older Clippers terms, which are not published (legal@contentrewards.com has them).
2. **Five new invariants in COMPLIANCE.md (13-17):**
   - 13: campaign rule check before review and before posting;
   - 14: contentrewards.com only, no password, stop and never retry;
   - 15: 1 join a night and 3 a week, spaced actions;
   - 16: ACTIVE only when every rule is supported and quoted;
   - 17: Gemini caps.
3. **Contract change (`schemas.py`, outside Phase 0):**
   - `CampaignStatus.PAUSED`;
   - `CampaignIn.auto_register_vods`, `min_clip_s`, `max_clip_s`, `rules`, `source_page_url`, and `hosted_on`
     (derived from the URL);
   - `CampaignRule` / `RuleCategory` / `RuleVerdict`;
   - `MomentScore.crowd_score`, `watched_score`, `crowd_evidence`, `gemini`;
   - `FoundBy` adds `crowd_clips`, `chat`, `crowd`, `skim`.

   All additions are optional, so older campaign JSON stays valid.
4. **VODs are registered without a tap** for campaigns with `auto_register_vods` (set only from a rule allowing
   stream footage). They still pass invariant 1. Other campaigns keep Add/Dismiss.

## What it does

- **Discovery** (`discover/`, nightly 22:30 ET + up to 40 min jitter):
  - Reads the public directory and campaign pages over plain HTTP, honouring robots.txt, at human pace. The data
    comes from the pages' Next.js flight payload: rates, payouts per platform, budget, status, content type, and
    how many requirements and files are hidden until joining.
  - Screens campaigns:
    - niche keywords;
    - per-view campaigns only, no application;
    - a platform we post to;
    - rate ≥ $0.75/1K and ≥ 40 % budget left;
    - sound, music and logo campaigns excluded by title.
  - Sonnet extracts every visible rule with a verbatim quote. **The verdict is decided in code**
    (`discover/verdict.py`, catalogue in `capabilities.py`):
    - supported: the rule maps to a pipeline field or a policy the pipeline always follows, or your account facts
      meet it;
    - unsupported: no capability yet;
    - unclear: the quote isn't on the page, the model was unsure, or an account fact is missing.
  - A blocked campaign goes to the gap log.
- **Joining** (`crweb/join.py`): only when every visible rule is supported.
  - The browser joins, reads the full brief and runs the check again. A newly revealed rule we can't follow
    registers the campaign **PAUSED**, logs the gap and alerts you.
  - Otherwise the campaign JSON is generated (`data/campaigns/<slug>.json`) and the campaign is registered ACTIVE.
  - The manual path is the Telegram Join button, then `/brief <id> <brief>` after joining by hand; the same check
    runs on what you paste.
- **Auto-submit** (`crweb/submit.py`, every 60 s): each live post of a contentrewards.com campaign is submitted
  within the 30-minute window.
  - One attempt per post. A failure sends **SUBMIT BY HAND** at once; the Submit-now buttons remain.
  - The Submit-now message says when auto-submit is on, so you don't submit twice.
- **Chat recording** (`cf chat`, new compose service `chat`):
  - Anonymous read-only Twitch IRC over TLS. Go-live is polled with Helix Get Streams every 60 s.
  - One gzip JSONL per stream. Gaps (joining late, drops, Mac sleep, restarts) are recorded and left out of spike
    detection.
  - Reconnects with backoff; join limit 20 per 10 s. A refused login stops it with an alert.
  - The client can only send PASS, NICK, CAP, JOIN, PART and PONG.
  - When a stream ends, its archive VOD is linked by `stream_id` and queued for that night.
- **Moments v3** (`rank/crowd/`, profile `finder: crowd_video`, `gta6-streamer-v3`):
  - Viewer clips: Get Clips, kept only when `video_id` is this VOD and `vod_offset` is set, weighted by
    log(views).
  - Chat spikes: rate against the stream's own baseline, laugh/hype/`?` floods, unique chatters, clip links;
    bots and copy-paste excluded; shifted 5-25 s earlier for chat lag.
  - Low-res Gemini skim of the whole VOD for quiet visual moments.
  - **Gemini watches each candidate** (video + audio, 30 s either side) with a forced schema. It opens on the
    trigger and ends 1.5 s after the payoff, 45 s max. A longer moment gets the tightest self-contained span, or is
    dropped.
  - Final = 0.4 crowd + 0.6 watched (blend in the profile).
  - The transcript only adds caption/hook text and "check this" notes.
- **Pipeline:** a night with no new footage sends **"No new footage tonight"** and makes no paid call. Last night's
  campaign goes last. The campaign rule check runs in QA and again before publishing.
- **Rule-gap log:** `rule_gaps` table and `cf report gaps [--since 7d]`, sorted by money blocked. Every Sunday
  09:00 ET the top 5 go to Telegram and the full report is written to `docs/reports/rule-gaps-YYYY-MM-DD.md`.
  Content Rewards rejection reasons are read weekly.

## Verified against the docs and the SDK

Full notes in `docs/research/gemini-video-verified.md`.

- **Gemini:** the docs moved to aistudio.google.com and use the Interactions API. I checked every name in the
  installed `google-genai` 3.6.1:
  - the video item (`processing: static, fps`, `resolution`);
  - `response_format` with a JSON schema;
  - `generation_config.thinking_level`;
  - `store=False`, and the usage fields.

  Rates: 70 tokens per video frame at low/medium plus 25 audio tokens/s.

  Models: judge `gemini-3.8-flash` ($0.75/$3.75 per 1M, **doubles on 1 Jan 2027**), skim `gemini-3.5-flash-lite`
  ($0.30/$2.50). The docs give conflicting token figures, so the dry run confirms with `count_tokens`.
- **Twitch:**
  - IRC host/port, CAP, PING/PONG, RECONNECT, join limits;
  - Get Clips fields: `video_id` is `""`, `vod_offset` is null until the VOD exists;
  - Get Videos `stream_id`.

  **Not documented:** the anonymous `justinfan` login (your choice). The docs describe a user token and recommend
  EventSub.
- **Content Rewards pages:** structure read from the public pages. The **logged-in pages could not be seen**, so
  `config/crweb_selectors.yaml` ships `verified: false` and `crweb.enabled: false`.

## Dry runs

- **Discovery, real** (`docs/pr-descriptions/finder-v3-discovery-dryrun.md`, 28 Nov):
  - 25 campaigns listed, 8 rule-checked, **0 would be joined today**, Sonnet $0.14, 1.7 min.
  - The first run found three bugs, now fixed and tested:
    - correct platform quotes were judged invented;
    - "visible once you join" notices blocked everything;
    - sound campaigns used up the nightly check budget.
  - It also found that a campaign registered from its Whop link wasn't recognised under its contentrewards.com URL
    (same UUID); fixed.
  - **Decided (Carson, 2026-11-28):** BrettLiftsXP ($2/1K TikTok, 77 % left) was skipped only because its page
    gives no Twitch login and points to a "Requirement Doc". Both are details shown after joining. Such rules now pass
    through to the join (see "Rules checked after joining" below).
- **Boeshi source 2: 8 moments, 7 of them overlap real viewer clips.** Full report:
  [finder-v3-source2-dryrun.md](finder-v3-source2-dryrun.md).
  - Run 4 ran on the Tier 1 key: 55 candidates (40 from 97 viewer clips, 15 from the skim), all judged by
    `gemini-3.8-flash`, with no overloads.
  - Drops: skip rules 32, below min score 8, window 2, watch_timeout 1.
  - Top two: a turkey flies into the ambulance (1:47:19) and a tiger killed at 1 HP (4:16:49).
  - $0.80 (skim $0.32, watch $0.48). 104 min: download 11, skim 53, watch 39.
  - Run 3 failed on a Free Tier key: 429 "20 requests per day on Free Tier". Fixed by billing, and by the stop below.
  - In this run, one candidate took 456 s against the 6-min limit: the limit didn't cover the window cut, and the
    HTTP timeout restarts with every chunk received. Both limits are now strict wall-clock limits (below).

### Strict wall-clock limits

- Each Gemini call runs on a worker thread, and we stop waiting at its limit: 120 s, or the candidate's
  deadline if that comes first.
- The SDK's timeout restarts with every chunk received, so it can't end a call on time by itself.
- A reply that arrives after we stopped waiting is still recorded as cost, and its estimate stays counted by the
  caps until then. An upload that finishes late is deleted.
- The window cut gets what is left of the candidate's 6 minutes. `run_watched(timeout_s=...)` kills ffmpeg at
  that point, and the candidate is dropped as `watch_timeout`.
- Every candidate's deadline is capped at the stage's end, so the 60-min watch stage is strict too.
- The skim's proxy encodes keep the stall watchdog and the stage ceiling; only their Gemini calls are timed.
- Tests: `tests/rank/crowd/test_wallclock.py`.

### Free Tier stop

A Gemini error that names the Free Tier stops all Gemini work until the next night (flag `gemini_free_tier`,
dated by the operator-tz night). The operator gets one `gemini_free_tier` alert. Later sources that night cut
nothing and send nothing. COMPLIANCE #17 notes it. Tests: `tests/rank/crowd/test_free_tier.py`.

### Gemini overload handling (after run 2 hung for 30 h)

- Run 2 hung in the SDK's own retry, which slept for the server's Retry-After uncapped
  (`_gaos/utils/retries.py`). SDK retries are now off (`HttpRetryOptions(attempts=1)`).
- Our retries only: at most 3 attempts per call; backoff capped at 10 s; a Retry-After over 60 s ends the call.
  Each call has a hard 120 s limit, waits included, and each candidate has 6 min. tenacity is replaced by a
  manual loop in `GeminiClient`, because tenacity can't bound waits by a deadline or read Retry-After.
- Watch runs 4 candidates in parallel (`gemini.watch_parallel`). The VOD cap counts in-flight estimates.
- Watch stage limit is 60 min (`gemini.watch_stage_limit_s`). Candidates not watched in time are dropped as
  `watch_timeout`, logged, and the run finishes with what it has.
- Fallback judge: after 2 overloaded replies, or a timed-out call, the candidate gets one try on
  `gemini-3.6-flash`. It is stable, takes video input and costs $0.75/$3.75 per M, the same as 3.8 Flash
  (verified 2026-11-30 on aistudio.google.com/docs/models and /pricing, and with models.list on the key). It is
  used only when priced. Config refuses a Flash-Lite judge or fallback. The stored gemini record names the model
  that judged each candidate.
- Run 3 confirmed it: a 429 asking for 53,600 s was refused at once, and no call or candidate passed its limit.
- No schema change: the new fields go in the existing `MomentScore.gemini` dict.
- PR #18 came in with a merge commit (deb494d), not a rebase: the repo's guard hook blocks force-push.
  `tests/test_no_campaign_hardcoding.py` passes.

## Before turning it on (your steps)

1. `.env`: add `GEMINI_API_KEY` from a project **with billing** (done 2026-11-30, Tier 1), plus
   `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET`, which go-live detection, viewer clips and VOD lookup all need.
2. `config/clipforge.yaml` (git-ignored, not edited): copy from `config/clipforge.example.yaml`:
   - `monthly_api_cap_usd: 50` and `per_source_cap_usd: 3.00`;
   - the two Gemini price lines;
   - youtube in `gaming-1.platforms` (connected 2026-11-30) and `youtube.category_id: "20"` (Gaming);
   - `account_sets.gaming-1.facts` (tier-1 %, engagement %, followers: until set, audience rules are unclear);
   - the `discovery`, `crweb`, `chat`, `gemini` sections.
3. After deploying, reload every campaign file so the DB gets the new fields (Boeshi's youtube platform, rules):
   `docker compose exec worker cf campaign add --from-json campaigns/<file>.json` for `boeshi-gta6.json`,
   `dylan-page-gta6.json` and `asianjeff-gta6.json`. It upserts by slug and registers only the listed source URLs.
4. `make cr-login`, open http://localhost:6080/vnc.html, log in by hand, and close the window.
5. `cf cr inspect <a campaign URL>` and check `config/crweb_selectors.yaml` with me. Then set `verified: true` and
   `crweb.enabled: true`. Until then every join is a Telegram button and every submission is manual.
6. Keep the Mac awake while streamers are live (the recorder can't record through sleep; gaps are marked).

## Tests

- 1720 passed, 19 skipped (`make lint test`).
- `mypy --strict` is clean on schemas/compliance.
- 105 tests passed inside the branch image, including the real-ffmpeg window cut and skim proxy.
- Headless Chromium launches in the image as the `clipforge` user.

New suites:
- `tests/discover` (synthetic pages, verdicts, dry/live runs, campaign JSON, regressions from the real run);
- `tests/crweb` (fake Playwright: stop rules, halt and no retry, pace, single session, join, submit, Whop never
  touched);
- `tests/chat` (IRC parsing, PING/PONG, reconnect + rejoin, gaps, refused login, never PRIVMSG, VOD link through
  invariant 1);
- `tests/rank/crowd` (spikes, clip matching, crowd merge, Gemini request shape, caps, cut rules, finder end to
  end);
- `tests/track/test_gaps_report.py`;
- pipeline rotation / paused / no-new-footage / never re-rank;
- `tests/compliance` invariants 13-17.

## Compliance review

The compliance-reviewer subagent found 6 blocking issues. Five are fixed, with tests:

- **B1:** auto-submit only runs in live publish mode; private test posts are never submitted.
- **B2:** any browser error halts like a stop, and a failed join is recorded and never retried.
- **B3:** the recency rule checks the VOD's recorded time (new `sources.recorded_at`) in QA and before publishing,
  and the pre-publish gate now has dispatcher tests (length, overlay manifest, old footage, unknown recording
  time, recent footage still posts).
  The recording time is stored from the yt-dlp timestamp, a proposal's Add and the chat link, each with a test. A
  second review pass confirmed all five fixes and found no new blocking problems.
  **Behaviour change:** new Boeshi sources now carry their VOD time, so a Boeshi clip whose VOD is more than 7
  days old when it is QA'd or published is refused (the brief's recent-VODs rule). Before, it was only checked
  when the VOD was proposed.
- **B4:** discovery's HTTP client refuses redirects off contentrewards.com.
- **B5:** a discovered campaign with the same title as an existing one gets its own slug.

The sixth (**B6**) is your explicit approval of the relaxed CLAUDE.md rule and the $50 cap: see "Needs your
approval" above.

Should-fixes done:
- verdicts never guess a recency or length;
- a policy rule's quote must read like that policy;
- no line breaks or bad logins reach IRC;
- the Gemini caps can only be lowered in config;
- `cf cr login` takes the profile lock;
- the pre-publish check matches tags like QA;
- chat logs are deleted 30 days after the stream (`chat.keep_days`).

Not done: S5 (checking the element type before filling; the selector check and the page-level password stop remain),
S7 (blocking third-party requests in the browser).

## Rules checked after joining (follow-up, 2026-11-28)

- A rule that is unclear **only** because its details show after joining no longer blocks the join. That
  covers a missing channel login, "see the requirement doc", and requirements hidden until joining.
- Two things mark a rule this way. The model sets the new `after_join` flag (`rules_extract` v3), and code
  defers on its own for a missing Twitch login and for requirement-doc/hidden-requirement wording.
- These are never deferred:
  - unsupported rules (they still block);
  - quotes not on the page;
  - quotes that don't fit their capability;
  - missing account facts;
  - other ambiguous rules.
- The full brief is checked again after joining. Anything still unsupported or unclear registers the campaign
  **PAUSED**: nothing is clipped, and you get an alert.
- `rule_gaps` logs each deferred rule at the join (stage `deferred`). After the post-join check it logs the
  outcome per rule (stage `join_outcome`, verdict `resolved` or `paused`).
- `cf report gaps` and the Sunday report list these joins in their own section. They don't count as money
  blocked; a paused outcome's blocking rules count under `post_join` as before.
- The Telegram Join message says how many details are checked after joining.

## Publish mode per post (follow-up, 2026-11-28)

- Each post records the publish mode it was made in: `posts.publish_mode`, set once when the dispatcher makes
  it.
- Auto-submit only submits posts made in live mode, whatever the mode is now. Posts made in dry-run or
  private mode, and posts made before this migration (NULL), are never auto-submitted.
- The Submit-now message says "Auto-submit is on" only for such posts.
- This removes the earlier limit about switching modes inside a post's 30-minute window.

## Known limits

- A discovered campaign with supplied (Drive/Dropbox) footage and a recency rule has no recording time, so its
  clips fail QA (fails closed).

- Join and submit selectors are unverified (see above).
- Skim-only moments score at most 60 under the 0.4/0.6 blend until it is re-fitted.
- A TikTok link that arrives late can push a post past the 30-min window; that case falls back to the manual alert.
- A required overlay or sound is not supported yet (each logged as a gap).
- The image grows by about 500 MB (Chromium, noVNC).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
