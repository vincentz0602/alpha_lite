"""Warren Buffett Agent — quality-compounder analysis.

Adapted from virattt/ai-hedge-fund  src/agents/warren_buffett.py

Analyzes a stock using Buffett's principles:
  1. Fundamentals     — ROE, debt, margins, liquidity           (max 10)
  2. Consistency      — earnings growth trend across 4+ periods (max  3)
  3. Competitive Moat — ROE consistency, margins, asset turnover, stability (max 5)
  4. Pricing Power    — gross margin trajectory                 (max  5)
  5. Book Value Grow  — BVPS growth consistency + CAGR          (max  5)
  6. Management       — buybacks + dividends                    (max  2)
  7. Intrinsic Value  — 3-stage DCF on Owner Earnings           (produces margin_of_safety)

LLM Integration:
  After algorithmic scoring, the agent calls DeepSeek to produce the final
  signal, confidence (0-100), and reasoning. Falls back to algorithmic
  signal if the LLM call fails.

Signal logic (algorithmic fallback):
  • score >= 70% of max AND margin_of_safety > 0  → bullish
  • score <= 30% of max OR  margin_of_safety <= 0 → bearish
  • otherwise                                      → neutral
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, List, Optional

from agents.domain.shared import (
    agent_signal_from_score,
    agent_summary_text,
    safe_ratio_value,
    to_float,
    _extract_history,
    _extract_history_from_metrics,
)
from agents.domain.agents.base import AgentContext

_log = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════
#  public entry-point
# ═══════════════════════════════════════════════════════════════════════════

def run(ctx: AgentContext) -> Dict[str, Any]:
    """Orchestrator-callable: return a report dict for the Warren Buffett agent."""
    snapshot = ctx.snapshot
    ticker = snapshot.get("ticker", ctx.symbol)

    # ── 1. gather multi-period data (10 periods) ──
    metrics_rows: List[Dict[str, Any]] = _fetch_metrics(ctx, limit=10)
    line_items_rows: List[Dict[str, Any]] = _fetch_line_items(ctx, limit=10)

    # ── 2. pull latest-period snapshot values (for quick access) ──
    metrics_latest = (metrics_rows[0] if metrics_rows else snapshot.get("metrics", {}))
    line_latest = (line_items_rows[0] if line_items_rows else snapshot.get("line_items", {}))
    market_cap = to_float(snapshot.get("market_cap"))

    # ── 3. run each sub-analysis ──
    fundamental   = _analyze_fundamentals(metrics_latest)
    consistency   = _analyze_consistency(line_items_rows)
    moat          = _analyze_moat(metrics_rows)
    pricing_power = _analyze_pricing_power(line_items_rows, metrics_rows)
    book_value    = _analyze_book_value_growth(line_items_rows)
    management    = _analyze_management_quality(line_items_rows)
    intrinsic     = _calculate_intrinsic_value(line_items_rows)
    owner_earn    = _calculate_owner_earnings(line_items_rows)

    # ── 4. total score ──
    total_score = (
        fundamental["score"]
        + consistency["score"]
        + moat["score"]
        + pricing_power["score"]
        + book_value["score"]
        + management["score"]
    )
    max_score = (
        fundamental.get("max_score", 10)
        + consistency.get("max_score", 3)
        + moat.get("max_score", 5)
        + pricing_power.get("max_score", 5)
        + book_value.get("max_score", 5)
        + management.get("max_score", 2)
    )

    # ── 5. margin of safety (from intrinsic value) ──
    iv = intrinsic.get("intrinsic_value")
    margin_of_safety = safe_ratio_value(iv - market_cap, market_cap) if iv and market_cap else None

    # ── 6. build algorithmic fallback signal ──
    score_ratio = total_score / max_score if max_score > 0 else 0.5

    if score_ratio >= 0.70 and (margin_of_safety is not None and margin_of_safety > 0):
        algo_signal = "bullish"
    elif score_ratio <= 0.30 or (margin_of_safety is not None and margin_of_safety <= 0):
        algo_signal = "bearish"
    else:
        algo_signal = "neutral"

    algo_confidence = round(score_ratio * 0.5 + 0.3, 2)
    if margin_of_safety is not None:
        algo_confidence = round(algo_confidence + min(abs(margin_of_safety), 0.30) * 0.5, 2)
    algo_confidence = min(algo_confidence, 0.95)

    # ── 7. build facts for LLM ──
    facts = {
        "score": total_score,
        "max_score": max_score,
        "fundamentals": fundamental.get("details"),
        "consistency": consistency.get("details"),
        "moat": moat.get("details"),
        "pricing_power": pricing_power.get("details"),
        "book_value": book_value.get("details"),
        "management": management.get("details"),
        "intrinsic_value": intrinsic.get("intrinsic_value"),
        "market_cap": market_cap,
        "margin_of_safety": margin_of_safety,
    }

    # ── 8. try LLM; fall back to algorithmic ──
    llm_result = _generate_buffett_output(
        ticker=ticker,
        facts=facts,
    )

    if llm_result:
        signal = llm_result.get("signal", algo_signal)
        confidence = llm_result.get("confidence", int(algo_confidence * 100))
        if isinstance(confidence, (int, float)):
            confidence = min(float(confidence) / 100.0, 1.0) if confidence > 1 else float(confidence)
        llm_reasoning = llm_result.get("reasoning", "")
        # Build reasoning: LLM's output + key metrics
        reasoning: List[str] = [llm_reasoning] if llm_reasoning else []
    else:
        signal = algo_signal
        confidence = algo_confidence
        # ── algorithmic reasoning ──
        reasoning = []
        for name, analysis in [
            ("Fundamentals", fundamental),
            ("Earnings Consistency", consistency),
            ("Competitive Moat", moat),
            ("Pricing Power", pricing_power),
            ("Book Value Growth", book_value),
            ("Management", management),
        ]:
            detail = analysis.get("details", "")
            if detail:
                reasoning.append(f"[{name}] {detail}")

    # Always append key metrics
    ow = owner_earn.get("owner_earnings")
    if ow:
        reasoning.append(f"Owner Earnings: ${ow:,.0f}")
    if iv:
        reasoning.append(
            f"Intrinsic Value: ${iv:,.0f}  |  "
            f"Market Cap: ${market_cap:,.0f}  |  "
            f"Margin of Safety: {(margin_of_safety or 0) * 100:.1f}%"
        )

    return {
        "agent_id": "warren_buffett",
        "agent_name": "Warren Buffett",
        "signal": signal,
        "confidence": confidence,
        "summary": agent_summary_text("Warren Buffett", signal, ticker),
        "question_context": "",
        "reasoning": reasoning or ["Quality-compounder inputs are available, but the pattern is not decisive."],
        "data_points": {
            "score": round(total_score, 1),
            "max_score": max_score,
            "score_ratio": round(score_ratio, 2),
            "margin_of_safety": round(margin_of_safety, 4) if margin_of_safety is not None else None,
            "intrinsic_value": round(iv, 2) if iv else None,
            "owner_earnings": round(ow, 2) if ow else None,
            "return_on_equity": to_float(metrics_latest.get("return_on_equity")),
            "return_on_invested_capital": to_float(metrics_latest.get("return_on_invested_capital")),
            "debt_to_equity": to_float(metrics_latest.get("debt_to_equity")),
            "operating_margin": to_float(metrics_latest.get("operating_margin")),
            "gross_margin": to_float(metrics_latest.get("gross_margin")),
        },
    }


# ═══════════════════════════════════════════════════════════════════════════
#  LLM final decision (ai-hedge-fund:  generate_buffett_output)
# ═══════════════════════════════════════════════════════════════════════════

_BUFFETT_SYSTEM_PROMPT = """\
You are Warren Buffett. Decide bullish, bearish, or neutral using only the provided facts.

