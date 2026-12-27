"""
LRU cache (256 entries) keyed on `(mode, input_type, provider, model, sha1(text))` (§4.13, Task 3.3).
Re-running the same text in the same mode costs 0 free-tier quota and returns in < 1 ms.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from typing import Final

DEFAULT_CACHE_CAPACITY: Final[int] = 256


class PromptCache:
    """Thread-safe LRU cache for processed outputs."""

    def __init__(self, capacity: int = DEFAULT_CACHE_CAPACITY) -> None:
        self.capacity = max(1, capacity)
        self._store: OrderedDict[tuple[str, str, str, str], tuple[str, str, str]] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _hash_text(text: str) -> str:
        return hashlib.sha1(text.encode("utf-8")).hexdigest()

    def get(
        self,
        *,
        mode: str,
        input_type: str,
        text: str,
        provider: str = "*",
        model: str = "*",
        settings_key: str = "",
    ) -> str | None:
        digest = self._hash_text(text)
        key = (mode, input_type, settings_key, digest)
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            out, cached_prov, cached_mod = entry
            if provider not in ("*", cached_prov):
                return None
            if model not in ("*", cached_mod):
                return None
            self._store.move_to_end(key)
            return out

    def put(
        self,
        *,
        mode: str,
        input_type: str,
        text: str,
        output: str,
        provider: str = "*",
        model: str = "*",
        settings_key: str = "",
    ) -> None:
        digest = self._hash_text(text)
        key = (mode, input_type, settings_key, digest)
        with self._lock:
            self._store[key] = (output, provider, model)
            self._store.move_to_end(key)
            while len(self._store) > self.capacity:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()