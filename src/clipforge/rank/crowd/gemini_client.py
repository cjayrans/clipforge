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

Retries (2026-11-30): the SDK's own retries are off (`HttpOptions.retry_options.attempts=1`: "0 and 1 both mean no
retries", google-genai 3.6.1 `_translate_retry_config` / `retry_args`). Left on, it retried 503s up to 4 times and
slept for whatever `Retry-After` the server sent, uncapped, which held the source-2 dry run for 30 hours. Only `_call`
retries: at most `gemini.max_attempts`, backoff capped at `gemini.backoff_max_s`, a server Retry-After over
`gemini.max_retry_after_s` ends the call, and every call (attempts and waits) ends by `gemini.call_limit_s` or the
caller's deadline, whichever is first, on the wall clock: each attempt runs on a worker thread and is waited for
only the time left (`_bounded`), because the HTTP timeout restarts with every chunk received.
Before every call the cost is estimated from those rates and checked against the Gemini caps (`costs.gemini_guard`,
COMPLIANCE #17); afterwards the real usage is recorded. `count_tokens` confirms the estimate (run once per VOD).
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from clipforge import costs
from clipforge.config import AppConfig, Settings
from clipforge.db import session_scope
from clipforge.ingest import watchdog
from clipforge.review import alerts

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


STOPS: tuple[type[BaseException], ...] = (
    GeminiError,
    watchdog.WatchdogError,
    costs.SpendCapReached,
    costs.SourceSpendCapReached,
    costs.GeminiCapReached,
)
OVERLOAD_WORDS = ("overloaded", "high demand", "unavailable")


FREE_TIER_ENTITY = "gemini"


def error_text(exc: BaseException) -> str:
    """Everything an SDK error says: its message, body and the reply text (the quota reason is often only there)."""
    parts = [str(exc)]
    for name in ("message", "body"):
        value = getattr(exc, name, None)
        if value:
            parts.append(str(value))
    response = getattr(exc, "response", None)
    if response is not None:
        with contextlib.suppress(Exception):  # a streamed or closed response has no text
            parts.append(str(response.text))
    return " ".join(parts)


def is_free_tier(exc: BaseException) -> bool:
    """Gemini names the Free Tier in its quota errors ("limit: 20 requests per day on Free Tier")."""
    return "free tier" in error_text(exc).lower()


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__


def _is_overload(exc: BaseException) -> bool:
    """A 503 / UNAVAILABLE reply ("currently experiencing high demand"). 429 is a quota limit, not an overload."""
    if _status(exc) == 503:
        return True
    return _status(exc) is None and not _is_timeout(exc) and any(w in str(exc).lower() for w in OVERLOAD_WORDS)


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, STOPS):
        return False
    status = _status(exc)
    if status is not None:
        return status == 429 or status >= 500
    name = type(exc).__name__
    return _is_timeout(exc) or "Connection" in name or isinstance(exc, ConnectionError)


