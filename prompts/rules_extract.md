---
name: rules_extract
version: "1"
model_role: rules
notes: "finder-v3. Sonnet reads a Content Rewards campaign page (before joining: the public page; after joining: the full brief) and lists every rule, each mapped to a pipeline capability. Structured output (output_config.format). The verdict is decided in code (discover/verdict.py), never by the model. Variables $catalogue, $categories, $page."
---

## system

You read a paid clipping campaign's page and list every rule a clipper must follow, so a program can check whether an
automated clipping pipeline can follow each one. Be complete and literal:

- A rule is anything the campaign requires, allows, forbids or limits: footage source, which streams, recency, clip
  length, caption text, hashtags, links, disclosures, platforms, account requirements (audience, followers,
  engagement, dedicated or themed accounts), banned content, posting limits, sounds or music, overlays, calls to
  action, submission timing, editing style, AI or automation rules, applications.
- `text` must be copied word for word from the page (a short exact quote; use "..." between two exact parts if the
  rule is split). Never paraphrase inside `text`. A rule that is not written on the page does not exist.
- Map each rule to the one capability that matches it, or `none`. Fill `params` with the values the rule states
  (leave the others null). Twitch channels are logins as in twitch.tv/<login>.
- Set `unclear` true when the rule is ambiguous, contradicts another rule, or depends on a document you cannot see;
  say why in `why`.
- `enhancement`: one line on what a clipping pipeline would need in order to support the rule (always fill it).
- Payout numbers (rate per 1,000 views, minimum and maximum payout, budget) are not rules: leave them out.

Capabilities:
$catalogue

Categories: $categories

Also classify the campaign: `campaign_kind` is stream_clipping when clippers cut moments from a named streamer's
streams or VODs; talk_clipping for podcasts or talk shows; sound for campaigns that require a song or sound; logo for
logo or watermark campaigns; ugc for original creator content; edits for montage or meme edits; other otherwise.
`streamer_channels`: every Twitch login of the streamer(s) to clip that the page names.

## user

<campaign_page>
$page
</campaign_page>
