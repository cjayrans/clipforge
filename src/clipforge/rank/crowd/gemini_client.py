"""The one Gemini client (google-genai, Interactions API). Timeouts, bounded retries, spend guard, cost rows.

Verified on 2026-11-28 against google-genai 3.6.1 (installed SDK types) and https://aistudio.google.com/docs
(video-understanding, media-resolution, structured-output, thinking, tokens, pricing):
- `client.interactions.create(model=, input=[...], response_format={"type": "text", "mime_type":
  "application/json", "schema": ...}, generation_config={"thinking_level": ..., "max_output_tokens": ...},
  store=False)`; `interaction.output_text`, `interaction.status` ("completed", "incomplete", "failed", ...),
  `interaction.usage.total_input_tokens` / `total_output_tokens` / `total_thought_tokens`.
- A video input item: `{"type": "video", "data": <base64> | "uri": <Files API uri>, "mime_type": "video/mp4",
  "processing": {"type": "static", "fps": <0-24]}, "resolution": "low" | "medium" | "high"}`.
- Tokens: 70 per video frame at low/medium, 280 at high; 25 audio tokens per second. Thinking tokens bill as output.
- `temperature` is never sent. `store=False`: the request is not kept for later retrieval (licensed footage).
Before every call the cost is estimated from those rates and checked against the Gemini caps (`costs.gemini_guard`,
COMPLIANCE #17); afterwards the real usage is recorded. `count_tokens` confirms the estimate (run once per VOD).
"""

from __future__ import annotations

import base64
import functools
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential

from clipforge import costs
from clipforge.config import AppConfig, Settings
from clipforge.db import session_scope
from clipforge.ingest import watchdog

log = logging.getLogger(__name__)

SERVICE = costs.GEMINI_SERVICE
TOKENS_PER_FRAME = {"low": 70, "medium": 70, "high": 280}
AUDIO_TOKENS_PER_S = 25
OUTPUT_ESTIMATE_TOKENS = 1500  # judged JSON plus low-level thinking; the real number is recorded afterwards
UPLOAD_POLL_S = 3.0
UPLOAD_MAX_WAIT_S = 600.0


class GeminiError(RuntimeError):
    """A Gemini call failed for good, or returned something unusable."""


@dataclass(frozen=True)
class VideoInput:
    """A short mp4: inline bytes (under ~18 MB) or a Files API upload."""

    duration_s: float
    data: bytes | None = None
    uri: str | None = None
    file_name: str | None = None
    mime_type: str = "video/mp4"

    def item(self, *, fps: float, resolution: str) -> dict[str, Any]:
        item: dict[str, Any] = {
            "type": "video",
            "mime_type": self.mime_type,
            "processing": {"type": "static", "fps": fps},
            "resolution": resolution,
        }
        if self.data is not None:
            item["data"] = base64.b64encode(self.data).decode("ascii")
        elif self.uri:
            item["uri"] = self.uri
        else:
            raise GeminiError("video input has neither data nor uri")
        return item


@dataclass(frozen=True)
class GeminiResult:
    data: dict[str, Any]
    model: str
    input_tokens: int
    output_tokens: int
    thought_tokens: int
    estimate_tokens: int
    seconds: float


def estimate_input_tokens(duration_s: float, *, fps: float, resolution: str, prompt_chars: int) -> int:
    frames = max(1.0, duration_s * fps)
    return int(frames * TOKENS_PER_FRAME[resolution] + duration_s * AUDIO_TOKENS_PER_S + prompt_chars / 3.5 + 50)


def _status(exc: BaseException) -> int | None:
    for name in ("status_code", "code"):
        value = getattr(exc, name, None)
        if isinstance(value, int):
            return value
    return None


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, (watchdog.WatchdogError, costs.SpendCapReached, costs.GeminiCapReached, GeminiError)):
        return False
    status = _status(exc)
    if status is not None:
        return status == 429 or status >= 500
    name = type(exc).__name__
    return "Timeout" in name or "Connection" in name or isinstance(exc, (TimeoutError, ConnectionError))


