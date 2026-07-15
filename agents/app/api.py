from datetime import date
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from agents.domain.catalog import supported_agents
from agents.domain.prompts import get_all_prompts, get_prompt
from agents.domain.service import agent_run_record_payload, agent_run_summary, run_agent
from agents.domain.skills import supported_value_research_skills
from storage.manager import StorageManager


class AgentRunRequest(BaseModel):
    run_id: Optional[str] = None
    ticker: str
    end_date: Optional[str] = None
    period: str = "annual"
    selected_agents: Optional[List[str]] = None
    user_question: Optional[str] = ""


class AgentApiDependencies:
    def __init__(self):
        self.storage_provider: Optional[Callable[[], StorageManager]] = None
        self.ensure_runtime: Optional[Callable[[], None]] = None
        self.runtime_payload: Optional[Callable[[], Dict[str, Any]]] = None
        self.normalize_symbol: Optional[Callable[[str], str]] = None
        self.parse_date: Optional[Callable[[str, str], date]] = None
        self.fetch_company_facts = None
        self.fetch_financial_metrics = None
        self.fetch_line_items = None
        self.fetch_market_cap = None
        self.fetch_price_bars = None


router = APIRouter()
_deps = AgentApiDependencies()


def configure_agent_api(
    *,
    storage_provider: Callable[[], StorageManager],
    ensure_runtime: Callable[[], None],
    runtime_payload: Callable[[], Dict[str, Any]],
    normalize_symbol: Callable[[str], str],
    parse_date: Callable[[str, str], date],
    fetch_company_facts,
    fetch_financial_metrics,
    fetch_line_items,
    fetch_market_cap,
    fetch_price_bars,
) -> None:
    _deps.storage_provider = storage_provider
    _deps.ensure_runtime = ensure_runtime
    _deps.runtime_payload = runtime_payload
    _deps.normalize_symbol = normalize_symbol
    _deps.parse_date = parse_date
    _deps.fetch_company_facts = fetch_company_facts
    _deps.fetch_financial_metrics = fetch_financial_metrics
    _deps.fetch_line_items = fetch_line_items
    _deps.fetch_market_cap = fetch_market_cap
    _deps.fetch_price_bars = fetch_price_bars


def _storage() -> StorageManager:
    if _deps.storage_provider is None:
        raise HTTPException(status_code=500, detail="agent api is not configured")
    storage = _deps.storage_provider()
    if storage is None:
        raise HTTPException(status_code=500, detail="storage is not configured")
    return storage


def _ensure_runtime() -> None:
    if _deps.ensure_runtime is None:
        raise HTTPException(status_code=500, detail="agent runtime is not configured")
    _deps.ensure_runtime()


def _agent_health_payload() -> Dict[str, Any]:
    _ensure_runtime()
    runtime = _deps.runtime_payload() if _deps.runtime_payload else {}
    return {
        "runtime": runtime,
        "blocked_inputs": ["insider_trades", "company_news"],
        "supported_agents": supported_agents(),
        "supported_skills": supported_value_research_skills(),
        "provider_inputs": {
            "price_bars": True,
            "financial_metrics": True,
            "line_items": True,
            "company_facts": True,
            "market_cap": True,
            "company_news": False,
            "insider_trades": False,
        },
    }


def _load_agent_run_or_404(run_id: str) -> Dict[str, Any]:
    run_record = _storage().load_agent_run(run_id)
    if not run_record:
        raise HTTPException(status_code=404, detail="agent run not found")
    return run_record


@router.get("/api/agent/health")
def get_agent_health():
    return {"status": "success", "data": _agent_health_payload()}


@router.get("/api/agent/prompts")
def get_agent_prompts():
    """Return all agent prompt definitions for online browsing (debug UI)."""
    return {"status": "success", "data": get_all_prompts()}


@router.get("/api/agent/skills")
def get_agent_skills():
    """Return the deterministic skills available to composite agents."""
    return {"status": "success", "data": supported_value_research_skills()}


@router.get("/api/agent/prompts/{agent_id}")
def get_agent_prompt(agent_id: str):
    """Return a single agent's prompt definition by agent_id."""
    prompt = get_prompt(agent_id)
    if not prompt:
        raise HTTPException(status_code=404, detail="agent prompt not found")
    return {"status": "success", "data": prompt}


@router.get("/api/agent/runs")
def get_agent_runs(limit: int = 20):
    _ensure_runtime()
    rows = _storage().load_agent_runs(limit=max(min(int(limit or 20), 100), 1))
    return {"status": "success", "data": [agent_run_summary(row) for row in rows]}


@router.get("/api/agent/runs/{run_id}")
def get_agent_run(run_id: str):
    _ensure_runtime()
    run_record = _load_agent_run_or_404(run_id)
    return {"status": "success", "data": agent_run_record_payload(run_record)}


@router.post("/api/agent/run")
def run_agent_mvp(payload: AgentRunRequest):
    _ensure_runtime()
    if _deps.normalize_symbol is None or _deps.parse_date is None:
        raise HTTPException(status_code=500, detail="agent api is not configured")
    normalized_symbol = _deps.normalize_symbol(str(payload.ticker or "").strip().upper())
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="ticker is required")
    end_value = _deps.parse_date(payload.end_date or date.today().isoformat(), "end_date")
    run_record = run_agent(
        _storage(),
        normalized_symbol,
        end_value,
        str(payload.period or "annual").strip().lower() or "annual",
        payload.selected_agents,
        str(payload.user_question or ""),
        str(payload.run_id or ""),
        _deps.fetch_company_facts,
        _deps.fetch_financial_metrics,
        _deps.fetch_line_items,
        _deps.fetch_market_cap,
        _deps.fetch_price_bars,
    )
    return {"status": "success", "data": agent_run_record_payload(run_record)}
