from typing import Dict, List, Optional


AGENT_CATALOG = {
    "value_research": {
        "label": "Value Research",
        "description": "Run auditable financial-strength, capital-efficiency, intrinsic-value, counter-thesis, and validation skills, then synthesize with DeepSeek.",
        "skills": [
            "business_model",
            "operating_trends",
            "financial_strength",
            "capital_efficiency",
            "intrinsic_value",
            "counter_thesis",
            "result_validation",
        ],
        "model": "deepseek-chat",
    },
}

AGENT_DEFAULT_IDS = ("value_research",)

AGENT_LINE_ITEMS = (
    "revenue",
    "net_income",
    "free_cash_flow",
    "operating_cash_flow",
    "operating_income",
    "gross_margin",
    "operating_margin",
    "capital_expenditure",
    "cash_and_equivalents",
    "total_debt",
    "shareholders_equity",
    "total_assets",
    "total_liabilities",
    "current_assets",
    "current_liabilities",
    "earnings_per_share",
    "outstanding_shares",
    "interest_expense",
    "issuance_or_purchase_of_equity_shares",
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
