from __future__ import annotations

from sub_auto_router.models import Candidate

# Orca's model-aware launch transports support these agent IDs. Kimi remains
# available via subscription exec even when Orca cannot honor its model.
ORCA_AGENTS = frozenset({"codex", "claude", "grok", "antigravity"})


def orca_parameters(candidate: Candidate) -> dict[str, str] | None:
    if candidate.provider not in ORCA_AGENTS:
        return None
    params = {"agent": candidate.provider, "model": candidate.model}
    if candidate.reasoning_effort:
        params["effort"] = candidate.reasoning_effort
    return params
