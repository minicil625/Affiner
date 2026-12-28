"""
Multi-provider STT router with cooldowns, auth disablement, audio privacy gate,
post-STT hallucination guards, and shared `usage.json` recording (Task 1.3).
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable

import numpy as np

from promptcore.config import ProviderLimits
from promptcore.llm.net import ConnectionManager
from promptcore.llm.rate_limiter import RateLimiter
from voiceprompt.config import AppSettings
from voiceprompt.stt.base import (
    STTAuthError,
    STTBackend,
    STTRateLimitError,
    STTTimeoutError,
    STTUnavailableError,
    TranscriptResult,
)
from voiceprompt.stt.gemini_audio import GeminiAudioBackend
from voiceprompt.stt.groq_whisper import GroqWhisperBackend
from voiceprompt.stt.guards import apply_stt_guards
from voiceprompt.stt.local_light import LocalWhisperBackend
from voiceprompt.vad import SAMPLE_RATE

logger = logging.getLogger(__name__)

DEFAULT_5XX_COOLDOWN_S: float = 30.0
DEFAULT_429_COOLDOWN_S: float = 60.0
# Groq Whisper free-tier limits (separate from Groq LLM's 30 RPM / 14,400 RPD bucket)
GROQ_STT_LIMITS: ProviderLimits = ProviderLimits(rpm=20, rpd=2000, tpm=60000, tpd=500000)


class STTRouter:
    """
    Routes audio transcription requests across configured STT backends (`groq`, `gemini`, `local_light`),
    enforcing the audio privacy gate (`stt.allow_cloud_audio` and `privacy.excluded_apps`),
    cooldowns on 429/5xx, and shared quota tracking in `%APPDATA%\\PromptCore\\usage.json`.
    """

    def __init__(
        self,
        settings: AppSettings,
        rate_limiter: RateLimiter | None = None,
        conn_manager: ConnectionManager | None = None,
        backends: dict[str, STTBackend] | None = None,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.conn_manager = conn_manager or ConnectionManager()
        limits_map = {name: p.limits for name, p in settings.providers.items()}
        limits_map.setdefault("groq_stt", GROQ_STT_LIMITS)
        if rate_limiter is not None:
            self.rate_limiter = rate_limiter
            self.rate_limiter.update_limits({"groq_stt": GROQ_STT_LIMITS})
        else:
            self.rate_limiter = RateLimiter(
                limits_by_provider=limits_map,
                safety_margin=settings.routing.quota_safety_margin,
            )
        self.on_notice = on_notice

        if backends is not None:
            self.backends: dict[str, STTBackend] = dict(backends)
        else:
            self.backends = {
                "groq": GroqWhisperBackend(
                    model=settings.stt.groq_model,
                    conn_manager=self.conn_manager,
                ),
                "gemini": GeminiAudioBackend(
                    model=settings.stt.gemini_model,
                ),
                "local_light": LocalWhisperBackend(
                    model_name=settings.stt.resolved_local_model(),
                    device=settings.stt.local_device,
                    preload=settings.stt.local_preload,
                ),
            }

        self._disabled_auth: set[str] = set()
        self._cooldown_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def reset_state(self) -> None:
        """Clear disabled auth flags and cooldowns when API keys or configs are hot-reloaded."""
        with self._lock:
            self._disabled_auth.clear()
            self._cooldown_until.clear()

    def update_settings(self, new_settings: AppSettings) -> None:
        self.settings = new_settings
        self.reset_state()
        limits_map = {name: p.limits for name, p in new_settings.providers.items()}
        limits_map.setdefault("groq_stt", GROQ_STT_LIMITS)
        self.rate_limiter.update_limits(
            limits_map,
            safety_margin=new_settings.routing.quota_safety_margin,
        )
        groq_b = self.backends.get("groq")
        if isinstance(groq_b, GroqWhisperBackend):
            groq_b.model = new_settings.stt.groq_model
        gem_b = self.backends.get("gemini")
        if isinstance(gem_b, GeminiAudioBackend):
            gem_b.model = new_settings.stt.gemini_model
        loc_b = self.backends.get("local_light")
        if isinstance(loc_b, LocalWhisperBackend):
            loc_b.configure(
                model_name=new_settings.stt.resolved_local_model(),
                device=new_settings.stt.local_device,
            )

    def prewarm(self, force_local: bool = False) -> None:
        """Pre-warm the primary cloud STT connection on push-to-talk key press (§4.7)."""
        if force_local or not self.settings.stt.allow_cloud_audio:
            return
        candidates = self.get_candidates(force_local=False)
        if candidates and candidates[0] == "groq":
            b = self.backends.get("groq")
            if isinstance(b, GroqWhisperBackend):
                threading.Thread(target=b.prewarm, daemon=True, name="stt-prewarm").start()

    def _is_in_cooldown(self, name: str, now: float) -> bool:
        with self._lock:
            until = self._cooldown_until.get(name, 0.0)
            if now < until:
                return True
            if name in self._cooldown_until:
                del self._cooldown_until[name]
            return False

    def _set_cooldown(self, name: str, seconds: float) -> None:
        with self._lock:
            self._cooldown_until[name] = time.monotonic() + max(1.0, seconds)

    def is_provider_available(self, name: str) -> bool:
        """Return True if `name` is not auth-disabled, not in cooldown, enabled, and healthy."""
        norm = name.strip().lower()
        backend = self.backends.get(norm)
        if backend is None:
            return False
        prov_cfg = self.settings.providers.get(norm)
        if prov_cfg is not None and not prov_cfg.enabled:
            return False
        now = time.monotonic()
        with self._lock:
            if norm in self._disabled_auth:
                return False
            until = self._cooldown_until.get(norm, 0.0)
            if now < until:
                return False
            if norm in self._cooldown_until:
                del self._cooldown_until[norm]
        return backend.healthy()

    def report_error(self, name: str, exc: Exception) -> None:
        """Public hook so callers (e.g. single-call Gemini) can report provider errors to router health state."""
        self._handle_backend_error(name, exc)

    def close(self) -> None:
        """Close any owned backend HTTP clients cleanly."""
        for backend in self.backends.values():
            close_fn = getattr(backend, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()

    def get_candidates(self, force_local: bool = False) -> list[str]:
        """
        Return ordered candidate STT backend names after applying the audio privacy gate,
        `exclude_training_providers`, auth-disablement, cooldowns, and healthy checks.
        """
        # Audio privacy gate (Task 1.3): cloud STT is only allowed if allow_cloud_audio is True,
        # the profile is not a strictly local profile, and the foreground window is not excluded.
        local_profile = self.settings.stt.profile in ("stt_local_light", "stt_local_accurate")
        cloud_allowed = self.settings.stt.allow_cloud_audio and not force_local and not local_profile
        if not cloud_allowed:
            return ["local_light"] if "local_light" in self.backends else []

        chain = self.settings.stt.resolved_chain()
        now = time.monotonic()
        with self._lock:
            disabled_snapshot = set(self._disabled_auth)

        candidates: list[str] = []
        for name in chain:
            norm = name.strip().lower()
            backend = self.backends.get(norm)
            if backend is None:
                continue

            if norm in ("groq", "gemini"):
                prov_cfg = self.settings.providers.get(norm)
                if prov_cfg is not None and not prov_cfg.enabled:
                    continue
                if norm in disabled_snapshot:
                    continue
                if self._is_in_cooldown(norm, now):
                    continue
                if norm == "gemini" and self.settings.privacy.exclude_training_providers:
                    continue
                if not backend.healthy():
                    continue
                quota_key = "groq_stt" if norm == "groq" else norm
                if not self.rate_limiter.has_capacity(quota_key, estimated_tokens=50):
                    continue
                candidates.append(norm)
            elif norm == "local_light" and backend.healthy():
                candidates.append(norm)

        return candidates

    def _handle_backend_error(self, name: str, exc: Exception) -> None:
        if isinstance(exc, STTAuthError):
            with self._lock:
                self._disabled_auth.add(name)
            msg = f"Check API key for {name} (STT authentication failed)"
            logger.warning(msg)
            if self.on_notice:
                self.on_notice(msg)
        elif isinstance(exc, STTRateLimitError):
            self._set_cooldown(name, exc.retry_after_s or DEFAULT_429_COOLDOWN_S)
            logger.info("STT provider %s hit 429; cooling down for %.0fs", name, exc.retry_after_s)
        elif isinstance(exc, (STTUnavailableError, STTTimeoutError)):
            if name in ("groq", "gemini"):
                self._set_cooldown(name, DEFAULT_5XX_COOLDOWN_S)
            logger.info("STT provider %s unavailable (%s); failing over", name, exc)

    def transcribe(
        self,
        audio: np.ndarray | bytes,
        vocab_prompt: str = "",
        force_local: bool = False,
        sample_rate: int = SAMPLE_RATE,
    ) -> TranscriptResult:
        """
        Transcribe `audio` through the active STT candidate chain, apply hallucination guards,
        and record cloud STT usage in the shared `usage.json` file.
        """
        local_profile = self.settings.stt.profile in ("stt_local_light", "stt_local_accurate")
        cloud_allowed = self.settings.stt.allow_cloud_audio and not force_local and not local_profile
        if not cloud_allowed:
            local_backend = self.backends.get("local_light")
            if local_backend is None or not local_backend.healthy():
                if self.on_notice:
                    self.on_notice("Local STT required")
                raise STTUnavailableError(
                    "Local STT required (cloud audio disabled, local profile active, or excluded app focused, and faster-whisper is not installed)",
                    backend="local_light",
                )
            raw_res = local_backend.transcribe(audio, vocab_prompt=vocab_prompt, sample_rate=sample_rate)
            return apply_stt_guards(raw_res)

        candidates = self.get_candidates(force_local=False)
        if not candidates:
            # If all cloud providers are in cooldown or missing keys, try local_light as last resort
            local_b = self.backends.get("local_light")
            if (
                self.settings.stt.profile != "stt_cloud_only"
                and local_b is not None
                and local_b.healthy()
            ):
                candidates = ["local_light"]
            else:
                raise STTUnavailableError("No STT providers available (check API keys or install local-stt)")

        last_exc: Exception | None = None
        for idx, name in enumerate(candidates):
            backend = self.backends[name]
            try:
                raw_res = backend.transcribe(audio, vocab_prompt=vocab_prompt, sample_rate=sample_rate)
                if name in ("groq", "gemini"):
                    default_in = (
                        max(32, round(raw_res.audio_seconds * 32.0) + 20)
                        if name == "gemini"
                        else max(10, int(len(raw_res.text) // 4) + 15)
                    )
                    in_tok = raw_res.input_tokens if raw_res.input_tokens > 0 else default_in
                    out_tok = raw_res.output_tokens if raw_res.output_tokens > 0 else 0
                    # Record Groq Whisper under "groq_stt" without passing audio headers into the
                    # LLM "groq" bucket (Whisper has a ~2,000 RPD quota separate from Groq LLM's 14,400 RPD).
                    quota_key = "groq_stt" if name == "groq" else name
                    header_sync = None if name == "groq" else raw_res.headers
                    self.rate_limiter.record_usage(
                        provider=quota_key,
                        model=raw_res.model or name,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        headers=header_sync,
                    )
                if idx > 0 and self.on_notice:
                    self.on_notice(f"Switched to backup STT ({name})")
                return apply_stt_guards(raw_res)
            except Exception as exc:
                last_exc = exc
                self._handle_backend_error(name, exc)

        # If every candidate in the initial list failed and local_light wasn't tried yet, try it now
        if (
            self.settings.stt.profile != "stt_cloud_only"
            and "local_light" not in candidates
            and "local_light" in self.backends
            and self.backends["local_light"].healthy()
        ):
            try:
                raw_res = self.backends["local_light"].transcribe(
                    audio, vocab_prompt=vocab_prompt, sample_rate=sample_rate
                )
                if self.on_notice:
                    self.on_notice("Switched to offline local STT")
                return apply_stt_guards(raw_res)
            except Exception as exc:
                last_exc = exc

        raise STTUnavailableError(f"All STT providers failed (last error: {last_exc})")