class GeminiClient:
    """`sdk` is a `google.genai.Client` (tests pass a fake with the same `interactions`, `files`, `models`)."""

    def __init__(
        self,
        api_key: str | None,
        *,
        ledger: sessionmaker[Session],
        app: AppConfig,
        sdk: Any | None = None,
        max_attempts: int = 3,
        backoff_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if sdk is None:
            if not api_key:
                raise GeminiError(MISSING_KEY)
            from google import genai
            from google.genai import types

            sdk = genai.Client(
                api_key=api_key, http_options=types.HttpOptions(timeout=int(app.gemini.timeout_s * 1000))
            )
        self.sdk = sdk
        self.ledger = ledger
        self.app = app
        self.max_attempts = max_attempts
        self.backoff_s = backoff_s
        self.sleep = sleep

    @classmethod
    def from_settings(cls, settings: Settings, ledger: sessionmaker[Session], **kwargs: Any) -> GeminiClient:
        key = settings.secrets.gemini_api_key
        if key is None or not key.get_secret_value():
            raise GeminiError(MISSING_KEY)
        if not settings.app.gemini_priced():
            raise GeminiError("config.prices has no input/output price for the Gemini models in config.gemini")
        return cls(key.get_secret_value(), ledger=ledger, app=settings.app, **kwargs)

    # ----------------------------------------------------------------------------------------------

    def _retrying(self) -> Retrying:
        return Retrying(
            retry=retry_if_exception(_retryable),
            stop=stop_after_attempt(self.max_attempts),
            wait=wait_exponential(multiplier=self.backoff_s, max=30),
            sleep=self.sleep,
            reraise=True,
        )

    def estimate_usd(self, model: str, input_tokens: int, output_tokens: int = OUTPUT_ESTIMATE_TOKENS) -> float:
        return costs.price_usd(self.app, model, input_tokens, "input_tokens") + costs.price_usd(
            self.app, model, output_tokens, "output_tokens"
        )

    def upload(self, path: Path, duration_s: float) -> VideoInput:
        """Files API upload (for inputs too big to send inline); waits until it is ACTIVE. Delete it after use."""
        watchdog.check()
        f = self._call(lambda: self.sdk.files.upload(file=str(path), config={"mime_type": "video/mp4"}))
        waited = 0.0
        while getattr(getattr(f, "state", None), "name", str(getattr(f, "state", ""))) != "ACTIVE":
            state = getattr(getattr(f, "state", None), "name", "")
            if state == "FAILED":
                raise GeminiError(f"Gemini could not process the uploaded video ({path.name})")
            if waited >= UPLOAD_MAX_WAIT_S:
                raise GeminiError(f"uploaded video not ready after {UPLOAD_MAX_WAIT_S:.0f}s")
            watchdog.check()
            self.sleep(UPLOAD_POLL_S)
            waited += UPLOAD_POLL_S
            f = self._call(functools.partial(self.sdk.files.get, name=f.name))
        return VideoInput(duration_s=duration_s, uri=str(f.uri), file_name=str(f.name))

    def delete(self, video: VideoInput) -> None:
        if not video.file_name:
            return
        try:
            self.sdk.files.delete(name=video.file_name)
        except Exception as exc:  # noqa: BLE001 - deleted after 48 h anyway; never fail a run for this
            log.warning("could not delete Gemini file %s: %s", video.file_name, type(exc).__name__)

    def count_tokens(self, model: str, video: VideoInput, prompt: str, *, fps: float, resolution: str) -> int:
        """Gemini's own count for this input (models.count_tokens with a video part and its fps)."""
        from google.genai import types

        level = {
            "low": types.PartMediaResolutionLevel.MEDIA_RESOLUTION_LOW,
            "medium": types.PartMediaResolutionLevel.MEDIA_RESOLUTION_MEDIUM,
            "high": types.PartMediaResolutionLevel.MEDIA_RESOLUTION_HIGH,
        }[resolution]
        if video.data is not None:
            part = types.Part(inline_data=types.Blob(data=video.data, mime_type=video.mime_type))
        else:
            part = types.Part(file_data=types.FileData(file_uri=video.uri, mime_type=video.mime_type))
        part.video_metadata = types.VideoMetadata(fps=fps)
        part.media_resolution = types.PartMediaResolution(level=level)
        resp = self._call(
            lambda: self.sdk.models.count_tokens(
                model=model, contents=[types.Content(role="user", parts=[part, types.Part(text=prompt)])]
            )
        )
        return int(getattr(resp, "total_tokens", 0) or 0)

    def _call(self, fn: Callable[[], Any]) -> Any:
        """Retries transient failures. What still fails after the retries becomes a GeminiError, so watch and skim
        drop just that candidate or chunk; cap and watchdog stops pass through and end the run."""
        try:
            for attempt in self._retrying():
                with attempt:
                    watchdog.check()
                    return fn()
        except (GeminiError, watchdog.WatchdogError, costs.SpendCapReached, costs.GeminiCapReached):
            raise
        except Exception as exc:  # noqa: BLE001 - SDK and transport errors (timeouts, 4xx/5xx) after the retries
            status = _status(exc)
            detail = f"{type(exc).__name__}{f' {status}' if status is not None else ''}"
            raise GeminiError(f"Gemini call failed after {self.max_attempts} attempt(s): {detail}") from exc
        raise GeminiError("unreachable")  # pragma: no cover

    def generate_json(
        self,
        model: str,
        *,
        video: VideoInput,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        fps: float,
        resolution: str,
    ) -> GeminiResult:
        """One structured call: video (+ its audio) and a text prompt, JSON forced by `schema`."""
        estimate = estimate_input_tokens(
            video.duration_s, fps=fps, resolution=resolution, prompt_chars=len(prompt) + len(system)
        )
        with session_scope(self.ledger) as s:
            costs.gemini_guard(s, self.app, estimate_usd=self.estimate_usd(model, estimate))
        body: dict[str, Any] = {
            "model": model,
            "system_instruction": system,
            "input": [video.item(fps=fps, resolution=resolution), {"type": "text", "text": prompt}],
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
            "generation_config": {
                "thinking_level": self.app.gemini.thinking_level,
                "max_output_tokens": self.app.gemini.max_output_tokens,
            },
            "store": False,
        }
        t0 = time.monotonic()
        interaction = self._call(lambda: self.sdk.interactions.create(**body))
        elapsed = time.monotonic() - t0
        usage = getattr(interaction, "usage", None)
        tin = int(getattr(usage, "total_input_tokens", 0) or 0)
        tout = int(getattr(usage, "total_output_tokens", 0) or 0)
        tthought = int(getattr(usage, "total_thought_tokens", 0) or 0)
        with session_scope(self.ledger) as s:  # recorded before parsing: a bad answer still cost money
            costs.record(s, self.app, SERVICE, model, tin, "input_tokens")
            costs.record(s, self.app, SERVICE, model, tout + tthought, "output_tokens")
        status = str(getattr(interaction, "status", "completed") or "completed")
        if status != "completed":
            raise GeminiError(f"Gemini interaction ended with status {status!r}")
        text = getattr(interaction, "output_text", None) or ""
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GeminiError(f"Gemini returned text that is not JSON ({len(text)} chars)") from exc
        if not isinstance(data, dict):
            raise GeminiError("Gemini JSON is not an object")
        return GeminiResult(data, model, tin, tout, tthought, estimate, elapsed)


MISSING_KEY = (
    "GEMINI_API_KEY is not set. The crowd finder (moment profile finder: crowd_video) needs it: add a key from a "
    "paid (billing-enabled) Gemini API project to the environment. Free-tier prompts are used to improve Google's "
    "products, which licensed campaign footage must never be. Nothing was sent to Gemini."
)
