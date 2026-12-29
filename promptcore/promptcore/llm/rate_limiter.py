"""
Lightweight in-memory daily request/token counter and `Retry-After` duration parser.
Quota enforcement is handled reactively via HTTP 429 cooldowns in the routers rather than
cross-process `filelock` token buckets.
"""

from __future__ import annotations

import math
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any

_DURATION_FULL_RE = re.compile(r"^(?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+$", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)


def _utc_day_str(now_ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=UTC)
    return dt.strftime("%Y-%m-%d")


def parse_duration_seconds(raw: str | None, *, now_ts: float | None = None) -> float | None:
    """Parse numeric seconds, Unix-epoch timestamps, or Go-style durations (`'14.2s'`, `'2m30s'`)."""
    if not raw:
        return None
    s = raw.strip()
    try:
        val = float(s)
        if not math.isfinite(val):
            return None
        if val > 1_000_000_000.0:
            ref = now_ts if now_ts is not None else time.time()
            return max(0.0, val - ref)
        return max(0.0, val)
    except (ValueError, OverflowError):
        pass
    if not _DURATION_FULL_RE.match(s):
        return None
    parts = _DURATION_PART_RE.findall(s)
    if not parts:
        return None
    total = 0.0
    for val_s, unit in parts:
        try:
            val = float(val_s)
        except (ValueError, OverflowError):
            return None
        u = unit.lower()
        if u == "ms":
            total += val / 1000.0
        elif u == "s":
            total += val
        elif u == "m":
            total += val * 60.0
        elif u == "h":
            total += val * 3600.0
    if not math.isfinite(total):
        return None
    return max(0.0, total)


class RateLimiter:
    """
    Thread-safe in-memory daily usage counter for tray telemetry.
    Resets automatically on UTC day rollover.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._day: str = _utc_day_str()
        self._providers: dict[str, dict[str, Any]] = {}

    def _roll_day_locked(self) -> None:
        today = _utc_day_str()
        if self._day != today:
            self._day = today
            self._providers.clear()

    def record_usage(
        self,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Increment today's in-memory request and token counts for `provider`."""
        del headers  # Reactive 429 cooldowns handle provider rate limits directly
        norm = provider.strip().lower()
        total_tok = max(0, input_tokens) + max(0, output_tokens)
        with self._lock:
            self._roll_day_locked()
            p_entry = self._providers.setdefault(norm, {"requests": 0, "tokens": 0, "models": {}})
            p_entry["requests"] = int(p_entry["requests"]) + 1
            p_entry["tokens"] = int(p_entry["tokens"]) + total_tok
            models_map = p_entry["models"]
            m_entry = models_map.setdefault(model, {"requests": 0, "tokens": 0})
            m_entry["requests"] = int(m_entry["requests"]) + 1
            m_entry["tokens"] = int(m_entry["tokens"]) + total_tok

    def get_daily_summary(self) -> dict[str, dict[str, Any]]:
        """Return today's in-memory usage map for system-tray display."""
        with self._lock:
            self._roll_day_locked()
            return {
                prov: {
                    "requests": int(stats["requests"]),
                    "tokens": int(stats["tokens"]),
                    "models": {m: dict(ms) for m, ms in stats["models"].items()},
                }
                for prov, stats in self._providers.items()
            }

    def reset(self) -> None:
        with self._lock:
            self._providers.clear()