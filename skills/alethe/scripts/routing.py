"""Choose among eligible providers by lead family and quota headroom."""

import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota


TIE_POINTS: float = 5.0


def lead_family(env: Mapping[str, str], policy: Mapping[str, Any],
                available: Sequence[str]) -> Optional[str]:
    """Detect the lead's provider, considering only available providers."""
    explicit = policy.get("leadProvider")
    if explicit in available:
        return explicit
    if ("claude" in available
            and (env.get("CLAUDECODE") == "1"
                 or any(key.startswith("CLAUDE_CODE_") for key in env))):
        return "claude"
    if "codex" in available and any(key.startswith("CODEX_") for key in env):
        return "codex"
    if ("agy" in available
            and any(key.startswith(("ANTIGRAVITY_", "AGY_")) for key in env)):
        return "agy"
    return next((p for p in policy.get("providerOrder", []) if p in available), None)


def pick_provider(candidates: Sequence[str], usage: Mapping[str, Any],
                  first_choice: Sequence[str], tie_order: Sequence[str]
                  ) -> Tuple[Optional[str], str, Optional[float]]:
    """Route prefiltered candidates, excluding blocked quota readings."""
    threshold = usage["criticalThreshold"]
    readings = usage["providers"]
    headrooms = {}
    for provider in candidates:
        reading = readings.get(provider)
        if reading and reading.get("blocked"):
            continue
        headrooms[provider] = quota.headroom(reading, threshold)

    for provider in first_choice:
        h = headrooms.get(provider)
        if h is not None and h > 0:
            return provider, f"{provider} first choice with {h:g} pts of headroom", h

    priority = {}
    for provider in [*first_choice, *tie_order]:
        if provider not in priority:
            priority[provider] = len(priority)
    ordered = sorted(headrooms, key=lambda p: priority.get(p, len(priority)))
    positive = [p for p in ordered if headrooms[p] is not None and headrooms[p] > 0]
    if positive:
        most = max(headrooms[p] for p in positive)
        provider = next(p for p in positive if most - headrooms[p] < TIE_POINTS)
        h = headrooms[provider]
        reason = f"{provider} has the most headroom ({h:g} pts)"
        for first in first_choice:
            first_h = headrooms.get(first)
            if first_h is not None and first_h <= 0:
                reason = f"{first} past {threshold:g}%; " + reason
                break
        return provider, reason, h

    for provider in ordered:
        if headrooms[provider] is None:
            return provider, f"{provider} quota unknown; no provider has fresh headroom", None

    if headrooms:
        provider = max(headrooms, key=headrooms.get)
        h = headrooms[provider]
        return provider, f"{provider} past {threshold:g}% but least used ({h:g} pts)", h

    stop = usage["stopAt"]
    return None, f"all candidates at or past {stop:g}%", None
