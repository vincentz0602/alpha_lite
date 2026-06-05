"""Agent module registry — maps agent_id → run(ctx) callable.

Mirrors ai-hedge-fund's pattern where each agent file exports a main
entry-point that accepts state/context and returns a report dict.

New agents are registered here so the orchestrator can discover them.
"""

from typing import Any, Callable, Dict

from agents.domain.agents import warren_buffett

# ── registry: agent_id → run(context) → report dict ──
AGENT_REGISTRY: Dict[str, Callable[..., Dict[str, Any]]] = {
    "warren_buffett": warren_buffett.run,
    # TODO: add remaining agents:
    # "valuation":     valuation.run,
    # "fundamentals":  fundamentals.run,
    # "ben_graham":    ben_graham.run,
}
