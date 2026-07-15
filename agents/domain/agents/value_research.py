"""Skill-driven value research agent with DeepSeek synthesis."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List

from agents.domain.agents.base import AgentContext
from agents.domain.catalog import AGENT_LINE_ITEMS
from agents.domain.shared import agent_summary_text
from agents.domain.skills import evaluate_value_research_skills


_log = logging.getLogger(__name__)

_SYSTEM_PROMPT = """你是 Alpha Lite 的资深价值研究员。输入中的财务指标、趋势和估值已经由确定性程序计算。

工作顺序：
1. 先直接回答用户的问题。回答必须解释因果关系和商业含义，不能把指标换一种说法再念一遍。
2. 使用 business_model 说明谁付钱、为何付钱、收入/成本驱动、资本强度、周期性及护城河证据。缺少分部或客户数据时明确说不知道。
3. 使用 operating_trends 找出真正的经营驱动、拐点和利润/现金流背离；每个重要数字都要回答“这意味着什么”。
4. 基于相同证据建立最强 bull case 和 bear case，并各自指出对方最薄弱的假设。
5. 区分“公司质量”和“当前证券估值”。好公司不等于好价格，低估值不等于低风险。
6. 提出 variant view：市场可能错在哪里。证据不够时写“尚未建立差异化认知”，不能硬凑。
7. 先检查 result_validation，不得突破 confidence_cap；数据缺失时不能补造数字。

证据纪律：
- 只有输入中直接出现的内容才能写成“事实”。
- 客户类型、ARPU、留存率、切换成本、市场份额、资本强度、周期性、定价权等若未提供，只能标为“推断”或“未知”。
- 不得生成输入中没有的新数字，也不得自行改算估值倍数。
- business_model 必须拆成 facts、inferences、unknowns；thesis 的 evidence 必须能在输入中找到对应字段。
- answer 中凡是依赖推断的陈述，必须使用“可能”“推断”或“尚需验证”，不得用确定语气。

