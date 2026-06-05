from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional
import uuid

from agents.domain.catalog import AGENT_LINE_ITEMS, normalize_agent_ids
from agents.domain.reports import agent_reports, safe_ratio_value, to_float
from agents.domain.agents import AGENT_REGISTRY
from agents.domain.orchestrator import run_agents as orchestrator_run_agents
from storage.manager import StorageManager


FetchCompanyFacts = Callable[[str], Dict[str, Any]]
FetchFinancialMetrics = Callable[[str, date, str, int], Dict[str, Any]]
FetchLineItems = Callable[[str, date, str, int, List[str]], Dict[str, Any]]
FetchMarketCap = Callable[[str, date], Dict[str, Any]]
FetchPriceBars = Callable[[str, date, date], Dict[str, Any]]


def build_agent_snapshot(
    symbol: str,
    end_value: date,
    period: str,
    fetch_company_facts: FetchCompanyFacts,
    fetch_financial_metrics: FetchFinancialMetrics,
    fetch_line_items: FetchLineItems,
    fetch_market_cap: FetchMarketCap,
    fetch_price_bars: FetchPriceBars,
) -> Dict[str, Any]:
    facts_payload = fetch_company_facts(symbol)
    metrics_payload = fetch_financial_metrics(symbol, end_value, period, 1)
    line_payload = fetch_line_items(symbol, end_value, period, 1, list(AGENT_LINE_ITEMS))
    market_cap_payload = fetch_market_cap(symbol, end_value)
    bars_payload = fetch_price_bars(symbol, end_value - timedelta(days=30), end_value)

    company_facts = dict(facts_payload.get("row") or {})
    metrics_row = (metrics_payload.get("rows") or [{}])[0] if metrics_payload.get("rows") else {}
    line_row = (line_payload.get("rows") or [{}])[0] if line_payload.get("rows") else {}
    price_rows = list(bars_payload.get("rows") or [])
    latest_close = to_float(price_rows[-1].get("close")) if price_rows else 0.0
    first_close = to_float(price_rows[0].get("close")) if price_rows else 0.0
    trailing_return = safe_ratio_value(latest_close - first_close, first_close) if price_rows else 0.0

    return {
        "ticker": symbol,
        "end_date": end_value.isoformat(),
        "period": period,
        "company_facts": company_facts,
        "metrics": metrics_row,
        "line_items": line_row,
        "market_cap": to_float(market_cap_payload.get("value")),
        "price_bars": price_rows,
        "latest_close": latest_close,
        "trailing_30d_return": trailing_return,
        "sources": {
            "company_facts": facts_payload.get("source", "unknown"),
            "financial_metrics": metrics_payload.get("source", "unknown"),
            "line_items": line_payload.get("source", "unknown"),
            "market_cap": market_cap_payload.get("source", "unknown"),
            "price_bars": bars_payload.get("source", "unknown"),
        },
    }


def agent_message(role: str, content: str, agent_id: str = "") -> Dict[str, Any]:
    return {
        "role": str(role or "assistant"),
        "agent_id": str(agent_id or ""),
        "content": str(content or "").strip(),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }


def agent_report_message(report: Dict[str, Any]) -> Dict[str, Any]:
    reasoning = " ".join(str(item).strip() for item in report.get("reasoning") or [] if str(item).strip())
    content = str(report.get("summary") or "").strip()
    if reasoning:
        content = f"{content} {reasoning}".strip()
    return agent_message("assistant", content, str(report.get("agent_id") or ""))


def agent_run_record_payload(run_record: Dict[str, Any]) -> Dict[str, Any]:
    reports = list(run_record.get("reports") or [])
    messages = list(run_record.get("messages") or [])
    return {
        "run_id": run_record.get("run_id", ""),
        "ticker": run_record.get("ticker", ""),
        "end_date": run_record.get("end_date", ""),
        "selected_agents": list(run_record.get("selected_agents") or []),
        "question": run_record.get("question", ""),
        "title": run_record.get("title") or f"{run_record.get('ticker', '')} agent run",
        "created_at": run_record.get("created_at", ""),
        "updated_at": run_record.get("updated_at", ""),
        "coverage": dict(run_record.get("coverage") or {}),
        "reports": reports,
        "messages": messages,
        "message_count": len(messages),
    }


