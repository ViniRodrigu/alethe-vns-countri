"""Quota headroom and lock-protected refresh of stale provider readings."""

import os
import json
import math
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


MAIN_WINDOWS: Tuple[str, ...] = ("5h", "week", "month")


def weighted_tokens(usage: Mapping[str, Any], cache_weight: float = 0.1) -> float:
    """Quota projection units, including discounted cached input."""
    return sum(usage.get(key, 0) for key in ("inputTokens", "cacheWriteTokens", "outputTokens")) + usage.get("cacheReadTokens", 0) * cache_weight


def headroom(reading: Optional[dict], threshold: float) -> Optional[float]:
    """Return room below the threshold in the most-used main window."""
    if not reading or reading.get("missing") or reading.get("stale"):
        return None
    windows = reading.get("windows", {})
    used = [0 if windows[name].get("reset") else windows[name]["usedPercent"]
            for name in MAIN_WINDOWS if name in windows]
    return threshold - max(used) if used else None


def stale_providers(readings: dict, installed: Sequence[str],
                    max_age_min: float = 15) -> List[str]:
    """List installed providers needing a reading, in installation order."""
    stale = []
    for provider in installed:
        reading = readings.get(provider)
        if (not reading or reading.get("missing")
                or reading.get("ageMinutes") is None
                or reading["ageMinutes"] > max_age_min):
            stale.append(provider)
    return stale


def refresh_stale(readings: dict, installed: Sequence[str],
                  probes: Mapping[str, Callable[[], Any]], lock_dir: Path,
                  max_age_min: float = 15, lock_ttl_s: float = 300,
                  now: Optional[float] = None) -> Dict[str, str]:
    """Refresh stale providers, isolating probe failures and active locks."""
    results = {}
    current_time = now if now is not None else time.time()
    for provider in stale_providers(readings, installed, max_age_min):
        if provider not in probes:
            results[provider] = "no-probe"
            continue
        lock = lock_dir / f"alethe-usage.{provider}.probe.lock"
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    if current_time - lock.stat().st_mtime <= lock_ttl_s:
                        results[provider] = "skipped-locked"
                        break
                    lock.unlink()
                except FileNotFoundError:
                    pass  # Another refresher released the lock; retry acquisition.
                continue
            try:
                os.close(fd)
                probes[provider]()
                results[provider] = "refreshed"
            except Exception as exc:
                results[provider] = f"error: {exc}"
            finally:
                lock.unlink(missing_ok=True)
            break
    return results


def monthly_spend(lines: Iterable[str], month: str) -> Dict[str, float]:
    """Sum valid ledger entries for the requested YYYY-MM, ignoring damaged lines."""
    spend: Dict[str, float] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        provider, at, usd = entry.get("provider"), entry.get("at"), entry.get("usd")
        if (not isinstance(provider, str) or not provider or not isinstance(at, str)
                or not at.startswith(month) or type(usd) not in (int, float)
                or not math.isfinite(usd) or usd < 0):
            continue
        spend[provider] = spend.get(provider, 0.0) + usd
    return spend


def monthly_blocked(spend: Mapping[str, float], caps: Mapping[str, float],
                    billing: Mapping[str, str]) -> List[str]:
    """Only API billing can exhaust a monthly USD cap; missing billing is subscription."""
    return sorted(provider for provider, cap in caps.items()
                  if billing.get(provider, "subscription") == "api" and spend.get(provider, 0) >= cap)
