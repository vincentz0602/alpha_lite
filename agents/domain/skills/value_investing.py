"""Auditable value-research skills adapted from open-source workflows.

The numerical layer is deterministic. DeepSeek receives these results only
after they have been calculated and validated.
"""

from __future__ import annotations

import math
from statistics import mean
from typing import Any, Dict, Iterable, List, Mapping, Optional

from agents.domain.shared import safe_ratio_value, to_float


VALUE_RESEARCH_SKILLS: Dict[str, Dict[str, str]] = {
    "business_model": {
        "label": "Business Model Context",
        "description": "Provide business description, industry context, geography, scale, and explicit qualitative evidence gaps.",
        "source": "FMP company profile + Alpha Lite",
    },
    "operating_trends": {
        "label": "Operating Trends",
        "description": "Translate multi-period revenue, earnings, margin, and cash-flow history into growth drivers, divergences, and inflection flags.",
        "source": "yennanliu/InvestSkill (MIT)",
    },
    "financial_strength": {
        "label": "Financial Strength",
        "description": "Availability-aware Piotroski-style profitability, leverage, liquidity, dilution, and efficiency checks.",
        "source": "yennanliu/InvestSkill (MIT)",
    },
    "capital_efficiency": {
        "label": "Capital Efficiency",
        "description": "ROIC hurdle spread, ROE quality, operating margin, and cash conversion.",
        "source": "yennanliu/InvestSkill (MIT)",
    },
    "intrinsic_value": {
        "label": "Intrinsic Value",
        "description": "Conservative bear/base/bull free-cash-flow valuation with explicit assumptions and margin of safety.",
        "source": "yennanliu/InvestSkill (MIT)",
    },
    "counter_thesis": {
        "label": "Counter Thesis",
        "description": "Force an evidence-based bull case and bear case before a verdict.",
        "source": "TauricResearch/TradingAgents (Apache-2.0)",
    },
    "result_validation": {
        "label": "Result Validation",
        "description": "Check coverage, numerical conflicts, valuation sensitivity, and cap confidence when evidence is weak.",
        "source": "yennanliu/InvestSkill (MIT)",
    },
}


def supported_value_research_skills() -> List[Dict[str, str]]:
    return [{"id": skill_id, **meta} for skill_id, meta in VALUE_RESEARCH_SKILLS.items()]


