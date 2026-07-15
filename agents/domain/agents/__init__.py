"""Agent module registry — maps agent_id to a run(ctx) callable.

Each agent file exports an entry point that accepts state/context and returns
a standardized report dict.

New agents are registered here so the orchestrator can discover them.
"""

from typing import Any, Callable, Dict

from agents.domain.agents import value_research

# ── registry: agent_id → run(context) → report dict ──
AGENT_REGISTRY: Dict[str, Callable[..., Dict[str, Any]]] = {
    "value_research": value_research.run,
}
