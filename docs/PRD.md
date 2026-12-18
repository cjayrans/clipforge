# PRD — clipforge v1

## 1. Problem

Carson clips paid campaigns (Content Rewards first, Vyro later) with about 7 hours a week: Monday–Friday 8–9pm ET and
one hour each weekend day. Content Rewards requires every post to be submitted within **30 minutes of publishing**,
pays ~$1 per 1,000 verified views, and settles rounds ~10 days after they open. Hand editing at this rate pays below
minimum wage, so production must be automated while judgement (approval) and submission stay human.

## 2. Goals (v1)

1. Produce about **8 candidate clips per night** from campaign-supplied footage, ready by 8pm ET.
2. Let Carson approve ~3 clips in under 10 minutes from his phone.
3. Publish each approved clip to the platforms its campaign allows (TikTok and Instagram Reels first; YouTube Shorts
   and X optional) at fixed evening slots,
   **only on evenings he has armed**, and alert him with each live URL and its submission deadline.
4. Record submissions, brand decisions, views and earnings; feed outcomes back into ranking weekly.
5. Stay within **$15/month** of API spend (LLM + transcription), enforced by a cap.
6. Enforce every rule in `docs/COMPLIANCE.md` in code.

## 3. Non-goals (v1)

- Automating anything on whop.com or Vyro (Whop's terms §5 ban automated access). finder-v3 (2026-11-27, approved
  by Carson) automates Content Rewards' own site only: the public directory, joining, the full brief, submitting
  post URLs and reading rejection reasons (F20-F23), paced and stopped on any CAPTCHA or login prompt. The
  current Content Rewards Creator Terms (17 Nov 2026) have no clause on automated access.
- Automatic approval or publishing outside the armed evening slots (approval stays human, invariant 5).
- Any engagement automation (likes, follows, comments, DMs).
- Visual highlight detection for silent gameplay (v1 ranks from the transcript, so it needs narrated or commentary
  footage), multi-speaker active-speaker tracking, music, AI voices or faces.
- Multi-user support, a web UI, cloud hosting.

## 4. User flows

### 4.1 Sunday: add a campaign (operator, ~30 min)
1. Carson pastes a campaign brief into Claude chat (prompt in `CLAUDE_CHAT_PROMPTS.md`) and gets a JSON registry
   entry plus a pass/fail filter check.
2. `cf campaign add --from-json campaign.json` validates against `schemas.CampaignIn` and stores it.
3. `cf source add <campaign_id> <url>` registers each footage link from the brief. Only registered URLs can be
   downloaded.

### 4.2 Nightly (automatic, 01:00 ET)
For each active, non-drained campaign with unprocessed sources: download → transcribe → rank → render the top
candidates → QA → send previews to Telegram. Stop early once `nightly_candidate_target` clips are ready.

### 4.3 Evening (2026-12-06: Carson only taps; Telegram carries only what he must see)
1. Overnight the clips are made; one morning line says how many wait for review (or why none, and how many problems
   were only logged). Carson approves/rejects each preview (Approve / Reject; New hook / Shorter / Better moment optional).
2. Around noon (`arm_message_at`) the bot checks each campaign with clips waiting still takes submissions on Content
   Rewards (`cr_preflight`, read only); a closed one (out of budget, paused, not joined) is closed here and its clips
   never post. Then the **Arm** message: "Tonight: N clips ready. Post them?" with **Post tonight** / **Skip tonight**.
   Nothing publishes until armed (invariant 6); clips approved later still get slots. The same check runs again in the
   20 minutes before the first slot.
3. Each slot (weekdays 20:10, 20:25, 20:40; weekends 20:30, 20:45) publishes one clip to every enabled platform.
4. Auto-submit (`cr_submit`) submits each live post on Content Rewards within the 30-minute window. Only when it cannot
   (failed, halted, not a contentrewards.com campaign, or no link 12 minutes after posting) Carson gets **one
   Submit-by-hand message per clip**: the campaign link, every post link (or where to copy it from), the deadline in
   Eastern time, and **Done** / **Couldn't**. One reminder 8 minutes before the deadline. Test posts (dry run,
   private) get no message.
5. 35 minutes after the last slot: one result line ("Tonight: 2 clips posted. Submitted to Content Rewards: 6 of 6.").

### 4.3a Ask Clipforge (any time)
Carson can type a question in the Clipforge Telegram chat, or reply to any bot message and ask about it. The bot
answers in a few plain lines from a guide (`prompts/assistant.md`) and a read-only snapshot of the system (tonight,
clips, campaigns, last campaign check, recent problems), in Eastern time. When he asks for something it can do (post or skip
tonight; approve, reject, new hook or shorter for a clip; mark submitted; save a post link; check for new campaigns;
join one; pause or resume a campaign he paused) it proposes it with a Confirm button, and only his tap runs it
(`review/actions.py`, the same code as the buttons). Limits: `assistant.max_questions_per_day`, `assistant.daily_cap_usd`
($3/day, Carson 2026-12-17).

