"""Agent orchestrator — runs skill-driven agents and combines results.

Execution pattern:
  1. Build a snapshot of current data for each ticker
  2. Instantiate AgentContext with data + fetch helpers
  3. Dispatch to each agent's run(ctx) function
  4. Collect reports and return combined result
"""

from datetime import date
from typing import Any, Callable, Dict, List, Optional

from agents.domain.agents.base import AgentContext
from agents.domain.agents import AGENT_REGISTRY
from agents.domain.catalog import normalize_agent_ids


def run_agents(
    *,
    symbol: str,
    end_date: date,
    period: str,
    selected_agents: Optional[List[str]],
    snapshot: Dict[str, Any],
    user_question: str = "",
    conversation: Optional[List[Dict[str, Any]]] = None,
    fetch_financial_metrics: Optional[Callable] = None,
    fetch_line_items: Optional[Callable] = None,
    fetch_market_cap: Optional[Callable] = None,
    fetch_company_facts: Optional[Callable] = None,
    fetch_price_bars: Optional[Callable] = None,
) -> List[Dict[str, Any]]:
    """Run each selected agent and return a list of report dicts.

    Only agents that exist in AGENT_REGISTRY are run. Agents not yet ported
    to the new architecture are silently skipped.
    """
    agent_ids = normalize_agent_ids(selected_agents)
    ctx = AgentContext(
        symbol=symbol,
        end_date=end_date,
        period=period,
        user_question=str(user_question or ""),
        conversation=list(conversation or []),
        snapshot=snapshot,
        fetch_financial_metrics=fetch_financial_metrics,
        fetch_line_items=fetch_line_items,
        fetch_market_cap=fetch_market_cap,
        fetch_company_facts=fetch_company_facts,
        fetch_price_bars=fetch_price_bars,
    )

    reports: List[Dict[str, Any]] = []
    for agent_id in agent_ids:
        runner = AGENT_REGISTRY.get(agent_id)
        if runner is None:
            # Agent not yet ported — skip (or fall back to old impl later)
            continue
        report = runner(ctx)
        reports.append(report)

    return reports
