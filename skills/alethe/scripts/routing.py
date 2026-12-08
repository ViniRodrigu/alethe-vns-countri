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


def spare_lead_choices(policy: Mapping[str, Any], lead: Optional[str],
                       role_providers: Sequence[str] = ()
                       ) -> Tuple[Sequence[str], Sequence[str]]:
    """Return (first_choice, last_resort) for pick_provider."""
    if policy.get("spareLead") and lead:
        return [p for p in role_providers if p != lead], (lead,)
    first_choice = list(role_providers) if role_providers else ([lead] if lead else [])
    return first_choice, ()


def pick_provider(candidates: Sequence[str], usage: Mapping[str, Any],
                  first_choice: Sequence[str], tie_order: Sequence[str],
                  last_resort: Sequence[str] = ()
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

    last_set = set(last_resort)
    spared = next((p for p in last_resort if headrooms.get(p) is not None and headrooms[p] > 0), None)

    def with_spared(reason: str) -> str:
        return f"{spared} spared (spareLead); {reason}" if spared else reason

    for provider in first_choice:
        if provider in last_set:
            continue
        h = headrooms.get(provider)
        if h is not None and h > 0:
            return provider, with_spared(f"{provider} first choice with {h:g} pts of headroom"), h

    priority = {}
    for provider in [*first_choice, *tie_order]:
        if provider not in priority:
            priority[provider] = len(priority)
    ordered = sorted(headrooms, key=lambda p: priority.get(p, len(priority)))
    positive = [p for p in ordered if p not in last_set and headrooms[p] is not None and headrooms[p] > 0]
    if positive:
        most = max(headrooms[p] for p in positive)
        provider = next(p for p in positive if most - headrooms[p] < TIE_POINTS)
        h = headrooms[provider]
        reason = f"{provider} has the most headroom ({h:g} pts)"
        for first in first_choice:
            if first in last_set:
                continue
            first_h = headrooms.get(first)
            if first_h is not None and first_h <= 0:
                reason = f"{first} past {threshold:g}%; " + reason
                break
        return provider, with_spared(reason), h

    if last_set:
        lr_positive = [p for p in ordered if p in last_set and headrooms[p] is not None and headrooms[p] > 0]
        if lr_positive:
            most = max(headrooms[p] for p in lr_positive)
            provider = next(p for p in lr_positive if most - headrooms[p] < TIE_POINTS)
            h = headrooms[provider]
            return provider, f"{provider} used as last resort (spareLead): {h:g} pts of headroom", h

    fallback_order = [p for p in ordered if p not in last_set] + [p for p in ordered if p in last_set]
    for provider in fallback_order:
        if headrooms[provider] is None:
            reason = f"{provider} quota unknown; no provider has fresh headroom"
            if provider in last_set:
                reason = f"{provider} used as last resort (spareLead): {reason}"
            return provider, reason, None

    non_last = {p: h for p, h in headrooms.items() if p not in last_set}
    pool = non_last or headrooms
    if pool:
        provider = max(pool, key=pool.get)
        h = pool[provider]
        reason = f"{provider} past {threshold:g}% but least used ({h:g} pts)"
        if provider in last_set:
            reason = f"{provider} used as last resort (spareLead): {reason}"
        return provider, reason, h

    stop = usage["stopAt"]
    return None, f"all candidates at or past {stop:g}%", None
