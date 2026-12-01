"""finder-v3: crowd-first, video-first moment finding (profile `finder: crowd_video`).

Where to look comes from the audience: Twitch viewer clips of the VOD (`clips.py`) and chat spikes from our own
read-only chat recording (`spikes.py`), merged into crowd candidates (`crowd.py`), plus a low-resolution Gemini skim
of the whole VOD for quiet visual moments the audience missed (`skim.py`). Gemini then watches every candidate with
video and audio (`watch.py`) and decides whether it works and where to cut (`window.py`). The transcript only feeds
captions, hooks and evidence: it never finds or gates a moment. Entry point: `finder.find_moments`.
"""
