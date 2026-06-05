"""Shared utilities for agent modules — to_float, safe_ratio, signal builders.

Extracted from the original monolithic reports.py so each agent file
can import these without circular dependencies.
"""

import math
from typing import Any, Dict, List


def to_float(value: Any) -> float:
    """Safe float coercion; returns 0.0 on None / NaN / parse failures."""
    try:
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def safe_ratio_value(numerator: Any, denominator: Any) -> float:
    """Division that returns 0.0 when denominator <= 0 or None."""
    num = to_float(numerator)
    den = to_float(denominator)
    if den <= 0:
        return 0.0
    return num / den


def agent_signal_from_score(score: float) -> Dict[str, Any]:
    """Map a composite score (-4..+4) to signal + confidence dict."""
    bounded_score = max(-4.0, min(4.0, float(score)))
    if bounded_score >= 1.5:
        return {
            "signal": "bullish",
            "confidence": round(min(0.55 + bounded_score * 0.08, 0.92), 2),
        }
    if bounded_score <= -1.5:
        return {
            "signal": "bearish",
            "confidence": round(min(0.55 + abs(bounded_score) * 0.08, 0.92), 2),
        }
    return {
        "signal": "neutral",
        "confidence": round(0.5 + abs(bounded_score) * 0.05, 2),
    }


def agent_summary_text(agent_name: str, signal: str, ticker: str) -> str:
    """One-line natural-language summary for the UI."""
    summary_map: Dict[str, str] = {
        "bullish": f"{agent_name} currently leans constructive on {ticker}.",
        "bearish": f"{agent_name} currently sees more downside or balance-sheet risk in {ticker}.",
        "neutral": f"{agent_name} sees mixed evidence on {ticker} and does not have a strong directional edge.",
    }
    return summary_map.get(signal, summary_map["neutral"])


# ---- Helper: extract a list of numeric values across line-items history ----

def _extract_history(
    line_items_rows: List[Dict[str, Any]],
    field: str,
    *,
    require_positive: bool = False,
) -> List[float]:
    """Return a chronological list of *field* values from line-items rows.

    In alpha_lite the rows are typically oldest-first; we reverse to make
    index-0 the *most recent* period (which matches ai-hedge-fund conventions).
    """
    values: List[float] = []
    for row in reversed(list(line_items_rows or [])):
        val = to_float(row.get(field))
        if require_positive and val <= 0:
            continue
        values.append(val)
    return values


def _extract_history_from_metrics(
    metrics_rows: List[Dict[str, Any]],
    field: str,
    *,
    require_positive: bool = False,
) -> List[float]:
    """Same as _extract_history but for metrics rows (also reversed)."""
    values: List[float] = []
    for row in reversed(list(metrics_rows or [])):
        val = to_float(row.get(field))
        if require_positive and val <= 0:
            continue
        values.append(val)
    return values
