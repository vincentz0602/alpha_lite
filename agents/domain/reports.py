from typing import Any, Dict, List

from agents.domain.catalog import AGENT_CATALOG
from agents.domain.shared import to_float, safe_ratio_value, agent_signal_from_score, agent_summary_text


def _valuation_agent_report(snapshot: Dict[str, Any], user_question: str) -> Dict[str, Any]:
    metrics = snapshot["metrics"]
    market_cap = snapshot["market_cap"]
    line_items = snapshot["line_items"]
    pe = to_float(metrics.get("price_to_earnings_ratio"))
    fcf_yield = to_float(metrics.get("free_cash_flow_yield"))
    pb = to_float(metrics.get("price_to_book_ratio"))
    score = 0.0
    reasons: List[str] = []

    if 0 < pe <= 18:
        score += 1.0
        reasons.append(f"P/E {pe:.2f} is still in a conservative range.")
    elif 18 < pe <= 28:
        reasons.append(f"P/E {pe:.2f} is acceptable but not obviously cheap.")
    elif pe > 28:
        score -= 1.0
        reasons.append(f"P/E {pe:.2f} leaves less valuation room for error.")

    if fcf_yield >= 0.04:
        score += 1.0
        reasons.append(f"Free cash flow yield at {fcf_yield:.2%} supports valuation quality.")
    elif 0 < fcf_yield < 0.02:
        score -= 1.0
        reasons.append(f"Free cash flow yield at {fcf_yield:.2%} is thin for a valuation-led case.")

    if 0 < pb <= 3:
        score += 0.5
        reasons.append(f"Price-to-book at {pb:.2f} is not stretched.")
    elif pb > 6:
        score -= 0.5
        reasons.append(f"Price-to-book at {pb:.2f} implies a premium valuation regime.")

    if market_cap > 0 and to_float(line_items.get("free_cash_flow")) > 0:
        implied_fcf_yield = safe_ratio_value(line_items.get("free_cash_flow"), market_cap)
        reasons.append(f"Latest free cash flow implies roughly {implied_fcf_yield:.2%} on current market cap.")

    signal_payload = agent_signal_from_score(score)
    return {
        "agent_id": "valuation",
        "agent_name": AGENT_CATALOG["valuation"]["label"],
        **signal_payload,
        "summary": agent_summary_text(AGENT_CATALOG["valuation"]["label"], signal_payload["signal"], snapshot["ticker"]),
        "question_context": str(user_question or "").strip(),
        "reasoning": reasons or ["Valuation inputs are available, but the current mix is not decisive."],
        "data_points": {
            "market_cap": market_cap,
            "price_to_earnings_ratio": pe,
            "price_to_book_ratio": pb,
            "free_cash_flow_yield": fcf_yield,
        },
    }


def _fundamentals_agent_report(snapshot: Dict[str, Any], user_question: str) -> Dict[str, Any]:
    metrics = snapshot["metrics"]
    score = 0.0
    reasons: List[str] = []
    roe = to_float(metrics.get("return_on_equity"))
    roic = to_float(metrics.get("return_on_invested_capital"))
    current_ratio = to_float(metrics.get("current_ratio"))
    debt_to_equity = to_float(metrics.get("debt_to_equity"))
    revenue_growth = to_float(metrics.get("revenue_growth"))

    if roe >= 0.12:
        score += 1.0
        reasons.append(f"ROE at {roe:.2%} points to solid equity returns.")
    elif roe > 0:
        reasons.append(f"ROE at {roe:.2%} is positive but not exceptional.")
    else:
        score -= 1.0
        reasons.append("ROE is weak or negative.")

    if roic >= 0.1:
        score += 1.0
        reasons.append(f"ROIC at {roic:.2%} supports durable capital efficiency.")
    elif roic <= 0:
        score -= 1.0
        reasons.append("ROIC is not covering capital adequately.")

    if current_ratio >= 1.5:
        score += 0.5
        reasons.append(f"Current ratio at {current_ratio:.2f} suggests manageable short-term liquidity.")
    elif 0 < current_ratio < 1.0:
        score -= 0.5
        reasons.append(f"Current ratio at {current_ratio:.2f} is tight for downside scenarios.")

    if 0 < debt_to_equity <= 1.0:
        score += 0.5
        reasons.append(f"Debt-to-equity at {debt_to_equity:.2f} looks acceptable.")
    elif debt_to_equity > 2.0:
        score -= 1.0
        reasons.append(f"Debt-to-equity at {debt_to_equity:.2f} adds leverage pressure.")

    if revenue_growth > 0.05:
        score += 1.0
        reasons.append(f"Revenue growth at {revenue_growth:.2%} confirms operating momentum.")
    elif revenue_growth < 0:
        score -= 1.0
        reasons.append(f"Revenue growth at {revenue_growth:.2%} shows contraction.")

    signal_payload = agent_signal_from_score(score)
    return {
        "agent_id": "fundamentals",
        "agent_name": AGENT_CATALOG["fundamentals"]["label"],
        **signal_payload,
        "summary": agent_summary_text(AGENT_CATALOG["fundamentals"]["label"], signal_payload["signal"], snapshot["ticker"]),
        "question_context": str(user_question or "").strip(),
        "reasoning": reasons or ["Fundamental indicators are available, but the pattern is balanced."],
        "data_points": {
            "return_on_equity": roe,
            "return_on_invested_capital": roic,
            "current_ratio": current_ratio,
            "debt_to_equity": debt_to_equity,
            "revenue_growth": revenue_growth,
        },
    }


