"""
Shared persistent `httpx.Client(http2=True)` per provider and connection warm-up.
Reuses TLS sessions across triggers to save 100-300 ms per call.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Final

import httpx

from promptcore.llm.providers import PRESETS, get_preset
from promptcore.secrets import get as get_secret

logger = logging.getLogger(__name__)

IDLE_REWARM_SECONDS: Final[float] = 240.0
PREWARM_FAILURE_BACKOFF_SECONDS: Final[float] = 30.0


class ConnectionManager:
    """
    Manages one persistent HTTP/2 client per provider and supports optional
    per-provider `base_url` overrides (used by the `custom` OpenAI-compatible preset).
    """

    def __init__(
        self,
        key_getter: Callable[[str], str | None] | None = None,
        base_urls: dict[str, str] | None = None,
    ) -> None:
        self._clients: dict[str, httpx.Client] = {}
        self._client_urls: dict[str, str] = {}
        self._base_urls: dict[str, str] = {
            k.strip().lower(): v.strip().rstrip("/")
            for k, v in (base_urls or {}).items()
            if v and v.strip()
        }
        self._last_used: dict[str, float] = {}
        self._healthy: dict[str, bool] = {}
        self._in_flight_prewarm: set[str] = set()
        self._last_failed_warmup: dict[str, float] = {}
        self._lock = threading.Lock()
        self._key_getter = key_getter or get_secret

    def set_base_urls(self, base_urls: dict[str, str]) -> None:
        """Update per-provider base URL overrides, closing clients whose URL changed."""
        normalized = {
            k.strip().lower(): v.strip().rstrip("/")
            for k, v in base_urls.items()
            if v and v.strip()
        }
        with self._lock:
            self._base_urls = normalized
            for prov, cur_url in list(self._client_urls.items()):
                preset = PRESETS.get(prov)
                desired = normalized.get(prov) or (preset.base_url if preset else "")
                if desired != cur_url:
                    old = self._clients.pop(prov, None)
                    self._client_urls.pop(prov, None)
                    if old is not None:
                        with contextlib.suppress(Exception):
                            old.close()

    def _resolve_base_url(self, norm: str) -> str:
        override = self._base_urls.get(norm)
        if override:
            return override
        return get_preset(norm).base_url

    def get_client(self, provider: str) -> httpx.Client:
        """Return or create the persistent HTTP/2 client for `provider`."""
        norm = provider.strip().lower()
        with self._lock:
            preset = get_preset(norm)
            base_url = self._resolve_base_url(norm)
            if not base_url:
                raise ValueError(f"No base_url configured for provider '{norm}'")

            client = self._clients.get(norm)
            if client is not None and not client.is_closed and self._client_urls.get(norm) == base_url:
                return client
            if client is not None:
                with contextlib.suppress(Exception):
                    client.close()

            headers = {
                "Accept": "application/json",
                **preset.extra_headers,
            }

            try:
                client = httpx.Client(
                    base_url=base_url,
                    headers=headers,
                    http2=True,
                    timeout=httpx.Timeout(connect=2.0, read=5.0, write=2.0, pool=2.0),
                    limits=httpx.Limits(max_keepalive_connections=4, max_connections=8, keepalive_expiry=300.0),
                )
            except ImportError:
                client = httpx.Client(
                    base_url=base_url,
                    headers=headers,
                    timeout=httpx.Timeout(connect=2.0, read=5.0, write=2.0, pool=2.0),
                )

            self._clients[norm] = client
            self._client_urls[norm] = base_url
            return client

    def touch(self, provider: str) -> None:
        """Record successful activity on a provider's connection."""
        norm = provider.strip().lower()
        with self._lock:
            self._last_used[norm] = time.monotonic()
            self._healthy[norm] = True
            self._last_failed_warmup.pop(norm, None)

    def is_idle(self, provider: str, threshold_s: float = IDLE_REWARM_SECONDS) -> bool:
        """Return True if the provider has never been warmed or has been idle > `threshold_s`."""
        norm = provider.strip().lower()
        with self._lock:
            last = self._last_used.get(norm)
        if last is None:
            return True
        return (time.monotonic() - last) > threshold_s

    def warmup_provider(self, provider: str, timeout_s: float = 2.0) -> bool:
        """Send a lightweight `GET /models` (costs 0 tokens) to establish TLS + HTTP/2 stream."""
        norm = provider.strip().lower()
        preset = PRESETS.get(norm)
        if preset is None:
            return False
        api_key = self._key_getter(norm)
        if preset.requires_api_key and not api_key:
            return False

        try:
            client = self.get_client(norm)
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            resp = client.get("/models", headers=headers, timeout=timeout_s)
            ok = bool(resp.status_code < 400)
            now = time.monotonic()
            with self._lock:
                self._healthy[norm] = ok
                if ok:
                    self._last_used[norm] = now
                    self._last_failed_warmup.pop(norm, None)
                else:
                    self._last_failed_warmup[norm] = now
            return ok
        except Exception as exc:
            logger.debug("Warmup failed for %s: %s", norm, exc)
            with self._lock:
                self._healthy[norm] = False
                self._last_failed_warmup[norm] = time.monotonic()
            return False

    def prewarm_if_idle(self, provider: str, background: bool = True) -> None:
        """Warm the primary provider if idle > 4 minutes, deduplicating in-flight attempts."""
        norm = provider.strip().lower()
        if not self.is_idle(norm):
            return
        now = time.monotonic()
        with self._lock:
            if norm in self._in_flight_prewarm:
                return
            last_fail = self._last_failed_warmup.get(norm)
            if last_fail is not None and (now - last_fail) < PREWARM_FAILURE_BACKOFF_SECONDS:
                return
            self._in_flight_prewarm.add(norm)

        def _run_warmup() -> None:
            try:
                self.warmup_provider(norm)
            finally:
                with self._lock:
                    self._in_flight_prewarm.discard(norm)

        if background:
            threading.Thread(
                target=_run_warmup,
                daemon=True,
                name=f"prewarm-{norm}",
            ).start()
        else:
            _run_warmup()

    def healthy(self, provider: str) -> bool:
        with self._lock:
            return self._healthy.get(provider.strip().lower(), True)

    def close_all(self) -> None:
        with self._lock:
            for client in self._clients.values():
                with contextlib.suppress(Exception):
                    client.close()
            self._clients.clear()
            self._client_urls.clear()