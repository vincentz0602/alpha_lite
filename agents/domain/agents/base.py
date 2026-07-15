"""Base agent protocol — every agent file exports a consistent interface.

Each agent:
  * has a Pydantic signal model
  * accepts a snapshot dict plus optional fetch helpers
  * returns a standardized report dict
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from datetime import date


# ── Agent input context ───────────────────────────────────────────────────

@dataclass
class AgentContext:
    """All the data + fetch helpers an agent may need.

    The *snapshot* carries the 1-period summary built by build_agent_snapshot().
    Agents that need multi-period data can use the fetch_* callables to pull
    additional history (e.g. 10 periods for trend analysis).
    """
    symbol: str
    end_date: date
    period: str = "annual"
    user_question: str = ""
    conversation: List[Dict[str, Any]] = field(default_factory=list)

    # ── 1-period snapshot (populated by the orchestrator) ──
    snapshot: Dict[str, Any] = field(default_factory=dict)

    # ── Optional fetch helpers for multi-period data ──
    fetch_financial_metrics: Optional[Callable] = None
    fetch_line_items: Optional[Callable] = None
    fetch_market_cap: Optional[Callable] = None
    fetch_company_facts: Optional[Callable] = None
    fetch_price_bars: Optional[Callable] = None


# ── Report contract ───────────────────────────────────────────────────────

# Every agent MUST return a dict matching this shape:
#
# {
#     "agent_id": str,          # e.g. "value_research"
#     "agent_name": str,        # e.g. "Value Research"
#     "signal": str,            # "bullish" | "bearish" | "neutral"
#     "confidence": float,      # 0.0 – 1.0  (or 0–100 depending on agent)
#     "summary": str,           # one-line natural-language summary
#     "question_context": str,  # user's question echoed back
#     "reasoning": List[str],   # bullet-point reasons
#     "data_points": Dict[str, Any],  # key metrics used
# }