Since 2026-12-17 it troubleshoots from the chat (Carson is rarely at the laptop): it knows what it sent him (the chat
log), and looks things up itself before answering (what happened overnight, each job's last run, service logs, a
clip's or stream's history, why moments were picked, a database check). When something fails overnight it looks
into it on its own and messages him what broke, what it means tonight and the fix, with Confirm when a fix action
fits: run tonight's clip-making again, or restart one part (clip-making, the chat bot, the chat recorder). A code
change still needs Claude Code; it then ends with a short "Paste this to Claude Code" brief.

### 4.4 Saturday: reconcile (operator, ~30 min)
`/reconcile` in the bot walks through open submissions: status buttons (Approved / Rejected / Pending / Paid) and an
optional earnings reply. CSV alternative: `make export-reconcile` → edit → `make import-reconcile`.

### 4.5 Weekly/monthly reports (automatic)
Saturday 08:00: digest (posts, submission rate, approvals, paid views, earnings, costs, top/bottom clips). First Sunday
of the month: monthly report incl. kill/scale rule status (day-60: <100k paid views/month → change; day-120 → stop).

## 5. Functional requirements

| ID | Requirement |
| --- | --- |
| F1 | Campaign registry with rate, min payout, per-clip cap, budget remaining, allowed platforms, required tags, disclosure text, rules notes, political flag, status (active/drained/ended). |
| F2 | Source download only for URLs registered on a campaign; Google Drive, Dropbox and direct links supported; Twitch VOD/clip links only for campaigns with `allow_stream_download`; YouTube and other hosts refused; manual `inbox/` drop folder; SHA-256 recorded; sources deleted 7 days after their clips are rendered. |
| F3 | Transcription with word timestamps; audio extracted as mono 16 kHz MP3 ~32 kbps and chunked under 24 MB with 2 s overlap; local fallback if Groq fails twice. |
| F4 | Candidate windows 20–75 s on sentence boundaries; Haiku scores up to 60 windows per source; Sonnet writes hook (≤ 8 words), YouTube title (≤ 60 chars) and per-platform captions. |
| F5 | Render 1080×1920, 30 fps, H.264 + AAC, loudness −14 LUFS, ≤ 90 s; talk footage: static crop per shot from face detection, blurred-background fit when no face or faces too far apart; game footage: the campaign `layout` (F16); word-highlight captions; hook overlay first 2.5 s; "Ad" label first 3 s; one style preset per account. |
| F6 | QA gate (ffprobe + manifest): duration 10–90 s, resolution, audio present, disclosure present, caption rules, campaign active and platform allowed. Failures never reach review. |
| F7 | Telegram bot restricted to `TELEGRAM_OWNER_CHAT_ID`; approval, arming, submission marking, reconcile; commands `/status`, `/queue`, `/skip`, `/reconcile`, `/costs`. |
| F8 | Publisher calls Upload-Post at slot time with the per-platform flags in ARCHITECTURE.md §6; polls for post URLs; idempotent via `request_id` = post id. |
| F9 | `PUBLISH_MODE`: `dry_run` (no API call, fake URLs), `private` (TikTok `SELF_ONLY`, YouTube `private`, Instagram skipped), `live`. Default `dry_run`. |
| F10 | Cost ledger for every Anthropic/Groq call; pipeline pauses at `monthly_api_cap_usd`; `cf resume` clears the pause. |
| F11 | YouTube view snapshots daily via Data API `videos.list` (statistics) when `YOUTUBE_API_KEY` is set. |
| F12 | Weekly learning job: label clips by outcome, store top-5/bottom-5 examples with hooks as few-shots for the ranking prompt; prompts are versioned and the version is stored on each candidate. |
| F13 | Nightly SQLite backup (`.backup`), keep 14. |
| F14 | Health: heartbeat file every minute; bot alert if the worker heartbeat is older than 10 min during 19:30–21:00. |
| F15 | Per-platform economics: store `cpm_by_platform`, `min_payout_by_platform`, `unpaid_viewer_countries`, `participants` and `budget_total_usd` on a campaign; the QA gate rejects a post to a platform the campaign doesn't allow. |
| F16 | Game footage (`content_kind == "game"`), campaign `layout` (default `auto`): **stacked** (the streamer's facecam, decided per clip from its own frames or set as `facecam_box`, on top 1080×640; a gameplay crop below 1080×1280) when a face is in the facecam for the clip; a full-screen camera shot of the streamer gets a 9:16 crop that follows the face (also for `stacked` campaigns, 2026-12-18); else **crop** (full-height 9:16 gameplay crop); else **fit** (blurred-background fit). The gameplay crop is AutoFlip-style: stationary centre by default, stationary off-centre when the action holds still there, tracking (max 15 % of the width per second, smoothed) only when concentrated motion leaves the centre; a crop-layout shot whose action splits across the frame gets the fit. Each clip records its layout, why others were skipped and the render time; the review preview shows the layout. |
| F18 | Campaign-specific behaviour is data, not code: a campaign JSON may add an overlay image shown on every clip (placed clear of the "Ad" label, captions, hook and platform UI), required caption text appended at the end of every caption, a copy style note for the hook/caption prompt, the Twitch channels its VODs may come from, and a cap on how many minutes of a stream are downloaded. Adding a campaign is one JSON file plus its assets in `campaigns/assets/<slug>/`. |
| F19 | "New hook" never shows a hook the clip already had: every previous hook is sent to the copy model as an avoid-list, a repeat is retried once, and a second repeat keeps the current version. |
| F20 | finder-v3 discovery: every 2 hours (+ up to 15 min jitter; Carson 2026-12-06) read of every page of the public Content Rewards discover directory for the niche (2026-12-08: also a Twitch streamer campaign that never names the game when the streamer plays it, checked on Twitch; such campaigns are clipped only where the game was live); screen per-view campaigns accepting clips with a rate of at least `discovery.min_rate_per_1k` ($0.75) on a platform we post to and at least `discovery.min_budget_left_usd` ($500) left; read every visible rule (no count limit; Sonnet spend capped at `discovery.rules_cap_usd_per_day`, $2) (Sonnet, verbatim quotes) and decide each verdict in code (supported / unsupported / unclear) from a capability catalogue and the operator's account facts. `cf discover run --dry-run` lists matches, verdicts and what would be joined. |
| F21 | Joining: only when every visible rule is supported, except rules unclear only because their details show after joining (no channel login, a requirement doc, hidden requirements), which are deferred to the post-join check; unsupported rules always block. contentrewards.com campaigns are joined by the paced browser (no count limit, a random 3-8 minutes between joins, stop on CAPTCHA/login/unexpected page and alert); the full brief is re-checked after joining and the campaign JSON generated (`data/campaigns/<slug>.json`); a newly revealed unsupported or unclear rule registers the campaign PAUSED and alerts. Whop-hosted campaigns, and all joins while automation is off, get a Telegram Join button and `/brief <id>`. |
| F22 | Auto-submit: each live post (made in live mode, `posts.publish_mode`) of a contentrewards.com campaign is submitted by the browser within the 30-minute window (one attempt; a failure alerts SUBMIT BY HAND at once). |
| F23 | Rule-gap log (`rule_gaps`): every unsupported/unclear rule (pre-join, post-join) and Content Rewards rejection reasons; `cf report gaps [--since 7d]` by category sorted by money blocked; Sunday 09:00 ET Telegram digest (top 5) and `docs/reports/rule-gaps-YYYY-MM-DD.md`. |
| F24 | Chat recording (`cf chat`): read-only anonymous Twitch IRC for the streamers of active campaigns; go-live from Helix Get Streams; gzip JSONL per stream with gaps; an ended stream's VOD is linked and, for `auto_register_vods` campaigns, registered and processed that night. |
| F25 | Moment finding v3 (profile `finder: crowd_video`): viewer clips (Get Clips matched on `video_id`, `vod_offset`) and chat spikes say where to look, a low-res Gemini skim adds quiet visual moments, Gemini watches each candidate (video + audio, 30 s either side) and decides the cut (trigger first, payoff + 1.5 s, max 45 s); final score = 0.4 crowd + 0.6 watched (profile). The transcript only feeds captions, hooks and evidence. Gemini capped at $2 per VOD and $4 per night. |
| F26 | Pipeline: a source is processed once; a night without new footage sends one line "No new footage tonight" and makes no paid call; each night prefers a different campaign than the night before; a campaign rule check runs before Telegram approval and again before posting. |
| F27 | "Better moment" (review button, Carson 2026-12-16): the clip's moment is weak, so reject it (reason boring, with the stamp of the preview watched) and render a different moment of the same VOD: the best stored candidate that shares no footage with any clip already rendered from that VOD (any state); if none is left, search the VOD again with every shown window excluded (per-VOD and Gemini caps apply). The new clip needs its own approval. "New hook" keeps the moment and only changes the text on screen. A failure is sent in plain words and the old clip stays rejected. |
| F17 | Sources may be a folder link (Google Drive or Dropbox): list the files, register each as a source of that campaign, hash each. No-speech guard: if a transcript has fewer than 20 words per minute, mark the source FAILED with reason `no_speech` and tell the operator instead of ranking it. |

## 6. Non-functional

- Runs unattended on `docker compose` with `restart: unless-stopped`; survives reboots.
- All secrets from env; nothing secret in logs (redaction filter).
- Unit-test coverage ≥ 80% on `rank/`, `render/` pure functions, `compliance.py`, `publish/` payload building.
- A full nightly run for 2 one-hour sources finishes in under 3 hours on the Mac (benchmark in Phase 3).

## 7. Acceptance criteria for v1

1. `make test lint` green in CI (GitHub Actions, Ubuntu).
2. End-to-end test with mocked Groq/Anthropic/Upload-Post/Telegram: one source → candidates → render → QA → approve →
   arm → publish (dry_run) → submit-now message → submitted → reconcile.
3. Every invariant in COMPLIANCE.md has a passing test in `tests/compliance/`.
4. Private-mode run on one real campaign source: clips appear privately on TikTok (Instagram is skipped in private mode), URLs arrive in
   Telegram, crop and captions look right to Carson.
