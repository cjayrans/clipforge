# finder-v3 dry run, Boeshi source 2

Run 4 ran 2026-11-30 from 16:05 to 17:51 ET on fe4fc22: a one-off container on `clipforge:finder-v3`, a copy of
the live DB, `caffeinate`, and the Gemini key now on Tier 1. **8 moments picked** (55 candidates watched).
**7 of the 8 overlap a real viewer clip.** All judged by `gemini-3.8-flash`: no overloads, no fallback.
Cost $0.80, 104 min.

## What to read from it

- Only 8 candidates passed the gates, not 10. Skip rules rejected 32 of 55. The rejecting rules are `cutscene`,
  `story_reveal`, `media_alone` and `no_event`. This report didn't record which flag fired; the dry-run script now
  lists drops per rule for the next run.
- All 8 picks came from viewer clips. None of the 15 skim proposals made the top 8.
- The two clear winners: #1 is a turkey flying into the ambulance (296-view viewer clip), #2 is killing a tiger
  at 1 HP (70 views). Both score 83–84; the rest are 47–59.
- #8 is flagged `sexual` (strip club). Review would show it with the flag.
- Limits:
  - 1 candidate dropped as `watch_timeout`: its call timed out (`APITimeoutError`) and the candidate limit was
    reached before the fallback.
  - One candidate took 456 s, over the 360 s candidate limit. The limit bounds the Gemini calls, but not the
    ffmpeg cut before them. The SDK's HTTP timeout is per read, not a total wall-clock limit.
  - The stage still ended at 38.9 of its 60 min. Making both limits strictly wall-clock is a follow-up.

## Run 3 (earlier today): Free Tier key

Run 3 on a2d73c1 dropped all 52 candidates:

- `gemini-3.8-flash` answered 429 `limit: 20 requests per day on Free Tier`.
- The fallback `gemini-3.6-flash` answered 503 `high demand`.
- A 429 asking for ~53,600 s was refused at once, so the overload fixes held.

Free Tier inputs may be used to improve Google's products. Runs 1–3 sent 240p skim proxies and moment windows of
this VOD on that key. Since fe4fc22, a reply that names the Free Tier stops all Gemini work for the night and
alerts once. Run 3's ledger estimate was $0.32 (skim). Google charged $0.

## Generated report (run 4)


Campaign: Boeshi GTA 6 Clipping (ClipLaunch). Source: https://www.twitch.tv/videos/2939185858 (4.77 h). Dry run on a copy of the live database: no candidates, clips or posts were written; only the cost rows were mirrored to the live ledger.

Crowd: 97 viewer clips of this VOD, no chat log. 55 candidates (15 from the skim), 55 watched by Gemini, 8 picked. Dropped: {'skip_rules': 32, 'window': 2, 'watch_timeout': 1, 'min_score': 8}.

## Top 10

Scores: final = 0.4 crowd + 0.6 watched (0-100); rubric hook arc arousal sendability clarity density (0-10).

