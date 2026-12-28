"""
Rate limiter with token buckets, live `x-ratelimit-*` header sync, and cross-process
persistence in `%APPDATA%\\PromptCore\\usage.json` protected by `filelock` (§4.6, Task 3.2).
Both TextPrompt AI and VoicePrompt AI share this file so daily quotas are tracked accurately.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock

from promptcore.config import ProviderLimits, get_appdata_dir

logger = logging.getLogger(__name__)

_DURATION_FULL_RE = re.compile(r"^(?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+$", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)


def _utc_day_str(now_ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=UTC)
    return dt.strftime("%Y-%m-%d")


def _parse_int_header(headers: dict[str, str], *keys: str) -> int | None:
    for k in keys:
        val = headers.get(k.lower())
        if val is not None:
            try:
                fval = float(val)
                if not math.isfinite(fval):
                    continue
                return int(fval)
            except (ValueError, OverflowError):
                continue
    return None


def _parse_duration_seconds(raw: str | None, *, now_ts: float | None = None) -> float | None:
    """Parse numeric seconds, Unix-epoch timestamps, or Go-style durations (`'14.2s'`, `'2m30s'`, `'23h59m'`)."""
    if not raw:
        return None
    s = raw.strip()
    try:
        val = float(s)
        if not math.isfinite(val):
            return None
        # Numeric values > 1e9 are Unix epoch seconds (e.g. 1735260000); convert to delta from now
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


parse_duration_seconds = _parse_duration_seconds


class RateLimiter:
    """
    Tracks per-provider minute and daily request/token usage across both processes.
    """

    def __init__(
        self,
        limits_by_provider: dict[str, ProviderLimits] | None = None,
        usage_file: Path | str | None = None,
        safety_margin: float = 0.10,
    ) -> None:
        self.limits: dict[str, ProviderLimits] = {
            k.strip().lower(): v for k, v in (limits_by_provider or {}).items()
        }
        self.safety_margin = max(0.0, min(0.50, safety_margin))
        self.usage_path = Path(usage_file) if usage_file else (get_appdata_dir() / "usage.json")
        self.usage_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.usage_path.with_suffix(".json.lock")
        self._file_lock = FileLock(str(self.lock_path), timeout=2.0)
        self._mem_lock = threading.Lock()

        # In-memory sliding 60-second windows: provider -> list of (timestamp, tokens)
        self._minute_events: dict[str, list[tuple[float, int]]] = {}
        # Live remaining overrides from provider response headers:
        # provider -> (timestamp, rem_rpm, rem_rpd, rem_tpm, rem_tpd)
        self._header_overrides: dict[
            str, tuple[float, int | None, int | None, int | None, int | None]
        ] = {}
        # Cached daily usage snapshot from usage.json to avoid FileLock + JSON parse on every candidate check
        self._daily_cache_day: str | None = None
        self._daily_cache_sig: tuple[int, int, int] | None = None
        self._daily_cache_providers: dict[str, dict[str, Any]] = {}

    def update_limits(
        self,
        limits_by_provider: dict[str, ProviderLimits],
        safety_margin: float | None = None,
    ) -> None:
        """Refresh per-provider quota limits and safety margin after config/providers hot-reload."""
        with self._mem_lock:
            for name, lim in limits_by_provider.items():
                self.limits[name.strip().lower()] = lim
            if safety_margin is not None:
                self.safety_margin = max(0.0, min(0.50, safety_margin))

    def _prune_minute_window(self, provider: str, now_mono: float) -> list[tuple[float, int]]:
        events = self._minute_events.get(provider, [])
        cutoff = now_mono - 60.0
        kept = [(ts, tok) for ts, tok in events if ts > cutoff]
        self._minute_events[provider] = kept
        return kept

    def _stat_sig(self) -> tuple[int, int, int] | None:
        try:
            st = self.usage_path.stat()
            return (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _get_daily_providers_cached(self, today: str) -> dict[str, dict[str, Any]]:
        """
        Return cached daily usage map if `usage.json` `(ino, mtime_ns, size)` and UTC day match,
        otherwise refresh under `FileLock`. Eliminates repeated disk/lock overhead in `has_capacity()`.
        """
        cur_sig = self._stat_sig()
        with self._mem_lock:
            if self._daily_cache_day == today and self._daily_cache_sig == cur_sig:
                return self._daily_cache_providers

        if cur_sig is None:
            with self._mem_lock:
                self._daily_cache_day = today
                self._daily_cache_sig = None
                self._daily_cache_providers = {}
                return self._daily_cache_providers

        with self._file_lock:
            data = self._read_usage_disk(today)
            providers = dict(data.get("providers", {}))
            fresh_sig = self._stat_sig()
            with self._mem_lock:
                self._daily_cache_day = today
                self._daily_cache_sig = fresh_sig
                self._daily_cache_providers = providers
                return providers

    def _read_usage_disk(self, today: str) -> dict[str, Any]:
        """Read shared usage.json inside FileLock, resetting if UTC date rolled over."""
        if not self.usage_path.exists():
            return {"date": today, "providers": {}}
        try:
            raw = self.usage_path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict) or data.get("date") != today:
                return {"date": today, "providers": {}}
            if "providers" not in data or not isinstance(data["providers"], dict):
                data["providers"] = {}
            return data
        except Exception as exc:
            logger.warning("Corrupt or unreadable usage.json (%s), resetting for %s.", exc, today)
            return {"date": today, "providers": {}}

    def _write_usage_disk(self, data: dict[str, Any]) -> None:
        tmp_path = self.usage_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp_path.replace(self.usage_path)

    def has_capacity(
        self,
        provider: str,
        estimated_tokens: int = 250,
        safety_margin: float | None = None,
    ) -> bool:
        """
        Return True if `provider` has both per-minute and per-day capacity
        above `safety_margin` (default 10%).
        """
        norm = provider.strip().lower()
        now_mono = time.monotonic()
        now_wall = time.time()
        with self._mem_lock:
            lim = self.limits.get(norm, ProviderLimits())
            margin = self.safety_margin if safety_margin is None else safety_margin
            keep_ratio = max(0.05, 1.0 - margin)

            # 1. Check live header overrides if fresh (< 45 seconds old, monotonic clock)
            override = self._header_overrides.get(norm)
            if override is not None:
                ts, rem_rpm, rem_rpd, rem_tpm, rem_tpd = override
                if (now_mono - ts) < 45.0:
                    if rem_rpm is not None and rem_rpm <= max(1, int(lim.rpm * margin)):
                        return False
                    if rem_rpd is not None and rem_rpd <= max(1, int(lim.rpd * margin)):
                        return False
                    if rem_tpm is not None and rem_tpm < max(estimated_tokens, int(lim.tpm * margin)):
                        return False
                    if rem_tpd is not None and rem_tpd < max(estimated_tokens, int(lim.tpd * margin)):
                        return False

            # 2. Check in-memory 60s window (RPM / TPM)
            events = self._prune_minute_window(norm, now_mono)
            used_rpm = len(events)
            used_tpm = sum(tok for _, tok in events)
            if used_rpm + 1 > max(1, int(lim.rpm * keep_ratio)):
                return False
            if used_tpm + estimated_tokens > max(estimated_tokens, int(lim.tpm * keep_ratio)):
                return False

        # 3. Check shared daily usage file (RPD / TPD) via inode/mtime-keyed cache
        today = _utc_day_str(now_wall)
        try:
            providers = self._get_daily_providers_cached(today)
            p_stats = providers.get(norm, {"requests": 0, "tokens": 0})
            used_rpd = int(p_stats.get("requests", 0))
            used_tpd = int(p_stats.get("tokens", 0))
            if used_rpd + 1 > max(1, int(lim.rpd * keep_ratio)):
                return False
            if used_tpd + estimated_tokens > max(estimated_tokens, int(lim.tpd * keep_ratio)):
                return False
        except Exception as exc:
            logger.debug("FileLock read skipped in has_capacity: %s", exc)

        return True

    def record_usage(
        self,
        provider: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        headers: dict[str, str] | None = None,
    ) -> None:
        """
        Record a completed (or hedged) API call in the minute bucket, update live
        header overrides, and atomically increment `%APPDATA%\\PromptCore\\usage.json`.
        """
        norm = provider.strip().lower()
        total_tokens = max(1, input_tokens + output_tokens)
        now_mono = time.monotonic()
        now_wall = time.time()

        with self._mem_lock:
            events = self._prune_minute_window(norm, now_mono)
            events.append((now_mono, total_tokens))

            if headers:
                lim = self.limits.get(norm, ProviderLimits())
                rem_rpm = _parse_int_header(headers, "x-ratelimit-remaining-requests-minute")
                rem_rpd = _parse_int_header(headers, "x-ratelimit-remaining-requests-day")
                generic_req = _parse_int_header(headers, "x-ratelimit-remaining-requests")
                if generic_req is not None and rem_rpm is None and rem_rpd is None:
                    limit_req = _parse_int_header(headers, "x-ratelimit-limit-requests")
                    reset_req_s = _parse_duration_seconds(
                        headers.get("x-ratelimit-reset-requests"),
                        now_ts=now_wall,
                    )
                    is_daily_header = (
                        norm == "groq"
                        or (reset_req_s is not None and reset_req_s > 120.0)
                        or (limit_req is not None and limit_req > lim.rpm * 2)
                        or generic_req > lim.rpm
                    )
                    if is_daily_header:
                        rem_rpd = generic_req
                    else:
                        rem_rpm = generic_req

                rem_tpm = _parse_int_header(headers, "x-ratelimit-remaining-tokens-minute")
                rem_tpd = _parse_int_header(headers, "x-ratelimit-remaining-tokens-day")
                generic_tok = _parse_int_header(headers, "x-ratelimit-remaining-tokens")
                if generic_tok is not None and rem_tpm is None and rem_tpd is None:
                    limit_tok = _parse_int_header(headers, "x-ratelimit-limit-tokens")
                    reset_tok_s = _parse_duration_seconds(
                        headers.get("x-ratelimit-reset-tokens"),
                        now_ts=now_wall,
                    )
                    is_daily_tok = (
                        (reset_tok_s is not None and reset_tok_s > 120.0)
                        or (limit_tok is not None and limit_tok > lim.tpm * 2)
                        or generic_tok > lim.tpm
                    )
                    if is_daily_tok:
                        rem_tpd = generic_tok
                    else:
                        rem_tpm = generic_tok

                if any(v is not None for v in (rem_rpm, rem_rpd, rem_tpm, rem_tpd)):
                    self._header_overrides[norm] = (now_mono, rem_rpm, rem_rpd, rem_tpm, rem_tpd)

        today = _utc_day_str(now_wall)
        try:
            with self._file_lock:
                data = self._read_usage_disk(today)
                p_entry = data["providers"].setdefault(
                    norm,
                    {"requests": 0, "tokens": 0, "models": {}},
                )
                p_entry["requests"] = int(p_entry.get("requests", 0)) + 1
                p_entry["tokens"] = int(p_entry.get("tokens", 0)) + total_tokens
                models_map = p_entry.setdefault("models", {})
                m_entry = models_map.setdefault(model, {"requests": 0, "tokens": 0})
                m_entry["requests"] = int(m_entry.get("requests", 0)) + 1
                m_entry["tokens"] = int(m_entry.get("tokens", 0)) + total_tokens
                self._write_usage_disk(data)
                fresh_sig = self._stat_sig()
                providers_copy = dict(data.get("providers", {}))
                with self._mem_lock:
                    self._daily_cache_day = today
                    self._daily_cache_sig = fresh_sig
                    self._daily_cache_providers = providers_copy
        except Exception as exc:
            logger.warning("Failed to update shared usage.json: %s", exc)

    def get_daily_summary(self) -> dict[str, dict[str, Any]]:
        """Return today's usage per provider for the system tray menu (Task 5.2)."""
        today = _utc_day_str()
        try:
            with self._file_lock:
                data = self._read_usage_disk(today)
                return dict(data.get("providers", {}))
        except Exception:
            return {}