Checklist for decision:
- Circle of competence — do I understand this business?
- Competitive moat — durable advantage? (ROE consistency, margins, asset efficiency)
- Management quality — shareholder-friendly? (buybacks, dividends)
- Financial strength — conservative leverage? good liquidity?
- Valuation vs intrinsic value — margin of safety?
- Long-term prospects — can it compound for decades?

Signal rules:
- Bullish: strong business AND margin_of_safety > 0.
- Bearish: poor business OR clearly overvalued.
- Neutral: good business but margin_of_safety <= 0, or mixed evidence.

Confidence scale:
- 90-100: Exceptional business within my circle, trading at attractive price
- 70-89: Good business with decent moat, fair valuation
- 50-69: Mixed signals, would need more information or better price
- 30-49: Outside my expertise or concerning fundamentals
- 10-29: Poor business or significantly overvalued

Keep reasoning under 200 characters. Do not invent data."""


def _generate_buffett_output(
    ticker: str,
    facts: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Call DeepSeek to produce the final signal, confidence, and reasoning.

    Returns None if the LLM call fails → caller falls back to algorithmic signal.
    """
    try:
        from agents.llm import call_llm_json
    except ImportError:
        _log.warning("agents.llm module not available — using algorithmic signal")
        return None

    user_message = f"""Ticker: {ticker}
Facts:
{json.dumps(facts, indent=2, default=str)}

Return JSON only:
{{"signal": "bullish" | "bearish" | "neutral", "confidence": int (0-100), "reasoning": "short justification"}}"""

    try:
        result = call_llm_json(
            system_prompt=_BUFFETT_SYSTEM_PROMPT,
            user_message=user_message,
            temperature=0.3,
            max_tokens=400,
        )
        # validate
        signal = str(result.get("signal", "")).strip().lower()
        if signal not in ("bullish", "bearish", "neutral"):
            _log.warning("LLM returned invalid signal=%r — falling back to algorithmic", signal)
            return None
        return result
    except Exception as exc:
        _log.warning("LLM call failed: %s — falling back to algorithmic signal", exc)
        return None


