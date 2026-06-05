from typing import Dict, List, Optional


AGENT_CATALOG = {
    "valuation": {
        "label": "Valuation",
        "description": "Look at valuation multiples, free cash flow yield, and market-cap context.",
    },
    "fundamentals": {
        "label": "Fundamentals",
        "description": "Review profitability, leverage, liquidity, and growth quality.",
    },
    "ben_graham": {
        "label": "Ben Graham",
        "description": "Check balance-sheet strength and basic margin-of-safety rules.",
    },
    "warren_buffett": {
        "label": "Warren Buffett",
        "description": "Favor durable returns on capital, cash generation, and conservative leverage.",
    },
}

AGENT_DEFAULT_IDS = ("valuation", "fundamentals", "ben_graham", "warren_buffett")

AGENT_LINE_ITEMS = (
    "revenue",
    "net_income",
    "free_cash_flow",
    "cash_and_equivalents",
    "total_debt",
    "shareholders_equity",
    "current_assets",
    "current_liabilities",
    "earnings_per_share",
)


def normalize_agent_ids(agent_ids: Optional[List[str]]) -> List[str]:
    normalized: List[str] = []
    for agent_id in agent_ids or list(AGENT_DEFAULT_IDS):
        key = str(agent_id or "").strip().lower()
        if key in AGENT_CATALOG and key not in normalized:
            normalized.append(key)
    if not normalized:
        normalized = list(AGENT_DEFAULT_IDS)
    return normalized


def supported_agents() -> List[Dict[str, object]]:
    return [
        {"id": agent_id, **meta}
        for agent_id, meta in AGENT_CATALOG.items()
    ]