# Gemini video, Twitch chat and clips, Content Rewards pages: what was verified (finder-v3, 2026-11-27/28)

Everything the finder-v3 code relies on, where it was read, and what was not documented. Re-check before changing
models, prices or field names.

## Gemini (Google AI Studio docs + the installed SDK)

Docs: `https://ai.google.dev/gemini-api/docs/*` redirects to `https://aistudio.google.com/docs/*` (read 2026-11-27).
SDK: `google-genai` 3.6.1, checked against its own type definitions (`google/genai/_gaos/types/interactions/*`).

- API: the Interactions API, `client.interactions.create(model=, input=[...], response_format=, generation_config=,
  system_instruction=, store=)`. Result: `interaction.status` (`completed`, `incomplete`, `failed`, `budget_exceeded`,
  ...), `interaction.output_text`, `interaction.usage.total_input_tokens` / `total_output_tokens` /
  `total_thought_tokens`.
- Video input item (`VideoContentParam`): `type: "video"`, `data` (base64) or `uri` (Files API), `mime_type`,
  `processing` (`{"type": "static", "fps": .., "start_offset": "10.5s", "end_offset": ..}` or `"agentic"`),
  `resolution` (`low` | `medium` | `high` | `ultra_high`).
- Structured output: `response_format={"type": "text", "mime_type": "application/json", "schema": {...}}`. The schema
  is a JSON Schema subset: `minLength`/`maxLength`/`minProperties`/`maxProperties`/`uniqueItems` are ignored (checked
  in our code), `minItems`/`maxItems`, `enum`, `required`, `additionalProperties` are enforced.
- Thinking: `generation_config.thinking_level` (`minimal` | `low` | `medium` | `high` | `xhigh`; `minimal` is not
  supported on `gemini-3.8-flash`). Thinking tokens bill at the output price. `temperature` exists but is never sent.
- Tokens: video 70 tokens per frame at `low`/`medium` (identical for video), 280 at `high`; audio 25 tokens per
  second; default 1 fps (`processing.fps` in (0, 24]). The tokens page also says ~100 tokens/s at default and
  "263 tokens per second": conflicting figures, so the dry run confirms with `count_tokens` (report below).
- Files API: 2 GB per file, files deleted after 48 h; inline data under ~20 MB per request (the table says <100 MB;
  the inline section says 20 MB: we keep `inline_max_mb: 18`).
- Models used: `gemini-3.8-flash` (judge) and `gemini-3.5-flash-lite` (skim). Prices (Standard, paid, per 1M
  tokens): 3.8 Flash input $0.75, output $3.75 until 2026-12-31, then $1.50 / $7.50 from 2027-01-01; 3.5 Flash-Lite
  $0.30 / $2.50 (input covers text, image, video and audio).
- Free tier: prompts are used to improve Google's products. Licensed campaign footage must only go through a key on a
  paid (billing-enabled) project; `store=False` on every request.

## Twitch

- IRC (https://dev.twitch.tv/docs/chat/irc, https://dev.twitch.tv/docs/chat): `irc.chat.twitch.tv:6697` TLS;
  `CAP REQ :twitch.tv/tags twitch.tv/commands`; PRIVMSG tags `tmi-sent-ts` (UNIX ms), `user-id`, `display-name`,
  `id`, `emotes`; `PING :tmi.twitch.tv` must get a `PONG`; `RECONNECT` = reconnect and rejoin; JOIN limit 20 per
  10 s (normal user), 100 concurrent channels. Twitch recommends EventSub over IRC (no deprecation date stated).
  **Not documented:** the anonymous `justinfan<digits>` login. The docs describe a user token with `chat:read`. We
  use the anonymous read-only login (operator decision 2026-11-27); a refused login stops the recorder with an alert.
- Get Clips (https://dev.twitch.tv/docs/api/reference/clips): `broadcaster_id`, `started_at`/`ended_at` (RFC3339,
  truncated to the minute), `first` <= 100, `after` cursor, about 1,000 results at most, sorted by views.
  `video_id` is `""` when the video is not available; `vod_offset` is null when the video is not available or not
  created yet (a few minutes after a live clip).
- Get Videos: `stream_id` of an archive VOD is the Get Streams `id` of the stream it came from; `duration` like
  `1h0m5s`. Not stated whether Get Videos lists the archive while the stream is live (the downloader refuses a live
  VOD anyway).
- EventSub `stream.online`/`stream.offline`: webhook transport needs an app token and an inbound HTTPS endpoint;
  WebSocket needs a user token. We poll Get Streams every 60 s instead (no inbound ports).

## Content Rewards

- Creator Terms (https://contentrewards.com/terms, last updated 2026-11-17): §7.12 submit within 30 minutes of
  publishing; §7.11 one campaign per post; §13.3 one account per creator; §12.2/§13.2 no bought or generated
  engagement. No clause on automated access, joining or submitting. Campaigns joined on the Whop-hosted experience
  stay under the prior Clippers Terms (not published; available from legal@contentrewards.com).
- Whop Terms (https://whop.com/tos/, last updated 2026-10-09) §5 bans "accessing or monitoring any material or
  information from the Service using any automated means": nothing is automated on whop.com.
- robots.txt: `Allow: /`, `Disallow: /api/` (and a few account pages); `/c/discover` and `/c/campaigns/` allowed.
- Pages are server-rendered Next.js with the data in the flight payload. Directory card fields: `id`, `title`,
  `brand`, `category`, `description`, `platforms`, `payoutSortRaw` (rate per 1K), `budgetSpentRaw`, `budgetTotalRaw`,
  `availableBudgetRaw`, `creatorCountRaw`, `requiresApplication`, `type` (`cpm`). Campaign page: `payouts` per
  platform (`rateCents`, `minPayoutCents`, `maxPayoutCents`), `status` (`active`), `metrics`
  (`budgetSpentCents`, `creatorCount`), `configuration.content.contentTypes` (`clipping`), `briefCounts`
  (`creatorRequirements`, `references`, `contentRules`: shown only after joining).
- Logged-in pages (joined campaign, submit form, submissions list) were not seen: the selectors in
  `config/crweb_selectors.yaml` are marked unverified and automation stays off until `cf cr inspect` was checked.