def agent_run_summary(run_record: Dict[str, Any]) -> Dict[str, Any]:
    payload = agent_run_record_payload(run_record)
    return {
        "run_id": payload["run_id"],
        "ticker": payload["ticker"],
        "title": payload["title"],
        "end_date": payload["end_date"],
        "selected_agents": payload["selected_agents"],
        "updated_at": payload["updated_at"],
        "message_count": payload["message_count"],
        "latest_question": payload["question"],
    }


def run_agent(
    storage: StorageManager,
    symbol: str,
    end_value: date,
    period: str,
    selected_agents: Optional[List[str]],
    user_question: str,
    run_id: str,
    fetch_company_facts: FetchCompanyFacts,
    fetch_financial_metrics: FetchFinancialMetrics,
    fetch_line_items: FetchLineItems,
    fetch_market_cap: FetchMarketCap,
    fetch_price_bars: FetchPriceBars,
) -> Dict[str, Any]:
    agent_ids = normalize_agent_ids(selected_agents)
    existing_run = storage.load_agent_run(str(run_id or "")) if run_id else {}
    snapshot = build_agent_snapshot(
        symbol,
        end_value,
        period,
        fetch_company_facts,
        fetch_financial_metrics,
        fetch_line_items,
        fetch_market_cap,
        fetch_price_bars,
    )
    reports = _run_agent_reports(
        snapshot,
        agent_ids,
        str(user_question or ""),
        fetch_company_facts=fetch_company_facts,
        fetch_financial_metrics=fetch_financial_metrics,
        fetch_line_items=fetch_line_items,
        fetch_market_cap=fetch_market_cap,
        fetch_price_bars=fetch_price_bars,
    )
    messages = list(existing_run.get("messages") or [])
    question_text = str(user_question or "").strip()
    if question_text:
        messages.append(agent_message("user", question_text))
    messages.extend(agent_report_message(report) for report in reports)
    current_run_id = str(existing_run.get("run_id") or run_id or uuid.uuid4())
    created_at = str(existing_run.get("created_at") or datetime.now().isoformat(timespec="seconds"))
    updated_at = datetime.now().isoformat(timespec="seconds")
    run_record = {
        "run_id": current_run_id,
        "ticker": symbol,
        "end_date": end_value.isoformat(),
        "selected_agents": agent_ids,
        "question": question_text,
        "title": f"{symbol} | {', '.join(agent_ids)}",
        "created_at": created_at,
        "updated_at": updated_at,
        "coverage": {
            "company_name": snapshot["company_facts"].get("name", ""),
            "market_cap": snapshot["market_cap"],
            "latest_close": snapshot["latest_close"],
            "trailing_30d_return": snapshot["trailing_30d_return"],
            "sources": snapshot["sources"],
        },
        "reports": reports,
        "messages": messages,
    }
    storage.save_agent_run(run_record)
    return run_record


def _run_agent_reports(
    snapshot: Dict[str, Any],
    agent_ids: List[str],
    user_question: str,
    *,
    fetch_company_facts: Optional[Callable] = None,
    fetch_financial_metrics: Optional[Callable] = None,
    fetch_line_items: Optional[Callable] = None,
    fetch_market_cap: Optional[Callable] = None,
    fetch_price_bars: Optional[Callable] = None,
) -> List[Dict[str, Any]]:
    """Run agents: use the new per-agent runner for ported agents,
    fall back to the old monolithic agent_reports for the rest."""
    from datetime import date as date_cls

    # split
    new_ids = [aid for aid in agent_ids if aid in AGENT_REGISTRY]
    old_ids = [aid for aid in agent_ids if aid not in AGENT_REGISTRY]

    reports: List[Dict[str, Any]] = []

    # ── new orchestrator path ──
    if new_ids:
        end_date_parsed = date_cls.fromisoformat(snapshot["end_date"])
        new_reports = orchestrator_run_agents(
            symbol=snapshot["ticker"],
            end_date=end_date_parsed,
            period=snapshot.get("period", "annual"),
            selected_agents=new_ids,
            snapshot=snapshot,
            fetch_financial_metrics=fetch_financial_metrics,
            fetch_line_items=fetch_line_items,
            fetch_market_cap=fetch_market_cap,
            fetch_company_facts=fetch_company_facts,
            fetch_price_bars=fetch_price_bars,
        )
        reports.extend(new_reports)

    # ── old monolithic path (fallback) ──
    if old_ids:
        old_reports = agent_reports(snapshot, old_ids, user_question)
        reports.extend(old_reports)

    # reorder to match original agent_ids order
    ordered = []
    for aid in agent_ids:
        for rep in reports:
            if rep.get("agent_id") == aid:
                ordered.append(rep)
                break
    return ordered