def _ben_graham_agent_report(snapshot: Dict[str, Any], user_question: str) -> Dict[str, Any]:
    metrics = snapshot["metrics"]
    line_items = snapshot["line_items"]
    score = 0.0
    reasons: List[str] = []
    pe = to_float(metrics.get("price_to_earnings_ratio"))
    current_ratio = to_float(metrics.get("current_ratio"))
    debt_to_equity = to_float(metrics.get("debt_to_equity"))
    eps = to_float(line_items.get("earnings_per_share") or metrics.get("earnings_per_share"))
    equity = to_float(line_items.get("shareholders_equity"))

    if 0 < pe <= 15:
        score += 1.0
        reasons.append(f"P/E {pe:.2f} is close to Graham-style valuation discipline.")
    elif pe > 20:
        score -= 1.0
        reasons.append(f"P/E {pe:.2f} is rich for a strict Graham screen.")

    if current_ratio >= 1.5:
        score += 1.0
        reasons.append(f"Current ratio {current_ratio:.2f} passes a basic liquidity screen.")
    elif current_ratio > 0:
        reasons.append(f"Current ratio {current_ratio:.2f} is usable but not conservative.")

    if 0 <= debt_to_equity <= 0.5:
        score += 1.0
        reasons.append(f"Debt-to-equity {debt_to_equity:.2f} fits a balance-sheet-first approach.")
    elif debt_to_equity > 1.5:
        score -= 1.0
        reasons.append(f"Debt-to-equity {debt_to_equity:.2f} is too high for a Graham-style filter.")

    if eps > 0:
        score += 0.5
        reasons.append(f"EPS remains positive at {eps:.2f}.")
    else:
        score -= 1.0
        reasons.append("EPS is not positive, which weakens a defensive value case.")

    if equity > 0:
        score += 0.5
        reasons.append("Shareholders' equity remains positive.")

    signal_payload = agent_signal_from_score(score)
    return {
        "agent_id": "ben_graham",
        "agent_name": AGENT_CATALOG["ben_graham"]["label"],
        **signal_payload,
        "summary": agent_summary_text(AGENT_CATALOG["ben_graham"]["label"], signal_payload["signal"], snapshot["ticker"]),
        "question_context": str(user_question or "").strip(),
        "reasoning": reasons or ["Defensive value checks are mixed for this name."],
        "data_points": {
            "price_to_earnings_ratio": pe,
            "current_ratio": current_ratio,
            "debt_to_equity": debt_to_equity,
            "earnings_per_share": eps,
            "shareholders_equity": equity,
        },
    }