# ═══════════════════════════════════════════════════════════════════════════
#  data-fetch helpers
# ═══════════════════════════════════════════════════════════════════════════

def _fetch_metrics(ctx: AgentContext, limit: int) -> List[Dict[str, Any]]:
    if ctx.fetch_financial_metrics:
        payload = ctx.fetch_financial_metrics(ctx.symbol, ctx.end_date, ctx.period, limit)
        return list(payload.get("rows") or [])
    return [ctx.snapshot.get("metrics", {})]


def _fetch_line_items(ctx: AgentContext, limit: int) -> List[Dict[str, Any]]:
    if ctx.fetch_line_items:
        payload = ctx.fetch_line_items(
            ctx.symbol,
            ctx.end_date,
            ctx.period,
            limit,
            [
                "net_income",
                "revenue",
                "free_cash_flow",
                "capital_expenditure",
                "depreciation_and_amortization",
                "outstanding_shares",
                "total_assets",
                "total_liabilities",
                "shareholders_equity",
                "current_assets",
                "current_liabilities",
                "dividends_and_other_cash_distributions",
                "issuance_or_purchase_of_equity_shares",
                "gross_profit",
                "working_capital",
            ],
        )
        return list(payload.get("rows") or [])
    return [ctx.snapshot.get("line_items", {})]


# ═══════════════════════════════════════════════════════════════════════════
#  1. Fundamentals  (ai-hedge-fund:  analyze_fundamentals)
# ═══════════════════════════════════════════════════════════════════════════

def _analyze_fundamentals(metrics_latest: Dict[str, Any]) -> Dict[str, Any]:
    score = 0
    reasons = []

    roe = to_float(metrics_latest.get("return_on_equity"))
    if roe > 0.15:
        score += 2
        reasons.append(f"Strong ROE of {roe:.1%}")
    elif roe:
        reasons.append(f"Weak ROE of {roe:.1%}")
    else:
        reasons.append("ROE data not available")

    dte = to_float(metrics_latest.get("debt_to_equity"))
    if 0 < dte < 0.5:
        score += 2
        reasons.append("Conservative debt levels")
    elif dte:
        reasons.append(f"High debt to equity ratio of {dte:.1f}")
    else:
        reasons.append("Debt to equity data not available")

    op_margin = to_float(metrics_latest.get("operating_margin"))
    if op_margin > 0.15:
        score += 2
        reasons.append("Strong operating margins")
    elif op_margin:
        reasons.append(f"Weak operating margin of {op_margin:.1%}")
    else:
        reasons.append("Operating margin data not available")

    curr_ratio = to_float(metrics_latest.get("current_ratio"))
    if curr_ratio > 1.5:
        score += 1
        reasons.append("Good liquidity position")
    elif curr_ratio:
        reasons.append(f"Weak liquidity with current ratio of {curr_ratio:.1f}")
    else:
        reasons.append("Current ratio data not available")

    return {"score": score, "max_score": 10, "details": "; ".join(reasons)}


