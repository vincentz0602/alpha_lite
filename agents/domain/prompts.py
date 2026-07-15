"""Prompt metadata for the skill-driven value research agent."""

from typing import Any, Dict, List


VALUE_RESEARCH_PROMPT: Dict[str, Any] = {
    "agent_id": "value_research",
    "label": "Value Research + DeepSeek",
    "methodology": "question-led research → deterministic evidence → bull/bear counter-thesis → validated DeepSeek answer",
    "system_prompt": (
        "先直接回答用户问题，再用业务模式、经营趋势和可审计财务技能构建因果论点。"
        "DeepSeek 使用同一组证据分别建立最强看多与看空论点，区分公司质量与证券估值，"
        "并受数据覆盖率和估值敏感度产生的 confidence cap 约束。"
    ),
    "analysis_rules": [
        "Business Model：客户、价值主张、收入与成本驱动、资本强度、周期性和护城河证据。",
        "Operating Trends：收入、利润、利润率和现金流的多期驱动、背离与拐点。",
        "Financial Strength：可用数据口径下的 9 项 Piotroski-style 检查；缺失项不按失败处理。",
        "Capital Efficiency：ROIC 相对 10% 筛选门槛、ROE、营业利润率和现金转化。",
        "Intrinsic Value：使用历史正常化 FCF，计算 bear/base/bull 三种情景和安全边际。",
        "Counter Thesis：使用同一证据构建并相互反驳 bull case 与 bear case。",
        "Result Validation：检查覆盖率、数据缺口与估值敏感度，并限制最终信心。",
        "DeepSeek 仅综合程序结果；调用失败时返回确定性 fallback。",
    ],
    "data_points": [
        "income statement, balance sheet, cash flow (up to 10 periods)",
        "ROE, ROIC, margins, liquidity, leverage, dilution and asset turnover",
        "free cash flow, cash, debt, market cap and valuation scenarios",
        "provider sources, as-of date, coverage and validation issues",
    ],
    "output_signal": "direct answer + causal thesis + variant view + bull/bear case + validation + next evidence",
    "sources": [
        "yennanliu/InvestSkill (MIT)",
        "TauricResearch/TradingAgents (Apache-2.0)",
        "ZhuLinsen/daily_stock_analysis (MIT)",
    ],
}


ALL_PROMPTS: Dict[str, Dict[str, Any]] = {"value_research": VALUE_RESEARCH_PROMPT}


def get_all_prompts() -> List[Dict[str, Any]]:
    return list(ALL_PROMPTS.values())


def get_prompt(agent_id: str) -> Dict[str, Any]:
    prompt = ALL_PROMPTS.get(str(agent_id or "").strip().lower())
    return dict(prompt) if prompt else {}