| # | window | final | crowd | watched | archetype | rubric | found by | viewer clip | judged by | what happens | crowd evidence | Gemini verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 1:47:19-1:47:36 (16s) | 84 | 100 | 74 | npc_absurd | 8 7 7 7 8 8 | crowd_clips | yes (296 views, 6s overlap) | gemini-3.8-flash | While pouring gas around an ambulance, a wild turkey suddenly flies into the vehicle and dies, leaving Boeshi completely bewildered. | viewer clip 296 views "Streaming GTA 6 (gone right)" (+4 more) | stranger gets it; trigger: Boeshi carefully pours gas around an amb / payoff: He questions why birds in the game are suicidal be; An unexpected wildlife collision provides an immediate funny hook paired with a genuinely baffled reaction that needs ze |
| 2 | 4:16:49-4:17:03 (14s) | 83 | 83 | 83 | chaos | 9 9 8 7 8 9 | crowd_clips | yes (70 views, 14s overlap) | gemini-3.8-flash | While being mauled by a tiger at 1 HP, the streamer desperately fights back, shoots it dead, and celebrates surviving on a sliver of health. | viewer clip 70 views "Streaming GTA 6 (gone right)" (+2 more) | stranger gets it; trigger: The streamer is pinned down by a tiger a / payoff: The tiger falls dead as he shouts 'I did it! 1 HP ; An intense, high-energy gaming clutch where the streamer miraculously survives a tiger mauling at 1 HP and delivers an a |
| 3 | 0:05:26-0:06:07 (40s) | 59 | 58 | 60 | chat_interplay | 6 6 6 5 8 6 | crowd_clips | yes (26 views, 15s overlap) | gemini-3.8-flash | The streamer notices his viewer count has reached 97 and has an emotional, grateful reaction celebrating his channel's growth. | viewer clip 26 views "Streaming GTA 6 (gone right)" | stranger gets it; trigger: The streamer prepares to start gaming an / payoff: He reflects on struggling to get 10 viewers and jo; It captures a genuinely wholesome and relatable milestone moment of a streamer celebrating their growth, though it lacks |
| 4 | 0:14:56-0:15:20 (24s) | 54 | 73 | 41 | npc_absurd | 5 4 3 3 7 4 | crowd_clips | no | gemini-3.8-flash | The streamer inspects and praises a street cat in-game, which simply ignores him and walks away, leading him to reflect on real-life cats. | viewer clip 44 views "cat" (+2 more) | stranger gets it; trigger: The player walks up to a stray ginger ta / payoff: He chuckles sadly while reading chat agreeing that; While mildly amusing that the cat ignores him, the pacing is very slow and lacks a punchy payoff to perform well on shor |
| 5 | 0:35:28-0:35:50 (22s) | 53 | 52 | 54 | chaos | 6 5 6 4 7 5 | crowd_clips | yes (18 views, 20s overlap) | gemini-3.8-flash | While driving in GTA, the streamer spins out onto a main road and barely misses oncoming semi-trucks. | viewer clip 18 views "Boeshi" | stranger gets it; trigger: The streamer turns sharply onto the high / payoff: He regains control and recovers onto the road safe; While it features a fun near-miss traffic scare and energetic streamer reaction, it is relatively standard gameplay with |
| 6 | 0:49:04-0:49:28 (23s) | 50 | 45 | 54 | chat_interplay | 6 5 6 4 7 5 | crowd_clips | yes (1 views, 8s overlap) | gemini-3.8-flash | The streamer reads a bizarre viewer chat comment about farting in the shower, agrees with it, and immediately receives a 50 dollar donation. | viewer clip 8 views "Farting in the Shower" (+2 more) | stranger gets it; trigger: The streamer is walking around in-game a / payoff: He celebrates the dono while reflecting on the abs; The bizarre relatable observation combined with an instant $50 tip creates a mildly funny chat interplay moment, though  |
| 7 | 1:30:29-1:30:54 (24s) | 50 | 30 | 63 | blunder | 7 6 6 5 8 7 | crowd_clips | yes (1 views, 6s overlap) | gemini-3.8-flash | While fighting an NPC, Boeshi gets unexpectedly tackled and busted by a police officer, prompting a confused outburst. | viewer clip 3 views "Boeshi house blew up" (+2 more) | stranger gets it; trigger: Boeshi gets into a fist fight with an NP / payoff: The screen fades to black with 'Busted' displaying; The sudden tackle by the cop out of nowhere creates an instant, humorous shock value that immediately makes sense to any |
| 8 | 0:29:08-0:29:28 (20s) | 47 | 31 | 57 | bit | 6 5 6 5 7 6 | crowd_clips | yes (4 views, 2s overlap) | gemini-3.8-flash | While walking through a strip club in GTA, the streamer repeatedly points the camera straight at the ground to avoid looking at women for re | viewer clip 4 views "haram mode" (+1 more) | stranger gets it; trigger: Streamer enters a strip club area during / payoff: He tells viewers to 'lower your gaze' as he stares; The 'lowering the gaze' bit in a virtual strip club is instantly recognizable and humorous, though somewhat niche in bro; flags sexual |

**Viewer clips:** 7 of the top 8 overlap a real viewer clip of this VOD (8 were found from one; 97 viewer clips in all).

## Watch stage: models, timeouts, drops

- Candidates: 55; watched (an answer or a drop): 55.
- Judged by: gemini-3.8-flash 54.
- Fallbacks: 0 (none).
- Gemini attempts 55: 0 overloaded (503) replies, 1 client timeouts.
- Time per candidate: median 150s, max 456s.
- Drops: skip_rules 32, min_score 8, window 2, watch_timeout 1.
  - 1 x watch_timeout: timeout: candidate limit reached before the fallback (Gemini call failed after 1 attempt(s): timeout: APITimeoutError)

## Cost and time per stage

| stage | wall time | cost |
|---|---|---|
| download | 11.3 min | |
| viewer clips (Helix) | 0.0 min | |
| finder: crowd | 0.0 min | |
| finder: skim | 53.1 min | |
| finder: watch | 38.9 min | |
| gemini skim (gemini-3.5-flash-lite) | | $0.320 |
| gemini watch (gemini-3.8-flash) | | $0.481 |
| total | 104.0 min | $0.800 |

Token check: window 86s: count_tokens 8,848 vs estimate 8,182 (0.92x).
Cost rows mirrored to the live ledger: 138.

## Notes

- no chat recording exists for this VOD (recorded before the chat recorder): crowd = viewer clips only