# ═══════════════════════════════════════════════════════════════════════════
#  2. Earnings Consistency  (ai-hedge-fund:  analyze_consistency)
# ═══════════════════════════════════════════════════════════════════════════

def _analyze_consistency(line_items_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(line_items_rows) < 4:
        return {"score": 0, "max_score": 3, "details": "Insufficient historical data (need >=4 periods)"}

    earnings = _extract_history(line_items_rows, "net_income")
    if len(earnings) < 4:
        return {"score": 0, "max_score": 3, "details": "Insufficient earnings data for trend analysis"}

    score = 0
    reasons = []

    # consecutive growth check
    growing = all(earnings[i] > earnings[i + 1] for i in range(len(earnings) - 1))
    if growing:
        score += 3
        reasons.append("Consistent earnings growth over past periods")
    else:
        reasons.append("Inconsistent earnings growth pattern")

    # total growth rate
    if len(earnings) >= 2 and earnings[-1] != 0:
        growth_rate = safe_ratio_value(earnings[0] - earnings[-1], abs(earnings[-1]))
        reasons.append(f"Total earnings growth of {growth_rate:.1%} over past {len(earnings)} periods")

    return {"score": score, "max_score": 3, "details": "; ".join(reasons)}


# ═══════════════════════════════════════════════════════════════════════════
#  3. Competitive Moat  (ai-hedge-fund:  analyze_moat)
# ═══════════════════════════════════════════════════════════════════════════

def _analyze_moat(metrics_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(metrics_rows) < 5:
        return {"score": 0, "max_score": 5, "details": "Insufficient data for comprehensive moat analysis"}

    moat_score = 0
    max_score = 5
    reasons = []

    # 3a. ROE consistency
    historical_roes = _extract_history_from_metrics(metrics_rows, "return_on_equity")
    if len(historical_roes) >= 5:
        high_roe_periods = sum(1 for r in historical_roes if r > 0.15)
        consistency = high_roe_periods / len(historical_roes)
        avg_roe = sum(historical_roes) / len(historical_roes)
        if consistency >= 0.8:
            moat_score += 2
            reasons.append(
                f"Excellent ROE consistency: {high_roe_periods}/{len(historical_roes)} periods >15% "
                f"(avg: {avg_roe:.1%}) — indicates durable competitive advantage"
            )
        elif consistency >= 0.6:
            moat_score += 1
            reasons.append(f"Good ROE performance: {high_roe_periods}/{len(historical_roes)} periods >15%")
        else:
            reasons.append(f"Inconsistent ROE: only {high_roe_periods}/{len(historical_roes)} periods >15%")
    else:
        reasons.append("Insufficient ROE history for moat analysis")

    # 3b. operating margin stability
    historical_margins = _extract_history_from_metrics(metrics_rows, "operating_margin")
    if len(historical_margins) >= 5:
        avg_margin = sum(historical_margins) / len(historical_margins)
        recent_avg = sum(historical_margins[:3]) / min(3, len(historical_margins[:3]))
        older_avg = sum(historical_margins[-3:]) / min(3, len(historical_margins[-3:]))
        if avg_margin > 0.20 and recent_avg >= older_avg:
            moat_score += 1
            reasons.append(f"Strong and stable operating margins (avg: {avg_margin:.1%}) indicate pricing power moat")
        elif avg_margin > 0.15:
            reasons.append(f"Decent operating margins (avg: {avg_margin:.1%}) suggest some competitive advantage")
        else:
            reasons.append(f"Low operating margins (avg: {avg_margin:.1%}) suggest limited pricing power")

    # 3c. performance stability (coefficient of variation)
    if len(historical_roes) >= 5 and len(historical_margins) >= 5:
        roe_avg = sum(historical_roes) / len(historical_roes) if historical_roes else 0
        roe_var = sum((r - roe_avg) ** 2 for r in historical_roes) / len(historical_roes)
        roe_stability = 1 - (roe_var ** 0.5) / roe_avg if roe_avg > 0 else 0

        margin_avg = sum(historical_margins) / len(historical_margins) if historical_margins else 0
        margin_var = sum((m - margin_avg) ** 2 for m in historical_margins) / len(historical_margins)
        margin_stability = 1 - (margin_var ** 0.5) / margin_avg if margin_avg > 0 else 0

        overall_stability = (roe_stability + margin_stability) / 2
        if overall_stability > 0.7:
            moat_score += 1
            reasons.append(f"High performance stability ({overall_stability:.1%}) suggests strong competitive moat")

    moat_score = min(moat_score, max_score)
    return {"score": moat_score, "max_score": max_score, "details": "; ".join(reasons) if reasons else "Limited moat analysis available"}


# ═══════════════════════════════════════════════════════════════════════════
#  4. Pricing Power  (ai-hedge-fund:  analyze_pricing_power)
# ═══════════════════════════════════════════════════════════════════════════

def _analyze_pricing_power(
    line_items_rows: List[Dict[str, Any]],
    metrics_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    score = 0
    reasons = []

    # gross margin trend
    gross_margins: List[float] = []
    for row in reversed(list(line_items_rows or [])):
        gp = to_float(row.get("gross_profit"))
        rev = to_float(row.get("revenue"))
        if rev > 0:
            gross_margins.append(gp / rev)

    if len(gross_margins) >= 3:
        recent_avg = sum(gross_margins[:2]) / min(2, len(gross_margins[:2]))
        older_avg = sum(gross_margins[-2:]) / min(2, len(gross_margins[-2:]))
        if recent_avg > older_avg + 0.02:
            score += 3
            reasons.append("Expanding gross margins indicate strong pricing power")
        elif recent_avg > older_avg:
            score += 2
            reasons.append("Improving gross margins suggest good pricing power")
        elif abs(recent_avg - older_avg) < 0.01:
            score += 1
            reasons.append("Stable gross margins during economic uncertainty")
        else:
            reasons.append("Declining gross margins may indicate pricing pressure")

    if gross_margins:
        avg_margin = sum(gross_margins) / len(gross_margins)
        if avg_margin > 0.50:
            score += 2
            reasons.append(f"Consistently high gross margins ({avg_margin:.1%}) indicate strong pricing power")
        elif avg_margin > 0.30:
            score += 1
            reasons.append(f"Good gross margins ({avg_margin:.1%}) suggest decent pricing power")

    return {"score": score, "max_score": 5, "details": "; ".join(reasons) if reasons else "Limited pricing power analysis available"}


# ═══════════════════════════════════════════════════════════════════════════
#  5. Book Value Growth  (ai-hedge-fund:  analyze_book_value_growth)
# ═══════════════════════════════════════════════════════════════════════════

def _analyze_book_value_growth(line_items_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(line_items_rows) < 3:
        return {"score": 0, "max_score": 5, "details": "Insufficient data for book value analysis"}

    bvps_vals: List[float] = []
    for row in reversed(list(line_items_rows or [])):
        equity = to_float(row.get("shareholders_equity"))
        shares = to_float(row.get("outstanding_shares"))
        if equity > 0 and shares > 0:
            bvps_vals.append(equity / shares)

    if len(bvps_vals) < 3:
        return {"score": 0, "max_score": 5, "details": "Insufficient book value data for growth analysis"}

    score = 0
    reasons = []

    # consistency
    growing_periods = sum(1 for i in range(len(bvps_vals) - 1) if bvps_vals[i] > bvps_vals[i + 1])
    growth_rate = growing_periods / (len(bvps_vals) - 1)
    if growth_rate >= 0.8:
        score += 3
        reasons.append("Consistent book value per share growth (Buffett's favorite metric)")
    elif growth_rate >= 0.6:
        score += 2
        reasons.append("Good book value per share growth pattern")
    elif growth_rate >= 0.4:
        score += 1
        reasons.append("Moderate book value per share growth")
    else:
        reasons.append("Inconsistent book value per share growth")

    # CAGR
    if bvps_vals[-1] > 0 and bvps_vals[0] > 0:
        years = len(bvps_vals) - 1
        cagr = (bvps_vals[0] / bvps_vals[-1]) ** (1 / years) - 1
        if cagr > 0.15:
            score += 2
            reasons.append(f"Excellent book value CAGR: {cagr:.1%}")
        elif cagr > 0.10:
            score += 1
            reasons.append(f"Good book value CAGR: {cagr:.1%}")
        else:
            reasons.append(f"Book value CAGR: {cagr:.1%}")

    return {"score": score, "max_score": 5, "details": "; ".join(reasons)}


# ═══════════════════════════════════════════════════════════════════════════
#  6. Management Quality  (ai-hedge-fund:  analyze_management_quality)
# ═══════════════════════════════════════════════════════════════════════════

def _analyze_management_quality(line_items_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not line_items_rows:
        return {"score": 0, "max_score": 2, "details": "Insufficient data for management analysis"}

    latest = line_items_rows[0] if line_items_rows else {}
    reasons = []
    mgmt_score = 0

    # buybacks: issuance_or_purchase_of_equity_shares < 0 means net buyback
    buyback = to_float(latest.get("issuance_or_purchase_of_equity_shares"))
    if buyback < 0:
        mgmt_score += 1
        reasons.append("Company has been repurchasing shares (shareholder-friendly)")
    if buyback > 0:
        reasons.append("Recent common stock issuance (potential dilution)")
    if buyback == 0:
        reasons.append("No significant net share repurchase or issuance detected")

    # dividends
    div = to_float(latest.get("dividends_and_other_cash_distributions"))
    if div < 0:  # money going out = paying dividends
        mgmt_score += 1
        reasons.append("Company has a track record of paying dividends")
    else:
        reasons.append("No or minimal dividends paid")

    return {"score": mgmt_score, "max_score": 2, "details": "; ".join(reasons)}


# ═══════════════════════════════════════════════════════════════════════════
#  7a. Owner Earnings  (ai-hedge-fund:  calculate_owner_earnings)
# ═══════════════════════════════════════════════════════════════════════════

def _calculate_owner_earnings(line_items_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(line_items_rows) < 2:
        return {"owner_earnings": None, "details": ["Insufficient data for owner earnings calculation"]}

    latest = line_items_rows[0] if line_items_rows else {}
    net_income = to_float(latest.get("net_income"))
    depreciation = to_float(latest.get("depreciation_and_amortization"))
    capex = abs(to_float(latest.get("capital_expenditure")))

    if not net_income:
        return {"owner_earnings": None, "details": ["Missing net income"]}

    maintenance_capex = _estimate_maintenance_capex(line_items_rows)

    # working capital change
    wc_change = 0.0
    prev = line_items_rows[1] if len(line_items_rows) >= 2 else {}
    try:
        ca_curr = to_float(latest.get("current_assets"))
        cl_curr = to_float(latest.get("current_liabilities"))
        ca_prev = to_float(prev.get("current_assets"))
        cl_prev = to_float(prev.get("current_liabilities"))
        wc_change = (ca_curr - cl_curr) - (ca_prev - cl_prev)
    except Exception:
        pass

    owner_earnings = net_income + depreciation - maintenance_capex - wc_change

    details = [
        f"Net income: ${net_income:,.0f}",
        f"Depreciation: ${depreciation:,.0f}",
        f"Est. maintenance capex: ${maintenance_capex:,.0f}",
        f"Owner earnings: ${owner_earnings:,.0f}",
    ]
    if owner_earnings < net_income * 0.3:
        details.append("Warning: Owner earnings significantly below net income — high capex intensity")

    return {
        "owner_earnings": owner_earnings if owner_earnings > 0 else None,
        "components": {
            "net_income": net_income,
            "depreciation": depreciation,
            "maintenance_capex": maintenance_capex,
            "working_capital_change": wc_change,
        },
        "details": details,
    }


def _estimate_maintenance_capex(line_items_rows: List[Dict[str, Any]]) -> float:
    """ai-hedge-fund: estimate_maintenance_capex — use the higher of:
       85% total capex  vs  100% depreciation  (median of 3 methods if history available).
    """
    if not line_items_rows:
        return 0.0

    latest = line_items_rows[0]
    latest_capex = abs(to_float(latest.get("capital_expenditure")))
    latest_dep = to_float(latest.get("depreciation_and_amortization"))

    method_1 = latest_capex * 0.85
    method_2 = latest_dep

    # try historical avg capex/revenue ratio
    capex_ratios: List[float] = []
    for row in line_items_rows[:5]:
        row_capex = abs(to_float(row.get("capital_expenditure")))
        row_rev = to_float(row.get("revenue"))
        if row_capex > 0 and row_rev > 0:
            capex_ratios.append(row_capex / row_rev)

    if len(capex_ratios) >= 3:
        avg_ratio = sum(capex_ratios) / len(capex_ratios)
        latest_rev = to_float(latest.get("revenue"))
        method_3 = avg_ratio * latest_rev if latest_rev else 0
        estimates = sorted([method_1, method_2, method_3])
        return estimates[1]  # median
    else:
        return max(method_1, method_2)


# ═══════════════════════════════════════════════════════════════════════════
#  7b. Intrinsic Value (3-stage DCF on Owner Earnings)
#      ai-hedge-fund:  calculate_intrinsic_value
# ═══════════════════════════════════════════════════════════════════════════

def _calculate_intrinsic_value(line_items_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(line_items_rows) < 3:
        return {"intrinsic_value": None, "details": ["Insufficient data for reliable valuation"]}

    earnings_data = _calculate_owner_earnings(line_items_rows)
    owner_earnings = earnings_data.get("owner_earnings")
    if not owner_earnings:
        return {"intrinsic_value": None, "details": earnings_data.get("details", [])}

    latest = line_items_rows[0]
    shares = to_float(latest.get("outstanding_shares"))
    if shares <= 0:
        return {"intrinsic_value": None, "details": ["Missing or invalid shares outstanding data"]}

    # conservative growth estimate from historical earnings
    historical_earnings = _extract_history(line_items_rows, "net_income")
    conservative_growth = 0.03
    if len(historical_earnings) >= 3 and historical_earnings[-1] > 0:
        historical_growth = (historical_earnings[0] / historical_earnings[-1]) ** (1 / (len(historical_earnings) - 1)) - 1
        historical_growth = max(-0.05, min(historical_growth, 0.15))
        conservative_growth = historical_growth * 0.7  # 30% haircut

    stage1_growth = min(conservative_growth, 0.08)
    stage2_growth = min(conservative_growth * 0.5, 0.04)
    terminal_growth = 0.025
    discount_rate = 0.10

    stage1_years = 5
    stage2_years = 5

    # Stage 1
    stage1_pv = 0.0
    for yr in range(1, stage1_years + 1):
        future = owner_earnings * (1 + stage1_growth) ** yr
        stage1_pv += future / (1 + discount_rate) ** yr

    # Stage 2
    stage1_final = owner_earnings * (1 + stage1_growth) ** stage1_years
    stage2_pv = 0.0
    for yr in range(1, stage2_years + 1):
        future = stage1_final * (1 + stage2_growth) ** yr
        stage2_pv += future / (1 + discount_rate) ** (stage1_years + yr)

    # Terminal
    final_earnings = stage1_final * (1 + stage2_growth) ** stage2_years
    terminal_earnings = final_earnings * (1 + terminal_growth)
    terminal_value = terminal_earnings / (discount_rate - terminal_growth)
    terminal_pv = terminal_value / (1 + discount_rate) ** (stage1_years + stage2_years)

    intrinsic_value = stage1_pv + stage2_pv + terminal_pv
    conservative_iv = intrinsic_value * 0.85  # 15% additional haircut

    details = [
        f"Three-stage DCF: Stage1 ({stage1_growth:.1%}/{stage1_years}y), "
        f"Stage2 ({stage2_growth:.1%}/{stage2_years}y), Terminal ({terminal_growth:.1%})",
        f"Stage 1 PV: ${stage1_pv:,.0f}",
        f"Stage 2 PV: ${stage2_pv:,.0f}",
        f"Terminal PV: ${terminal_pv:,.0f}",
        f"Total IV: ${intrinsic_value:,.0f}",
        f"Conservative IV (15% haircut): ${conservative_iv:,.0f}",
        f"Owner earnings: ${owner_earnings:,.0f}",
        f"Discount rate: {discount_rate:.1%}",
    ]

    return {
        "intrinsic_value": conservative_iv,
        "raw_intrinsic_value": intrinsic_value,
        "owner_earnings": owner_earnings,
        "assumptions": {
            "stage1_growth": stage1_growth,
            "stage2_growth": stage2_growth,
            "terminal_growth": terminal_growth,
            "discount_rate": discount_rate,
            "stage1_years": stage1_years,
            "stage2_years": stage2_years,
        },
        "details": details,
    }