def _warren_buffett_agent_report(snapshot: Dict[str, Any], user_question: str) -> Dict[str, Any]:
    metrics = snapshot["metrics"]
    line_items = snapshot["line_items"]
    score = 0.0
    reasons: List[str] = []
    roe = to_float(metrics.get("return_on_equity"))
    roic = to_float(metrics.get("return_on_invested_capital"))
    revenue_growth = to_float(metrics.get("revenue_growth"))
    debt_to_equity = to_float(metrics.get("debt_to_equity"))
    fcf_yield = to_float(metrics.get("free_cash_flow_yield"))
    free_cash_flow = to_float(line_items.get("free_cash_flow"))
    net_income = to_float(line_items.get("net_income"))

    if roic >= 0.15:
        score += 1.25
        reasons.append(f"ROIC at {roic:.2%} points to a business with strong capital productivity.")
    elif roic >= 0.08:
        score += 0.5
        reasons.append(f"ROIC at {roic:.2%} is acceptable but not clearly exceptional.")
    elif roic > 0:
        score -= 0.5
        reasons.append(f"ROIC at {roic:.2%} is modest for a Buffett-style compounder.")

    if roe >= 0.15:
        score += 1.0
        reasons.append(f"ROE at {roe:.2%} supports a high-quality earnings profile.")
    elif 0 < roe < 0.08:
        score -= 0.5
        reasons.append(f"ROE at {roe:.2%} is below the quality threshold this style prefers.")

    if free_cash_flow > 0:
        score += 1.0
        reasons.append(f"Free cash flow is positive at {free_cash_flow:.2f}, which supports owner-earnings quality.")
    else:
        score -= 1.0
        reasons.append("Free cash flow is not positive, weakening the owner-earnings case.")

    if net_income > 0 and free_cash_flow > 0:
        cash_conversion = safe_ratio_value(free_cash_flow, net_income)
        if cash_conversion >= 0.8:
            score += 0.75
            reasons.append(f"Free cash flow converts roughly {cash_conversion:.2%} of net income.")
        elif cash_conversion < 0.4:
            score -= 0.5
            reasons.append(f"Free cash flow conversion at {cash_conversion:.2%} is thin.")

    if 0 <= debt_to_equity <= 0.8:
        score += 0.75
        reasons.append(f"Debt-to-equity at {debt_to_equity:.2f} leaves room for resilience.")
    elif debt_to_equity > 1.5:
        score -= 1.0
        reasons.append(f"Debt-to-equity at {debt_to_equity:.2f} adds balance-sheet risk.")

    if revenue_growth >= 0.05:
        score += 0.75
        reasons.append(f"Revenue growth at {revenue_growth:.2%} suggests the franchise is still compounding.")
    elif revenue_growth < 0:
        score -= 0.75
        reasons.append(f"Revenue growth at {revenue_growth:.2%} points to contraction.")

    if fcf_yield >= 0.03:
        score += 0.5
        reasons.append(f"Free cash flow yield at {fcf_yield:.2%} gives the quality case some valuation support.")
    elif 0 < fcf_yield < 0.015:
        score -= 0.5
        reasons.append(f"Free cash flow yield at {fcf_yield:.2%} leaves little margin for overpaying.")

    signal_payload = agent_signal_from_score(score)
    return {
        "agent_id": "warren_buffett",
        "agent_name": AGENT_CATALOG["warren_buffett"]["label"],
        **signal_payload,
        "summary": agent_summary_text(AGENT_CATALOG["warren_buffett"]["label"], signal_payload["signal"], snapshot["ticker"]),
        "question_context": str(user_question or "").strip(),
        "reasoning": reasons or ["Quality-compounder inputs are available, but the pattern is not decisive."],
        "data_points": {
            "return_on_equity": roe,
            "return_on_invested_capital": roic,
            "revenue_growth": revenue_growth,
            "debt_to_equity": debt_to_equity,
            "free_cash_flow": free_cash_flow,
            "free_cash_flow_yield": fcf_yield,
        },
    }


def agent_reports(snapshot: Dict[str, Any], agent_ids: List[str], user_question: str) -> List[Dict[str, Any]]:
    builders = {
        "valuation": _valuation_agent_report,
        "fundamentals": _fundamentals_agent_report,
        "ben_graham": _ben_graham_agent_report,
        "warren_buffett": _warren_buffett_agent_report,
    }
    reports = []
    for agent_id in agent_ids:
        reports.append(builders[agent_id](snapshot, user_question))
    return reports