def evaluate_value_research_skills(
    snapshot: Mapping[str, Any],
    metrics_rows: List[Mapping[str, Any]],
    line_item_rows: List[Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    metrics = metrics_rows[0] if metrics_rows else snapshot.get("metrics", {})
    latest = line_item_rows[0] if line_item_rows else snapshot.get("line_items", {})
    previous = line_item_rows[1] if len(line_item_rows) > 1 else {}
    market_cap = to_float(snapshot.get("market_cap"))

    business_model = _business_model(snapshot)
    operating_trends = _operating_trends(line_item_rows)
    financial_strength = _financial_strength(latest, previous)
    capital_efficiency = _capital_efficiency(metrics, latest)
    intrinsic_value = _intrinsic_value(line_item_rows, market_cap)
    counter_thesis = _counter_thesis(operating_trends, financial_strength, capital_efficiency, intrinsic_value)
    validation = _result_validation(
        snapshot,
        metrics_rows,
        line_item_rows,
        business_model,
        operating_trends,
        financial_strength,
        capital_efficiency,
        intrinsic_value,
    )
    return {
        "business_model": business_model,
        "operating_trends": operating_trends,
        "financial_strength": financial_strength,
        "capital_efficiency": capital_efficiency,
        "intrinsic_value": intrinsic_value,
        "counter_thesis": counter_thesis,
        "result_validation": validation,
    }


def _business_model(snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    facts = dict(snapshot.get("company_facts") or {})
    fields = ["name", "description", "industry", "sector", "country", "location", "number_of_employees", "listing_date"]
    evidence = {field: facts.get(field) for field in fields if facts.get(field) not in (None, "")}
    qualitative_fields = ["description", "industry", "sector"]
    missing = [field for field in qualitative_fields if not str(facts.get(field) or "").strip()]
    return {
        "status": "grounded" if not missing else "partial",
        "coverage": round((len(qualitative_fields) - len(missing)) / len(qualitative_fields), 4),
        "evidence": evidence,
        "missing_evidence": missing,
        "analysis_questions": [
            "Who pays the company and what problem is being solved?",
            "Which products, segments, customers, or geographies drive revenue and profit?",
            "What are the fixed-cost, capital-intensity, and cyclicality characteristics?",
            "What observable evidence supports switching costs, scale, brand, network effects, or cost advantage?",
        ],
    }


def _operating_trends(rows: List[Mapping[str, Any]]) -> Dict[str, Any]:
    series = {
        field: [value for row in rows[:10] if (value := _optional(row, field)) is not None]
        for field in ["revenue", "net_income", "free_cash_flow", "gross_margin", "operating_margin"]
    }
    cagr = {
        field: _series_cagr(values)
        for field, values in series.items()
        if field in {"revenue", "net_income", "free_cash_flow"}
    }
    changes = {
        field: values[0] - values[-1] if len(values) >= 2 else None
        for field, values in series.items()
        if field in {"gross_margin", "operating_margin"}
    }
    flags: List[str] = []
    revenue_growth = cagr.get("revenue")
    earnings_growth = cagr.get("net_income")
    fcf_growth = cagr.get("free_cash_flow")
    if revenue_growth is not None and earnings_growth is not None:
        if revenue_growth > 0 and earnings_growth < revenue_growth - 0.05:
            flags.append("earnings_not_scaling_with_revenue")
        if earnings_growth > revenue_growth + 0.10:
            flags.append("earnings_outpacing_revenue_check_operating_leverage_or_one_offs")
    if earnings_growth is not None and fcf_growth is not None and earnings_growth > 0 and fcf_growth < 0:
        flags.append("earnings_growth_not_converting_to_free_cash_flow")
    if changes.get("operating_margin") is not None and changes["operating_margin"] < -0.03:
        flags.append("operating_margin_compression")
    if changes.get("gross_margin") is not None and changes["gross_margin"] < -0.03:
        flags.append("gross_margin_compression")
    available_series = sum(1 for values in series.values() if len(values) >= 3)
    return {
        "status": "grounded" if available_series >= 3 else "partial",
        "coverage": round(available_series / len(series), 4),
        "period_counts": {field: len(values) for field, values in series.items()},
        "cagr": cagr,
        "margin_change": changes,
        "latest_values": {field: values[0] if values else None for field, values in series.items()},
        "oldest_values": {field: values[-1] if values else None for field, values in series.items()},
        "inflection_flags": flags,
    }


def _financial_strength(latest: Mapping[str, Any], previous: Mapping[str, Any]) -> Dict[str, Any]:
    current = _derived(latest)
    prior = _derived(previous)
    criteria = [
        _criterion("positive_roa", current["roa"] is not None, current["roa"] is not None and current["roa"] > 0, current.get("roa")),
        _criterion("positive_operating_cash_flow", _present(latest, "operating_cash_flow"), to_float(latest.get("operating_cash_flow")) > 0, to_float(latest.get("operating_cash_flow"))),
        _criterion("improving_roa", current["roa"] is not None and prior["roa"] is not None, _gt(current["roa"], prior["roa"]), _delta(current["roa"], prior["roa"])),
        _criterion("cash_backed_earnings", _present(latest, "operating_cash_flow") and _present(latest, "net_income"), to_float(latest.get("operating_cash_flow")) > to_float(latest.get("net_income")), safe_ratio_value(latest.get("operating_cash_flow"), latest.get("net_income"))),
        _criterion("lower_leverage", current["leverage"] is not None and prior["leverage"] is not None, _lt(current["leverage"], prior["leverage"]), _delta(current["leverage"], prior["leverage"])),
        _criterion("improving_liquidity", current["current_ratio"] is not None and prior["current_ratio"] is not None, _gt(current["current_ratio"], prior["current_ratio"]), _delta(current["current_ratio"], prior["current_ratio"])),
        _criterion("no_material_dilution", _present(latest, "outstanding_shares") and _present(previous, "outstanding_shares"), to_float(latest.get("outstanding_shares")) <= to_float(previous.get("outstanding_shares")) * 1.01, safe_ratio_value(latest.get("outstanding_shares"), previous.get("outstanding_shares")) - 1),
        _criterion("improving_gross_margin", current["gross_margin"] is not None and prior["gross_margin"] is not None, _gt(current["gross_margin"], prior["gross_margin"]), _delta(current["gross_margin"], prior["gross_margin"])),
        _criterion("improving_asset_turnover", current["asset_turnover"] is not None and prior["asset_turnover"] is not None, _gt(current["asset_turnover"], prior["asset_turnover"]), _delta(current["asset_turnover"], prior["asset_turnover"])),
    ]
    available = [item for item in criteria if item["available"]]
    passed = sum(1 for item in available if item["passed"])
    score = passed / len(available) if available else 0.0
    return {
        "score": round(score, 4),
        "raw_score": passed,
        "available_points": len(available),
        "maximum_points": 9,
        "coverage": round(len(available) / 9, 4),
        "status": _status(score),
        "criteria": criteria,
    }


def _capital_efficiency(metrics: Mapping[str, Any], latest: Mapping[str, Any]) -> Dict[str, Any]:
    roic = _optional(metrics, "return_on_invested_capital")
    roe = _optional(metrics, "return_on_equity")
    operating_margin = _first_optional(metrics, latest, "operating_margin")
    net_income = _optional(latest, "net_income")
    operating_cash_flow = _optional(latest, "operating_cash_flow")
    free_cash_flow = _optional(latest, "free_cash_flow")
    cash_conversion = _ratio_optional(operating_cash_flow, net_income)
    fcf_conversion = _ratio_optional(free_cash_flow, net_income)
    hurdle_rate = 0.10
    roic_spread = roic - hurdle_rate if roic is not None else None
    checks = [
        _criterion("roic_above_hurdle", roic is not None, roic is not None and roic > hurdle_rate, roic_spread),
        _criterion("quality_roe", roe is not None, roe is not None and roe >= 0.15, roe),
        _criterion("healthy_operating_margin", operating_margin is not None, operating_margin is not None and operating_margin >= 0.15, operating_margin),
        _criterion("cash_conversion", cash_conversion is not None, cash_conversion is not None and cash_conversion >= 0.8, cash_conversion),
        _criterion("free_cash_flow_conversion", fcf_conversion is not None, fcf_conversion is not None and fcf_conversion >= 0.7, fcf_conversion),
    ]
    available = [item for item in checks if item["available"]]
    score = sum(1 for item in available if item["passed"]) / len(available) if available else 0.0
    return {
        "score": round(score, 4),
        "coverage": round(len(available) / len(checks), 4),
        "status": _status(score),
        "hurdle_rate": hurdle_rate,
        "roic_spread_proxy": roic_spread,
        "metrics": {"roic": roic, "roe": roe, "operating_margin": operating_margin, "cash_conversion": cash_conversion, "fcf_conversion": fcf_conversion},
        "checks": checks,
        "warning": "The 10% hurdle is a screening proxy, not a company-specific WACC.",
    }


def _intrinsic_value(rows: List[Mapping[str, Any]], market_cap: float) -> Dict[str, Any]:
    free_cash_flows = [_optional(row, "free_cash_flow") for row in rows[:5]]
    usable = [value for value in free_cash_flows if value is not None and value > 0]
    latest = rows[0] if rows else {}
    if len(usable) < 3 or market_cap <= 0:
        return {
            "score": 0.0,
            "status": "insufficient_data",
            "coverage": 0.0,
            "scenarios": {},
            "data_gaps": [name for name, ok in {"three_positive_fcf_periods": len(usable) >= 3, "market_cap": market_cap > 0}.items() if not ok],
        }

    normalized_fcf = mean(usable[:3])
    historical_growth = _historical_growth(usable)
    cash = to_float(latest.get("cash_and_equivalents"))
    debt = to_float(latest.get("total_debt"))
    scenario_inputs = {
        "bear": {"growth": max(-0.02, min(historical_growth * 0.35, 0.04)), "discount": 0.12, "terminal_growth": 0.015},
        "base": {"growth": max(0.0, min(historical_growth * 0.65, 0.08)), "discount": 0.10, "terminal_growth": 0.025},
        "bull": {"growth": max(0.03, min(historical_growth, 0.12)), "discount": 0.09, "terminal_growth": 0.03},
    }
    scenarios: Dict[str, Dict[str, float]] = {}
    for name, assumptions in scenario_inputs.items():
        enterprise_value = _discounted_fcf(normalized_fcf, **assumptions)
        equity_value = max(enterprise_value + cash - debt, 0.0)
        margin_of_safety = (equity_value - market_cap) / equity_value if equity_value > 0 else -1.0
        scenarios[name] = {
            **assumptions,
            "enterprise_value": round(enterprise_value, 4),
            "equity_value": round(equity_value, 4),
            "margin_of_safety": round(margin_of_safety, 4),
        }
    base_margin = scenarios["base"]["margin_of_safety"]
    score = 1.0 if base_margin >= 0.30 else 0.67 if base_margin >= 0.10 else 0.33 if base_margin >= 0 else 0.0
    return {
        "score": score,
        "status": "attractive" if score >= 0.67 else "fair" if score >= 0.33 else "expensive",
        "coverage": 1.0,
        "normalized_fcf": round(normalized_fcf, 4),
        "historical_growth": round(historical_growth, 4),
        "market_cap": market_cap,
        "cash": cash,
        "debt": debt,
        "scenarios": scenarios,
        "data_gaps": [],
    }


def _counter_thesis(*results: Mapping[str, Any]) -> Dict[str, Any]:
    positives: List[str] = []
    risks: List[str] = []
    for result in results:
        status = str(result.get("status") or "")
        if status in {"strong", "attractive"}:
            positives.append(f"{status} evidence in a core skill")
        if status in {"weak", "expensive", "insufficient_data"}:
            risks.append(f"{status} evidence in a core skill")
        for item in result.get("criteria") or result.get("checks") or []:
            if item.get("available") and not item.get("passed"):
                risks.append(str(item.get("id")))
    return {
        "status": "ready_for_debate",
        "positive_evidence": _unique(positives),
        "risk_evidence": _unique(risks),
        "instruction": "DeepSeek must steelman both sides and explicitly rebut the strongest opposing evidence.",
    }


def _result_validation(
    snapshot: Mapping[str, Any],
    metrics_rows: List[Mapping[str, Any]],
    line_rows: List[Mapping[str, Any]],
    business_model: Mapping[str, Any],
    operating_trends: Mapping[str, Any],
    financial_strength: Mapping[str, Any],
    capital_efficiency: Mapping[str, Any],
    intrinsic_value: Mapping[str, Any],
) -> Dict[str, Any]:
    issues: List[str] = []
    if len(line_rows) < 3:
        issues.append("fewer_than_three_financial_periods")
    if business_model.get("coverage", 0) < 1:
        issues.append("business_description_incomplete")
    if operating_trends.get("coverage", 0) < 0.6:
        issues.append("operating_trend_coverage_low")
    if to_float(snapshot.get("market_cap")) <= 0:
        issues.append("market_cap_missing")
    if financial_strength.get("coverage", 0) < 0.55:
        issues.append("financial_strength_coverage_low")
    if capital_efficiency.get("coverage", 0) < 0.6:
        issues.append("capital_efficiency_coverage_low")
    scenarios = intrinsic_value.get("scenarios") or {}
    if scenarios:
        bear = to_float(scenarios.get("bear", {}).get("equity_value"))
        bull = to_float(scenarios.get("bull", {}).get("equity_value"))
        base = to_float(scenarios.get("base", {}).get("equity_value"))
        if base and (bull - bear) / base > 1.0:
            issues.append("valuation_highly_sensitive")
    else:
        issues.append("intrinsic_value_unavailable")
    coverage = mean([
        float(business_model.get("coverage", 0)),
        float(operating_trends.get("coverage", 0)),
        float(financial_strength.get("coverage", 0)),
        float(capital_efficiency.get("coverage", 0)),
        float(intrinsic_value.get("coverage", 0)),
    ])
    confidence_cap = max(0.35, min(0.9, 0.45 + coverage * 0.45 - len(issues) * 0.05))
    return {
        "status": "valid" if not issues else "qualified",
        "coverage": round(coverage, 4),
        "issues": issues,
        "confidence_cap": round(confidence_cap, 4),
        "sources": dict(snapshot.get("sources") or {}),
        "as_of": snapshot.get("end_date"),
    }


def _derived(row: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    assets = _optional(row, "total_assets")
    net_income = _optional(row, "net_income")
    debt = _optional(row, "total_debt")
    revenue = _optional(row, "revenue")
    current_assets = _optional(row, "current_assets")
    current_liabilities = _optional(row, "current_liabilities")
    return {
        "roa": _ratio_optional(net_income, assets),
        "leverage": _ratio_optional(debt, assets),
        "current_ratio": _ratio_optional(current_assets, current_liabilities),
        "gross_margin": _optional(row, "gross_margin"),
        "asset_turnover": _ratio_optional(revenue, assets),
    }


def _discounted_fcf(base_fcf: float, growth: float, discount: float, terminal_growth: float) -> float:
    present_value = 0.0
    fcf = base_fcf
    for year in range(1, 6):
        fcf *= 1 + growth
        present_value += fcf / ((1 + discount) ** year)
    terminal_value = fcf * (1 + terminal_growth) / (discount - terminal_growth)
    return present_value + terminal_value / ((1 + discount) ** 5)


def _historical_growth(values: List[float]) -> float:
    if len(values) < 2 or values[-1] <= 0 or values[0] <= 0:
        return 0.03
    periods = len(values) - 1
    growth = (values[0] / values[-1]) ** (1 / periods) - 1
    return max(-0.05, min(float(growth), 0.15)) if math.isfinite(growth) else 0.03


def _series_cagr(values: List[float]) -> Optional[float]:
    if len(values) < 2 or values[0] <= 0 or values[-1] <= 0:
        return None
    growth = (values[0] / values[-1]) ** (1 / (len(values) - 1)) - 1
    return round(float(growth), 6) if math.isfinite(growth) else None


def _criterion(identifier: str, available: bool, passed: bool, value: Any) -> Dict[str, Any]:
    return {"id": identifier, "available": bool(available), "passed": bool(passed) if available else None, "value": value}


def _present(row: Mapping[str, Any], field: str) -> bool:
    return field in row and row.get(field) is not None


def _optional(row: Mapping[str, Any], field: str) -> Optional[float]:
    if not _present(row, field):
        return None
    value = to_float(row.get(field))
    return value if math.isfinite(value) else None


def _first_optional(primary: Mapping[str, Any], secondary: Mapping[str, Any], field: str) -> Optional[float]:
    value = _optional(primary, field)
    return value if value is not None else _optional(secondary, field)


def _ratio_optional(numerator: Optional[float], denominator: Optional[float]) -> Optional[float]:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _delta(current: Optional[float], previous: Optional[float]) -> Optional[float]:
    return current - previous if current is not None and previous is not None else None


def _gt(left: Optional[float], right: Optional[float]) -> bool:
    return left is not None and right is not None and left > right


def _lt(left: Optional[float], right: Optional[float]) -> bool:
    return left is not None and right is not None and left < right


def _status(score: float) -> str:
    if score >= 0.67:
        return "strong"
    if score >= 0.34:
        return "mixed"
    return "weak"


def _unique(values: Iterable[str]) -> List[str]:
    return list(dict.fromkeys(value for value in values if value))