写作要求：结论先行、观点明确、少列数字、多讲驱动；仅返回 JSON，不输出交易指令或仓位建议。"""


def run(ctx: AgentContext) -> Dict[str, Any]:
    metrics_rows = _fetch_metrics(ctx, 10)
    line_item_rows = _fetch_line_items(ctx, 10)
    skills = evaluate_value_research_skills(ctx.snapshot, metrics_rows, line_item_rows)
    fallback = _fallback_decision(skills)
    synthesis = _deepseek_synthesis(
        ctx.symbol,
        skills,
        user_question=ctx.user_question,
        conversation=ctx.conversation,
    )
    decision = _merge_decision(fallback, synthesis, skills)
    thesis_text = "；".join(
        str(item.get("claim") or item) if isinstance(item, dict) else str(item)
        for item in decision.get("thesis") or []
    )

    return {
        "agent_id": "value_research",
        "agent_name": "Value Research",
        "signal": decision["signal"],
        "confidence": decision["confidence"],
        "summary": decision["answer"][:240] or agent_summary_text("Value Research", decision["signal"], ctx.symbol),
        "question_context": ctx.user_question,
        "reasoning": [item for item in [
            decision["answer"],
            f"核心论点：{thesis_text}" if thesis_text else "",
            f"差异化认知：{decision['variant_view']}",
            f"反方约束：{decision['bear_case']}",
            f"综合判断：{decision['reasoning']}",
        ] if item],
        "data_points": {
            "model": "deepseek-chat" if synthesis else "deterministic-fallback",
            "answer": decision["answer"],
            "business_model": decision["business_model"],
            "thesis": decision["thesis"],
            "variant_view": decision["variant_view"],
            "company_quality": decision["company_quality"],
            "valuation_status": decision["valuation_status"],
            "bull_case": decision["bull_case"],
            "bear_case": decision["bear_case"],
            "next_evidence": decision["next_evidence"],
            "validation": skills["result_validation"],
            "skills": skills,
        },
    }


def _fetch_metrics(ctx: AgentContext, limit: int) -> List[Dict[str, Any]]:
    if ctx.fetch_financial_metrics:
        return list(ctx.fetch_financial_metrics(ctx.symbol, ctx.end_date, ctx.period, limit).get("rows") or [])
    return [dict(ctx.snapshot.get("metrics") or {})]


def _fetch_line_items(ctx: AgentContext, limit: int) -> List[Dict[str, Any]]:
    if ctx.fetch_line_items:
        payload = ctx.fetch_line_items(ctx.symbol, ctx.end_date, ctx.period, limit, list(AGENT_LINE_ITEMS))
        return list(payload.get("rows") or [])
    return [dict(ctx.snapshot.get("line_items") or {})]


def _fallback_decision(skills: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    strength = float(skills["financial_strength"].get("score", 0))
    efficiency = float(skills["capital_efficiency"].get("score", 0))
    valuation = float(skills["intrinsic_value"].get("score", 0))
    company_score = strength * 0.5 + efficiency * 0.5
    combined = company_score * 0.65 + valuation * 0.35
    if company_score >= 0.67 and valuation >= 0.67:
        signal = "bullish"
    elif company_score < 0.34 or valuation == 0:
        signal = "bearish"
    else:
        signal = "neutral"
    confidence_cap = float(skills["result_validation"].get("confidence_cap", 0.5))
    raw_confidence = 0.5 + abs(combined - 0.5) * 0.6
    return {
        "signal": signal,
        "confidence": round(min(raw_confidence, confidence_cap), 4),
        "company_quality": _company_quality(company_score),
        "valuation_status": str(skills["intrinsic_value"].get("status") or "unknown"),
        "answer": (
            f"现有证据显示，公司质量为 {_company_quality(company_score)}，但估值状态为 "
            f"{skills['intrinsic_value'].get('status', 'unknown')}。由于缺少足够的定性业务证据，"
            "当前只能形成财务层面的初步判断，不能可靠回答商业模式或竞争优势问题。"
        ),
        "business_model": "缺少足够的公司业务描述，无法可靠拆解客户、产品、收入来源和护城河。",
        "thesis": [
            {"claim": "资本效率与财务强度决定公司质量", "evidence": f"company score {company_score:.0%}", "implication": "需要结合历史趋势判断可持续性"},
            {"claim": "估值决定好公司是否是好投资", "evidence": f"intrinsic value status {skills['intrinsic_value'].get('status')}", "implication": "估值假设必须经敏感性检验"},
        ],
        "variant_view": "尚未建立差异化认知。",
        "bull_case": _join_evidence(skills["counter_thesis"].get("positive_evidence"), "现有证据尚不足以形成强看多论点。"),
        "bear_case": _join_evidence(skills["counter_thesis"].get("risk_evidence"), "现有证据尚未暴露明确反方信号，但仍需验证数据完整性。"),
        "reasoning": f"公司质量得分 {company_score:.0%}，内在价值评分 {valuation:.0%}，结论受数据校验上限约束。",
        "next_evidence": list(skills["result_validation"].get("issues") or []),
    }


def _deepseek_synthesis(
    symbol: str,
    skills: Dict[str, Dict[str, Any]],
    user_question: str = "",
    conversation: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any] | None:
    try:
        from alpha_lite.llm import call_llm_json

        result = call_llm_json(
            system_prompt=_SYSTEM_PROMPT,
            user_message=(
                f"证券代码：{symbol}\n"
                f"用户当前问题：{user_question or '请形成价值投资研究结论'}\n"
                f"最近对话：{json.dumps(_conversation_excerpt(conversation or []), ensure_ascii=False)}\n"
                f"经程序计算的研究技能结果：\n{json.dumps(skills, ensure_ascii=False, default=str)}\n\n"
                "返回字段：signal(bullish|bearish|neutral), confidence(0-100), "
                "company_quality(strong|mixed|weak), valuation_status(attractive|fair|expensive|insufficient_data), "
                "answer(直接回答用户问题，2-4段，并标明关键推断), "
                "business_model({facts:[], inferences:[], unknowns:[]}), "
                "thesis(数组，每项含claim/evidence/implication), variant_view, bull_case, bear_case, "
                "reasoning(最终判断，不超过200字), next_evidence(数组)。"
            ),
            temperature=0.15,
            max_tokens=1000,
        )
        return result if isinstance(result, dict) else None
    except Exception as error:
        _log.warning("Value Research DeepSeek synthesis failed: %s", error)
        return None


def _merge_decision(
    fallback: Dict[str, Any],
    synthesis: Dict[str, Any] | None,
    skills: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    if not synthesis:
        return fallback
    merged = dict(fallback)
    signal = str(synthesis.get("signal") or "").lower()
    if signal in {"bullish", "bearish", "neutral"}:
        merged["signal"] = signal
    merged["confidence"] = _confidence(synthesis.get("confidence"), fallback["confidence"])
    merged["confidence"] = min(merged["confidence"], float(skills["result_validation"].get("confidence_cap", 0.5)))
    for field in ["company_quality", "valuation_status", "answer", "variant_view", "bull_case", "bear_case", "reasoning"]:
        value = synthesis.get(field)
        if isinstance(value, str) and value.strip():
            merged[field] = value.strip()
    business_model = synthesis.get("business_model")
    if isinstance(business_model, dict):
        merged["business_model"] = {
            "facts": list(business_model.get("facts") or [])[:8],
            "inferences": list(business_model.get("inferences") or [])[:8],
            "unknowns": list(business_model.get("unknowns") or [])[:8],
        }
    elif isinstance(business_model, str) and business_model.strip():
        merged["business_model"] = business_model.strip()
    evidence = synthesis.get("next_evidence")
    if isinstance(evidence, list):
        merged["next_evidence"] = [str(item).strip() for item in evidence if str(item).strip()][:6]
    thesis = synthesis.get("thesis")
    if isinstance(thesis, list):
        merged["thesis"] = thesis[:5]
    return merged


def _confidence(value: Any, fallback: float) -> float:
    try:
        numeric = float(value)
        if numeric > 1:
            numeric /= 100.0
        return round(max(0.0, min(1.0, numeric)), 4)
    except (TypeError, ValueError):
        return fallback


def _company_quality(score: float) -> str:
    if score >= 0.67:
        return "strong"
    if score >= 0.34:
        return "mixed"
    return "weak"


def _join_evidence(values: Any, fallback: str) -> str:
    items = [str(item) for item in values or [] if str(item)]
    return "；".join(items[:5]) if items else fallback


def _conversation_excerpt(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    excerpt: List[Dict[str, str]] = []
    for message in messages[-6:]:
        content = str(message.get("content") or "").strip()
        if content:
            excerpt.append({"role": str(message.get("role") or "assistant"), "content": content[:1200]})
    return excerpt