def retry_after_s(exc: BaseException) -> float | None:
    """The server's Retry-After (`retry-after-ms` or `retry-after` seconds) on an HTTP error, if any."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        if headers.get("retry-after-ms") is not None:
            return float(headers["retry-after-ms"]) / 1000
        if headers.get("retry-after") is not None:
            return float(headers["retry-after"])
    except (TypeError, ValueError):
        return None  # an HTTP date: treated as "no hint", our own capped backoff applies
    return None


@dataclass
class CallStats:
    """What one or more calls for a candidate ran into (for the fallback decision and the report)."""

    attempts: int = 0
    overloads: int = 0
    timeouts: int = 0
    errors: list[str] = field(default_factory=list)


class CallDeadline(TimeoutError):
    """Our wall-clock limit passed while the request was still running: we stopped waiting for it."""


@dataclass
class LateHooks:
    """For a request we stopped waiting for: `on_abandon` runs when we give up on it, `on_finish(value or None)`
    when its thread ends after that (a late reply still costs money, so the caller records it)."""

    on_abandon: Callable[[], None] | None = None
    on_finish: Callable[[Any], None] | None = None


class GeminiClient:
    """`sdk` is a `google.genai.Client` (tests pass a fake with the same `interactions`, `files`, `models`)."""

    def __init__(
        self,
        api_key: str | None,
        *,
        ledger: sessionmaker[Session],
        app: AppConfig,
        sdk: Any | None = None,
        max_attempts: int | None = None,
        backoff_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if sdk is None:
            if not api_key:
                raise GeminiError(MISSING_KEY)
            from google import genai
            from google.genai import types

            sdk = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=int(app.gemini.call_limit_s * 1000),
                    retry_options=types.HttpRetryOptions(attempts=1),  # no SDK retries: only _call retries
                ),
            )
        self.sdk = sdk
        self.ledger = ledger
        self.app = app
        self.max_attempts = max_attempts or app.gemini.max_attempts
        self.backoff_s = backoff_s
        self.sleep = sleep
        self.clock = clock
        self._lock = threading.Lock()
        self._inflight_usd = 0.0  # estimates of calls in flight (parallel watch): counted by the cap check

    @property
    def fallback_model(self) -> str | None:
        """The fallback judge, when configured and priced (never a Flash-Lite model: config refuses one)."""
        m = self.app.gemini.fallback_model
        return m if m and self.app.model_priced(m) else None

    @classmethod
    def from_settings(cls, settings: Settings, ledger: sessionmaker[Session], **kwargs: Any) -> GeminiClient:
        key = settings.secrets.gemini_api_key
        if key is None or not key.get_secret_value():
            raise GeminiError(MISSING_KEY)
        if not settings.app.gemini_priced():
            raise GeminiError("config.prices has no input/output price for the Gemini models in config.gemini")
        return cls(key.get_secret_value(), ledger=ledger, app=settings.app, **kwargs)

    # ----------------------------------------------------------------------------------------------

    def estimate_usd(self, model: str, input_tokens: int, output_tokens: int = OUTPUT_ESTIMATE_TOKENS) -> float:
        return costs.price_usd(self.app, model, input_tokens, "input_tokens") + costs.price_usd(
            self.app, model, output_tokens, "output_tokens"
        )

    def upload(self, path: Path, duration_s: float, *, deadline: float | None = None) -> VideoInput:
        """Files API upload (for inputs too big to send inline); waits until it is ACTIVE, at most
        UPLOAD_MAX_WAIT_S or until `deadline` (monotonic). Delete it after use."""
        watchdog.check()

        def delete_late(value: Any) -> None:  # an upload that finished after we gave up on it
            if value is not None and getattr(value, "name", None):
                self.delete(VideoInput(duration_s=duration_s, file_name=str(value.name)))

        f = self._call(lambda _t: self.sdk.files.upload(file=str(path), config={"mime_type": "video/mp4"}),
                       deadline=deadline, late=LateHooks(on_finish=delete_late))  # fmt: skip
        give_up = self.clock() + UPLOAD_MAX_WAIT_S
        if deadline is not None:
            give_up = min(give_up, deadline)
        while getattr(getattr(f, "state", None), "name", str(getattr(f, "state", ""))) != "ACTIVE":
            state = getattr(getattr(f, "state", None), "name", "")
            if state == "FAILED":
                raise GeminiError(f"Gemini could not process the uploaded video ({path.name})")
            if self.clock() + UPLOAD_POLL_S >= give_up:
                self.delete(VideoInput(duration_s=duration_s, file_name=str(f.name)))
                raise GeminiError("timeout: uploaded video not ready in time")
            watchdog.check()
            self.sleep(UPLOAD_POLL_S)
            name = f.name
            f = self._call(lambda _t, n=name: self.sdk.files.get(name=n), deadline=deadline)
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
            lambda _t: self.sdk.models.count_tokens(
                model=model, contents=[types.Content(role="user", parts=[part, types.Part(text=prompt)])]
            )
        )
        return int(getattr(resp, "total_tokens", 0) or 0)

    def _call(
        self,
        fn: Callable[[float], Any],
        *,
        deadline: float | None = None,
        stats: CallStats | None = None,
        stop_after_overloads: int | None = None,
        late: LateHooks | None = None,
    ) -> Any:
        """Run `fn(seconds_left)` with our retries only. Ends by `gemini.call_limit_s` or `deadline` (monotonic),
        whichever is first, waits included. What still fails becomes a GeminiError (watch and skim drop just that
        candidate or chunk); cap and watchdog stops pass through and end the run. `stop_after_overloads`: give up
        after that many overloaded replies (`stats.overloads` counts across calls), so the caller can fall back."""
        g = self.app.gemini
        stats = stats if stats is not None else CallStats()
        end = self.clock() + g.call_limit_s
        if deadline is not None:
            end = min(end, deadline)
        attempt = 0
        why = "no time left"
        last: BaseException | None = None
        while attempt < self.max_attempts:
            watchdog.check()
            left = end - self.clock()
            if left < 1.0:
                why = "timeout: no time left"
                break
            attempt += 1
            stats.attempts += 1
            try:
                return self._bounded(fn, left, late)
            except STOPS:
                raise
            except Exception as exc:  # noqa: BLE001 - SDK and transport errors
                if is_free_tier(exc):
                    self._stop_free_tier(exc)
                last = exc
                status = _status(exc)
                why = f"{type(exc).__name__}{f' {status}' if status is not None else ''}"
                stats.errors.append(why)
                if _is_timeout(exc):
                    stats.timeouts += 1
                    why = f"timeout: {why}"
                elif _is_overload(exc):
                    stats.overloads += 1
                    why = f"overloaded: {why}"
                if not _retryable(exc) or attempt >= self.max_attempts:
                    break
                if stop_after_overloads is not None and stats.overloads >= stop_after_overloads:
                    break
                hint = retry_after_s(exc)
                if hint is not None and hint > g.max_retry_after_s:
                    why += f" (server asked to wait {hint:.0f}s, over {g.max_retry_after_s:.0f}s)"
                    break
                wait = hint if hint is not None else min(self.backoff_s * 2 ** (attempt - 1), g.backoff_max_s)
                if self.clock() + wait >= end - 1.0:
                    break
                self.sleep(wait)
        raise GeminiError(f"Gemini call failed after {attempt} attempt(s): {why}") from last

    def _bounded(self, fn: Callable[[float], Any], left: float, late: LateHooks | None) -> Any:
        """`fn(left)` on a worker thread, waited for at most `left` seconds of wall-clock time (time.monotonic).
        The SDK's own timeout restarts with every chunk received, so it alone cannot end a call on time. Past the
        limit we stop waiting (CallDeadline); the thread is left to end on its own HTTP timeout, and `late` hooks
        account for whatever it still does. The thread runs in a copy of the caller's context (cost attribution,
        watchdog stage)."""
        ctx = contextvars.copy_context()
        cond = threading.Condition()
        state = {"done": False, "abandoned": False}
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["value"] = ctx.run(fn, left)
            except BaseException as exc:  # noqa: BLE001 - handed to the waiting caller
                box["error"] = exc
            with cond:
                state["done"] = True
                abandoned = state["abandoned"]
                cond.notify_all()
            if abandoned and late is not None and late.on_finish is not None:
                try:
                    ctx.run(late.on_finish, box.get("value"))
                except Exception:  # noqa: BLE001 - nobody is waiting; log and let the thread end
                    log.exception("Gemini: handling a late reply failed")

        threading.Thread(target=run, name="gemini-call", daemon=True).start()
        end = time.monotonic() + left
        with cond:
            while not state["done"]:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    state["abandoned"] = True
                    if late is not None and late.on_abandon is not None:
                        late.on_abandon()
                    break
                cond.wait(remaining)
            abandoned = state["abandoned"]
        if abandoned:
            raise CallDeadline(f"no reply within {left:.0f}s")
        if "error" in box:
            raise box["error"]
        return box["value"]

    def stopped_tonight(self) -> str | None:
        """Why Gemini is already stopped for tonight (Free Tier key seen), else None: checked before any media work."""
        try:
            with session_scope(self.ledger) as s:
                costs.gemini_guard(s, self.app, estimate_usd=0.0)
        except costs.GeminiCapReached as exc:
            return str(exc) if exc.scope == "night" else None
        except (costs.SpendCapReached, costs.SourceSpendCapReached):
            return None  # the paid call itself raises these and ends the run as before
        return None

    def _stop_free_tier(self, exc: BaseException) -> None:
        """Free Tier key: flag tonight (every later Gemini call is refused by `costs.gemini_guard`), alert once, and
        raise `GeminiFreeTier`, which stops the skim, the watch stage and the night like the Gemini night cap."""
        detail = " ".join(error_text(exc).split())[:400]
        with self._lock, session_scope(self.ledger) as s:
            if costs.mark_gemini_free_tier(s, self.app):
                alerts.raise_alert(
                    s, alerts.GEMINI_FREE_TIER, FREE_TIER_ENTITY,
                    "Gemini key is on the Free Tier: all Gemini work is stopped for tonight (Free Tier inputs may be "
                    "used to improve Google's products; licensed footage must not be sent). Enable billing on the "
                    f"key's Google project. Gemini said: {detail}",
                )  # fmt: skip
        raise costs.GeminiFreeTier(detail) from exc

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
        deadline: float | None = None,
        stats: CallStats | None = None,
        stop_after_overloads: int | None = None,
    ) -> GeminiResult:
        """One structured call: video (+ its audio) and a text prompt, JSON forced by `schema`. The cap check counts
        the estimates of calls still in flight (parallel watch), so parallel calls cannot pass a cap together."""
        estimate = estimate_input_tokens(
            video.duration_s, fps=fps, resolution=resolution, prompt_chars=len(prompt) + len(system)
        )
        est_usd = self.estimate_usd(model, estimate)
        with self._lock:
            with session_scope(self.ledger) as s:
                costs.gemini_guard(s, self.app, estimate_usd=est_usd + self._inflight_usd)
            self._inflight_usd += est_usd
        try:
            return self._generate(model, video, system, prompt, schema, fps, resolution, estimate, deadline, stats,
                                  stop_after_overloads)  # fmt: skip
        finally:
            with self._lock:
                self._inflight_usd -= est_usd

    def ping(self, model: str) -> dict[str, Any]:
        """`cf selftest` (2026-12-17): one tiny text-only structured call through the same guard, retries, Free Tier
        check and cost record as the real ones, to prove the key, the paid tier and the model name work. ~$0.001."""
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        est = self.estimate_usd(model, 50, 200)
        with self._lock, session_scope(self.ledger) as s:
            costs.gemini_guard(s, self.app, estimate_usd=est)
        body: dict[str, Any] = {
            "model": model,
            "input": [{"type": "text", "text": 'Reply with {"ok": true}.'}],
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
            "generation_config": {"thinking_level": self.app.gemini.thinking_level, "max_output_tokens": 200},
            "store": False,
        }
        interaction = self._call(lambda left: self.sdk.interactions.create(**body, timeout=left))
        self._record_usage(model, interaction)
        status = str(getattr(interaction, "status", "completed") or "completed")
        if status != "completed":
            raise GeminiError(f"Gemini interaction ended with status {status!r}")
        data = json.loads(getattr(interaction, "output_text", None) or "{}")
        if not isinstance(data, dict):
            raise GeminiError("Gemini JSON is not an object")
        return data

    def _generate(
        self,
        model: str,
        video: VideoInput,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        fps: float,
        resolution: str,
        estimate: int,
        deadline: float | None,
        stats: CallStats | None,
        stop_after_overloads: int | None,
    ) -> GeminiResult:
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
        est_usd = self.estimate_usd(model, estimate)

        def on_abandon() -> None:  # still billed if it completes: keep its estimate counted by the caps
            with self._lock:
                self._inflight_usd += est_usd

        def on_finish(value: Any) -> None:
            try:
                if value is not None:
                    self._record_usage(model, value)
                    log.warning("Gemini: a %s reply came after its limit; its cost was recorded", model)
            finally:
                with self._lock:
                    self._inflight_usd -= est_usd

        t0 = time.monotonic()
        interaction = self._call(
            lambda left: self.sdk.interactions.create(**body, timeout=left),
            deadline=deadline, stats=stats, stop_after_overloads=stop_after_overloads,
            late=LateHooks(on_abandon, on_finish),
        )  # fmt: skip
        elapsed = time.monotonic() - t0
        tin, tout, tthought = self._record_usage(model, interaction)  # before parsing: a bad answer still costs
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

    def _record_usage(self, model: str, interaction: Any) -> tuple[int, int, int]:
        usage = getattr(interaction, "usage", None)
        tin = int(getattr(usage, "total_input_tokens", 0) or 0)
        tout = int(getattr(usage, "total_output_tokens", 0) or 0)
        tthought = int(getattr(usage, "total_thought_tokens", 0) or 0)
        with self._lock, session_scope(self.ledger) as s:
            costs.record(s, self.app, SERVICE, model, tin, "input_tokens")
            costs.record(s, self.app, SERVICE, model, tout + tthought, "output_tokens")
        return tin, tout, tthought


MISSING_KEY = (
    "GEMINI_API_KEY is not set. The crowd finder (moment profile finder: crowd_video) needs it: add a key from a "
    "paid (billing-enabled) Gemini API project to the environment. Free-tier prompts are used to improve Google's "
    "products, which licensed campaign footage must never be. Nothing was sent to Gemini."
)
