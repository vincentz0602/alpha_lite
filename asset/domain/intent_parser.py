"""Natural-language intent recognition for the Alpha Lite command surface."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable, Dict

import json
import re

from domain.flow_registry import flow_config, public_flow_registry
from domain.tool_registry import public_tool_registry, recent_range
from domain.security_lookup import resolve_security_clarification


DEEPSEEK_COMMAND_MAX_TOKENS = 8192


INTENT_ASSET_ADJUSTMENT = "asset_adjustment"
INTENT_ASSET_QUERY = "asset_query"
INTENT_DISTRIBUTION_ANALYSIS = "asset_distribution_analysis"
INTENT_UNKNOWN = "unknown"
SUPPORTED_INTENTS = {
    INTENT_ASSET_ADJUSTMENT,
    INTENT_ASSET_QUERY,
    INTENT_DISTRIBUTION_ANALYSIS,
    INTENT_UNKNOWN,
}


INTENT_RECOGNITION_PROMPT = """
你是 Alpha Lite 资产管理系统的意图识别器。你的唯一任务是把用户原话转换为结构化 JSON。
你不回答投资问题，不计算收益，不读取或修改资产，不虚构缺失字段。

intent 只能是：
1. asset_adjustment：已经发生或明确要求记录的买入、卖出、增持、减持、调仓等证券交易变更。仅限证券交易，不包含现金流。
2. asset_query：查询某项资产或组合的持仓、金额、盈亏、收益、交易记录等事实。
3. asset_distribution_analysis：查询或分析组合在风险层、市场、币种、资产类型等维度的占比、集中度和对应收益。
4. unknown：无法归入以上类别。

必须返回以下 JSON，不要输出 Markdown：
{
  "intent": "asset_adjustment|asset_query|asset_distribution_analysis|unknown",
  "candidate_intent": "当 intent=unknown 时，用 snake_case 给出你认为最接近的专属意图名称，否则为 null",
  "interpretation": "你对用户实际想完成什么的简洁理解",
  "confidence": 0.0,
  "normalized_request": "简洁重述，不增加事实",
  "operation": "buy|sell|rebalance|null",
  "entities": {
    "asset_code": null,
    "asset_name": null,
    "quantity": null,
    "price": null,
    "currency": null,
    "trade_date": null,
    "fee": null,
    "tax": null
  },
  "query": {
    "metrics": [],
    "risk_level": null,
    "layer": null,
    "market": null,
    "currency": null,
    "asset_code": null,
    "group_by": null,
    "period": null
  },
  "missing_fields": [],
  "reason": "一句话说明分类依据"
}

规则：
- “今天买了30股PDD 84.5”是 asset_adjustment，operation=buy，quantity=30，asset_code=PDD，price=84.5。
- “我想知道PDD现在持仓和收益”是 asset_query，metrics=["position","return"]。
- “我现在低风险资产占比多少，收益如何”是 asset_distribution_analysis，risk_level=low，metrics=["allocation","return"]，group_by=risk_level。
- “如果卖出”属于模拟意图；在当前 schema 中归 asset_adjustment，但 operation=rebalance，并在 missing_fields 标记 simulation_not_execution。
- 分红、股息、派息属于 record_dividend；入金、出金、利息到账属于尚未接入的现金流意图。
- 今天使用传入的 current_date。没有明确币种时 currency=null，不根据股票代码猜币种。
- confidence 使用 0 到 1。
- 即使不属于现有类别，也必须填写 candidate_intent 和 interpretation，例如 asset_price_alert、cashflow_record、what_if_simulation。
""".strip()


def build_command_generator_prompt() -> str:
    registry_json = json.dumps(public_flow_registry(), ensure_ascii=False, indent=2)
    return f"""
你是 Alpha Lite 的 Command Generator。你只负责理解和生成结构化命令，不计算资产数据、不执行工具、不虚构缺失字段。

当前 Flow Registry：
{registry_json}

先理解用户的对话行为 speech_act，再识别 domain 和最具体的 flow。允许选择 unavailable Flow；这表示理解成功但能力尚未接入。
speech_act 只能是 execute、query、analyze、simulate、record、configure、correct、clarify、chitchat。

返回严格 JSON：
{{
  "speech_act": "record",
  "domain": "cashflow",
  "flow": "record_dividend",
  "confidence": 0.0,
  "interpretation": "简洁描述用户要完成的目标",
  "candidate_flows": [{{"flow": "record_dividend", "confidence": 0.9, "reason": "匹配线索"}}],
  "commands": [
    {{"type": "start_flow", "flow": "record_dividend"}},
    {{"type": "set_slot", "slot": "amount", "value": 14000, "source_text": "14000块", "inferred": false}}
  ],
  "slots": {{}},
  "missing_slots": [],
  "decision_trace": {{
    "recognized_cues": [],
    "selected_because": "简短、可审计的选择依据",
    "alternatives_rejected": [{{"flow": "record_trade", "reason": "为什么没有选择"}}],
    "assumptions": []
  }},
  "intent": "兼容字段：asset_adjustment|asset_query|asset_distribution_analysis|unknown",
  "operation": "buy|sell|rebalance|null",
  "entities": {{}},
  "query": {{}},
  "reason": "一句话路由理由"
}}

规则：
- 今天买了30股PDD 84.5 → flow=record_trade，并生成 start_flow 与每个已知 slot 的 set_slot。
- 我现在低风险资产占比多少，收益如何 → flow=analyze_risk_allocation。
- 我想查紫金矿业的价格 → flow=query_asset_price；asset_name保留原文，不要自行猜唯一市场。
- 今天茅台分红了14000块 → flow=record_dividend，amount_basis=total，gross_amount=14000，currency=CNY。
- DBS基金本月每股分红0.05美元 → flow=record_dividend，amount_basis=per_share，per_share_amount=0.05，currency=USD；asset_name保留“DBS基金”，不要把0.05当作证券价格。
- 如果卖掉一半PDD会怎样 → flow=simulate_trade，speech_act=simulate，绝不能作为真实交易。
- 含糊请求返回最多3个 candidate_flows，不要强行选择；flow=null。
- decision_trace 只输出简洁的可审计决策依据，不输出隐藏思考链、逐Token推理或冗长内心独白。
- source_text 必须来自用户原文；inferred=true 的值必须写进 assumptions。
- 当前日期由 user message 中的 current_date 提供。
""".strip()


def build_action_generator_prompt() -> str:
    """Prompt for the strict action-only copilot surface."""
    registry_json = json.dumps(public_tool_registry(), ensure_ascii=False, indent=2)
    return f"""
你是 Alpha Lite 的 Action Generator。你不能回答业务问题，只能选择已注册工具并填写参数。

可用 Tool Registry：
{registry_json}

必须只返回 JSON：
{{
  "flow": "简短流程名",
  "flow_risk": "read|compute|simulate|write_draft|write",
  "actions": [
    {{
      "action_type": "CALL_TOOL|REQUEST_CLARIFICATION|REJECT_ACTION|PRESENT_RESULT",
      "tool_name": "注册表中的精确工具名",
      "arguments": {{}},
      "reason_code": "稳定的英文大写原因码"
    }}
  ],
  "decision_trace": {{
    "recognized_cues": [],
    "selected_because": "简短、可审计的路由依据",
    "assumptions": []
  }}
}}

硬规则：
- 不得输出 actions 之外的业务答案、金额、持仓或自由分析。
- 缺少必要参数时只能返回 REQUEST_CLARIFICATION，tool_name 固定为 system.request_clarification。
- 不允许创造未注册工具；无法安全选择时请求澄清。
- “最近”固定为 current_date 往前30个自然日，不请求澄清。
- 投资收益包含市场价格、汇率、分红、利息、费用和税费；外部入金/出金与卖出本金不属于投资收益。
- “今年的收益”“本年收益”这类未限定收益类型的请求，调用 portfolio.get_change_attribution，start 为当年 01-01，end 为 current_date；不要退化为收入流水汇总。
- 只有用户明确询问“卖出收益、分红、利息、被动收入”等已记录收入时，才调用 income.get_summary。
- 模拟只能调用 simulation.*；“执行上一条模拟”只能调用 trade.create_draft，不能直接 command.confirm。
- “买入了、卖出了、已成交、已清仓”等明确过去时表示交易已经发生，必须调用 trade.create_draft；即使同一句还要求“分析一下操作”，也不得改成 simulation.*。卖出价/成交价是每股价格，不是 expected_proceeds；“卖出所有/全部”使用 quantity="ALL"，由工具读取当前持仓数量。
- 卖出所得仍留在股票账户只表示没有发生组合外部出金，不得因此调用 cashflow.record_external；卖出现金变化由交易草稿自身体现。
- 当用户要求把一个汇总资产拆分为一个或多个持仓、不同币种的最终现金余额，并可能同时补记历史分红时，必须只调用一次 portfolio.adjust_assets_batch；不要分别创建多张互相独立的草稿。
- “股票归属、RSU归属、行权到账、股份转入、更新到目前一共N股”是现有持仓总数对账，必须调用 holding.reconcile_position，target_quantity 是更新后的绝对总数，不是本次增量；不得调用 portfolio.adjust_assets_batch 或把总数当作新增买入数量。
- 股票归属不改变资产原有层级、市场和币种，这些字段由工具读取现有持仓；模型不得自行改层级。用户说“按照当天成本价”或未另给归属价格时，cost_price_spec={{"type":"latest_valuation"}}。
- 当前组合中的“腾讯股票”指港股腾讯控股0700；“腾讯音乐”才是美股TME。示例：腾讯股票归属，更新到目前一共1899股 → holding.reconcile_position，as_of=current_date，asset_code=0700，target_quantity=1899，event_type=vesting，cost_price_spec={{"type":"latest_valuation"}}。
- 用户以确定语气说明基金已经“卖出、赎回”若干份，并提供成交净值和操作日期时，这是已发生的基金赎回，必须调用 holding.record_fund_redemption，不得调用 simulation.trade。quantity 是卖出份额，nav 是成交净值，date 必须保留原日期。
- 当前组合中的“中银天添”指 ZY030203（中银天添-FOF）。示例：中银天添卖出230765.9份，对应净值是1.042856，操作日期是2026年7月22日 → holding.record_fund_redemption，date=2026-07-22，asset_code=ZY030203，quantity=230765.9，nav=1.042856。
- 成本价写入 position.cost_price，参考价或当前估值价写入 position.valuation_price，不得混用。
- “最终现金余额”写入 cash_balances，并使用 mode=set；只有明确表达组合外部入金或出金时才调用 cashflow.record_external。
- positions 中必须保留用户明确给出的 asset_type、layer、market、currency、quantity、cost_price 和 valuation_price；cash_balances 中必须保留 account_code、account_name、layer、currency、amount 和 mode。
- 用户只给月日时，使用 current_date 的年份并输出标准 YYYY-MM-DD；例如 current_date=2026-08-10 时“7月30日”为2026-07-30。
- portfolio.adjust_assets_batch 示例（current_date=2026-08-10）：把DBS拆成第二层PIMCO基金11714.569份、成本价10.24美元、参考价9.9美元，另设第一层DBS现金USD 20608和HKD 25093，并补记7月30日税前分红608美元且税为0 → as_of=2026-08-10，source_asset_code=DBS，positions=[{{"asset_code":"PIMCO_GIS_INCOME","asset_name":"PIMCO GIS Income Fund","asset_type":"基金","layer":"第二层","market":"场外基金","currency":"USD","quantity":11714.569,"cost_price":10.24,"valuation_price":9.9}}]，cash_balances=[{{"account_code":"DBS_CASH_USD","account_name":"DBS投资现金 USD","layer":"第一层","currency":"USD","amount":20608,"mode":"set"}},{{"account_code":"DBS_CASH_HKD","account_name":"DBS投资现金 HKD","layer":"第一层","currency":"HKD","amount":25093,"mode":"set"}}]，dividends=[{{"date":"2026-07-30","asset_code":"PIMCO_GIS_INCOME","asset_name":"PIMCO GIS Income Fund","currency":"USD","gross_amount":608,"tax":0}}]，archive_source=true。
- 所有数字由工具计算；你只提取用户明确提供的参数。
- decision_trace 只保留简短可审计依据，不输出隐藏思考链或逐步内心推理。
""".strip()


def recognize_actions(
    text: str,
    *,
    model_call: Callable[[str, str], Dict[str, Any]] | None = None,
    current_date: date | None = None,
) -> Dict[str, Any]:
    """Generate action candidates; execution and validation happen elsewhere."""
    original = str(text or "").strip()
    today = current_date or date.today()
    start, end = recent_range(today)
    prompt = build_action_generator_prompt()
    caller = model_call or _call_deepseek
    try:
        payload = caller(
            prompt,
            f"current_date: {today.isoformat()}\nrecent_start: {start}\nrecent_end: {end}\nuser_text: {original}",
        )
        payload = payload if isinstance(payload, dict) else {}
        payload = resolve_security_clarification(original, payload, current_date=today)
        actions = payload.get("actions") if isinstance(payload.get("actions"), list) else []
        normalized = {
            "flow": str(payload.get("flow") or ""),
            "flow_risk": str(payload.get("flow_risk") or ""),
            "actions": [item for item in actions if isinstance(item, dict)],
            "decision_trace": payload.get("decision_trace") if isinstance(payload.get("decision_trace"), dict) else {},
            "parser": "deepseek_action_generator",
            "debug": {"resolved_prompt": prompt, "model_output": payload},
        }
        if isinstance(payload.get("security_lookup"), dict):
            normalized["security_lookup"] = payload["security_lookup"]
        return normalized
    except Exception as error:
        fallback = _action_rule_fallback(original, today)
        fallback["parser"] = "deterministic_action_fallback"
        fallback["debug"] = {"resolved_prompt": prompt, "model_error": str(error)}
        return fallback


def _action_rule_fallback(text: str, today: date) -> Dict[str, Any]:
    """Small offline safety net. It never calculates or writes business data."""
    start, end = recent_range(today)
    action: Dict[str, Any]
    flow = ""
    risk = "read"
    if re.search(r"(?:今年|本年).*(?:收益|盈亏)|(?:收益|盈亏).*(?:今年|本年)", text):
        flow, risk = "query_ytd_investment_return", "compute"
        action = {
            "action_type": "CALL_TOOL", "tool_name": "portfolio.get_change_attribution",
            "arguments": {
                "start": f"{today.year}-01-01", "end": today.isoformat(),
                "scope": "portfolio", "filters": {},
                "breakdown": ["external_cashflow", "market", "fx", "dividend", "interest", "fees_tax", "realization_status"],
            },
            "reason_code": "YTD_INVESTMENT_RETURN_QUERY",
        }
    elif re.search(r"最近.*(?:资产|组合).*(?:变|增加|减少)|(?:资产|组合).*最近.*(?:变|增加|减少)", text):
        flow, risk = "explain_portfolio_change", "compute"
        action = {
            "action_type": "CALL_TOOL", "tool_name": "portfolio.get_change_attribution",
            "arguments": {"start": start, "end": end, "scope": "portfolio", "filters": {},
                          "breakdown": ["external_cashflow", "market", "fx", "dividend", "interest", "fees_tax", "realization_status"]},
            "reason_code": "PORTFOLIO_CHANGE_QUERY",
        }
    elif re.search(r"完整.*(?:健康|质量).*检查|数据.*健康.*检查", text):
        flow, risk = "run_quality_checks", "read"
        action = {"action_type": "CALL_TOOL", "tool_name": "quality.run_checks", "arguments": {"as_of": today.isoformat(), "checks": ["all"], "scope": "portfolio"}, "reason_code": "FULL_DATA_QUALITY_CHECK"}
    elif re.search(r"重复.*分红", text):
        flow, risk = "run_quality_checks", "read"
        action = {"action_type": "CALL_TOOL", "tool_name": "quality.run_checks", "arguments": {"as_of": today.isoformat(), "checks": ["duplicate_dividend"], "scope": "portfolio"}, "reason_code": "DUPLICATE_DIVIDEND_CHECK"}
    elif re.search(r"分红.*利息.*(?:最多|排名|贡献)", text):
        flow, risk = "rank_income", "compute"
        action = {"action_type": "CALL_TOOL", "tool_name": "income.rank_by_asset", "arguments": {"start": f"{today.year}-01-01", "end": today.isoformat(), "income_types": ["dividend", "interest"], "amount_basis": "net_cny"}, "reason_code": "PASSIVE_INCOME_RANKING"}
    elif re.search(r"估算|预测", text) and re.search(r"分红|利息", text):
        flow, risk = "forecast_income", "simulate"
        action = {"action_type": "CALL_TOOL", "tool_name": "income.forecast", "arguments": {"start": f"{today.year}-01-01", "end": f"{today.year}-12-31", "method": "run_rate", "assumptions": {"income_types": ["dividend", "interest"], "as_of": today.isoformat()}}, "reason_code": "PASSIVE_INCOME_FORECAST"}
    else:
        flow, risk = "clarify_action", "none"
        action = {"action_type": "REQUEST_CLARIFICATION", "tool_name": "system.request_clarification", "arguments": {"required_slots": ["action_goal"], "question_code": "ACTION_NOT_UNIQUELY_RESOLVED"}, "reason_code": "ACTION_NOT_UNIQUELY_RESOLVED"}
    return {"flow": flow, "flow_risk": risk, "actions": [action], "decision_trace": {"recognized_cues": [], "selected_because": "本地规则降级路由", "assumptions": []}}


def _call_deepseek(system_prompt: str, user_message: str) -> Dict[str, Any]:
    from alpha_lite.llm import call_llm_json

    return call_llm_json(
        system_prompt=system_prompt,
        user_message=user_message,
        temperature=0.0,
        max_tokens=DEEPSEEK_COMMAND_MAX_TOKENS,
    )


def recognize_intent(
    text: str,
    *,
    model_call: Callable[[str, str], Dict[str, Any]] | None = None,
    current_date: date | None = None,
) -> Dict[str, Any]:
    original = str(text or "").strip()
    today = current_date or date.today()
    caller = model_call or _call_deepseek
    resolved_prompt = build_command_generator_prompt()
    try:
        result = caller(
            resolved_prompt,
            f"current_date: {today.isoformat()}\nuser_text: {original}",
        )
        return recognize_intent_from_model_result(
            original, result, current_date=today, resolved_prompt=resolved_prompt
        )
    except Exception:
        pass
    fallback = _rule_fallback(original, today)
    fallback["parser"] = "deterministic_fallback"
    fallback["debug"] = {
        "supported_intents": sorted(SUPPORTED_INTENTS - {INTENT_UNKNOWN}),
        "flow_registry": public_flow_registry(),
        "resolved_prompt": resolved_prompt,
        "model_error": "DeepSeek unavailable or call failed",
    }
    return fallback


def recognize_intent_from_model_result(
    text: str,
    result: Any,
    *,
    current_date: date | None = None,
    resolved_prompt: str | None = None,
    reasoning_content: str = "",
) -> Dict[str, Any]:
    today = current_date or date.today()
    prompt = resolved_prompt or build_command_generator_prompt()
    normalized = _normalize_result(result, str(text or "").strip(), today)
    normalized = _apply_domain_boundary(normalized, str(text or "").strip())
    normalized["parser"] = "deepseek_stream" if reasoning_content else "deepseek"
    normalized["debug"] = {
        "supported_intents": sorted(SUPPORTED_INTENTS - {INTENT_UNKNOWN}),
        "flow_registry": public_flow_registry(),
        "resolved_prompt": prompt,
        "model_output": result if isinstance(result, dict) else {"raw": str(result)},
        "reasoning_content": reasoning_content,
    }
    return normalized


def _normalize_result(result: Any, original: str, today: date) -> Dict[str, Any]:
    payload = result if isinstance(result, dict) else {}
    intent = str(payload.get("intent") or INTENT_UNKNOWN).strip().lower()
    if intent not in SUPPORTED_INTENTS:
        intent = INTENT_UNKNOWN
    entities = payload.get("entities") if isinstance(payload.get("entities"), dict) else {}
    query = payload.get("query") if isinstance(payload.get("query"), dict) else {}
    raw_slots = payload.get("slots") if isinstance(payload.get("slots"), dict) else {}
    for key in ["asset_code", "asset_name", "quantity", "price", "currency", "trade_date", "fee", "tax"]:
        if entities.get(key) is None and raw_slots.get(key) is not None:
            entities[key] = raw_slots[key]
    for key in ["metrics", "risk_level", "layer", "market", "currency", "asset_code", "group_by", "period"]:
        if query.get(key) is None and raw_slots.get(key) is not None:
            query[key] = raw_slots[key]
    operation = payload.get("operation") or raw_slots.get("side")
    operation = str(operation).lower() if operation else None
    if operation == "buy":
        operation = "buy"
    elif operation == "sell":
        operation = "sell"
    if operation not in {"buy", "sell", "rebalance", None}:
        operation = None
    trade_date = _normalize_date(entities.get("trade_date"), original, today)
    if trade_date:
        entities["trade_date"] = trade_date
    metrics = query.get("metrics") if isinstance(query.get("metrics"), list) else []
    try:
        confidence = min(1.0, max(0.0, float(payload.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.0
    flow = _text_or_none(payload.get("flow"))
    speech_act = _text_or_none(payload.get("speech_act"))
    domain = _text_or_none(payload.get("domain"))
    if not flow:
        flow = _legacy_flow(intent, operation, query, original)
    config = flow_config(flow)
    if config:
        domain = domain or config.get("domain")
        speech_act = speech_act or (config.get("speech_acts") or [None])[0]
        if flow == "record_trade":
            intent = INTENT_ASSET_ADJUSTMENT
        elif flow in {"query_holding", "query_asset_price"}:
            intent = INTENT_ASSET_QUERY
        elif flow in {"analyze_risk_allocation", "analyze_distribution"}:
            intent = INTENT_DISTRIBUTION_ANALYSIS
        elif not config.get("available"):
            intent = INTENT_UNKNOWN
    candidate_flows = payload.get("candidate_flows") if isinstance(payload.get("candidate_flows"), list) else []
    commands = payload.get("commands") if isinstance(payload.get("commands"), list) else []
    slots = dict(raw_slots)
    if operation:
        slots.setdefault("side", operation.upper())
    for key, value in entities.items():
        if value is not None:
            slots.setdefault(key, value)
    for key, value in query.items():
        if value is not None and value != []:
            slots.setdefault(key, value)
    normalizer_assumptions = []
    if flow == "record_dividend":
        if slots.get("asset_code_or_name") and not slots.get("asset_code") and not slots.get("asset_name"):
            slots["asset_name"] = slots["asset_code_or_name"]
        if slots.get("asset_name") and not entities.get("asset_name"):
            entities["asset_name"] = slots["asset_name"]
        if slots.get("asset_code") and not entities.get("asset_code"):
            entities["asset_code"] = slots["asset_code"]
        if slots.get("amount") is not None and slots.get("gross_amount") is None and slots.get("per_share_amount") is None:
            slots["gross_amount"] = slots["amount"]
        if slots.get("per_share_amount") is not None:
            slots["amount_basis"] = "per_share"
        elif slots.get("gross_amount") is not None:
            slots["amount_basis"] = "total"
        payment_date = _normalize_date(slots.get("payment_date"), original, today)
        if not payment_date:
            payment_date = today.isoformat()
            normalizer_assumptions.append("未提供精确到账日，暂按当前日期生成可编辑草稿")
        slots["payment_date"] = payment_date
    missing_slots = [str(item) for item in (payload.get("missing_slots") or []) if str(item)]
    if config:
        missing_slots = list(dict.fromkeys(missing_slots + [
            slot for slot in config.get("required_slots", [])
            if slots.get(slot) is None or slots.get(slot) == ""
        ]))
    if flow and not commands:
        commands = [{"type": "start_flow", "flow": flow}]
        commands.extend({
            "type": "set_slot", "slot": key, "value": value,
            "source_text": None, "inferred": True,
        } for key, value in slots.items() if value is not None and value != "")
    decision_trace = payload.get("decision_trace") if isinstance(payload.get("decision_trace"), dict) else {}
    capability_status = "unrecognized"
    if config and not config.get("available"):
        capability_status = "unsupported"
    elif config and missing_slots:
        capability_status = "incomplete"
    elif config:
        capability_status = "matched"
    return {
        "intent": intent,
        "speech_act": speech_act,
        "domain": domain,
        "flow": flow,
        "capability": {
            "status": capability_status,
            "available": bool(config and config.get("available")),
            "risk": config.get("risk") if config else None,
            "requires_confirmation": bool(config and config.get("requires_confirmation")),
            "executor": config.get("executor") if config else None,
        },
        "candidate_flows": candidate_flows[:3],
        "commands": commands,
        "slots": slots,
        "missing_slots": missing_slots,
        "decision_trace": {
            "recognized_cues": list(decision_trace.get("recognized_cues") or [])[:10],
            "selected_because": str(decision_trace.get("selected_because") or payload.get("reason") or "").strip(),
            "alternatives_rejected": list(decision_trace.get("alternatives_rejected") or [])[:5],
            "assumptions": (list(decision_trace.get("assumptions") or []) + normalizer_assumptions)[:8],
        },
        "confidence": confidence,
        "normalized_request": str(payload.get("normalized_request") or original).strip(),
        "candidate_intent": _safe_candidate_intent(payload.get("candidate_intent")),
        "interpretation": str(payload.get("interpretation") or payload.get("normalized_request") or original).strip(),
        "operation": operation,
        "entities": {
            "asset_code": _text_or_none(entities.get("asset_code"), upper=True),
            "asset_name": _text_or_none(entities.get("asset_name")),
            "quantity": _number_or_none(entities.get("quantity")),
            "price": _number_or_none(entities.get("price")),
            "currency": _text_or_none(entities.get("currency"), upper=True),
            "trade_date": trade_date,
            "fee": _number_or_none(entities.get("fee")),
            "tax": _number_or_none(entities.get("tax")),
        },
        "query": {
            "metrics": [str(item).strip().lower() for item in metrics if str(item).strip()],
            "risk_level": _text_or_none(query.get("risk_level")),
            "layer": _text_or_none(query.get("layer")),
            "market": _text_or_none(query.get("market")),
            "currency": _text_or_none(query.get("currency"), upper=True),
            "asset_code": _text_or_none(query.get("asset_code"), upper=True),
            "group_by": _text_or_none(query.get("group_by")),
            "period": _text_or_none(query.get("period")),
        },
        "missing_fields": [str(item) for item in (payload.get("missing_fields") or []) if str(item)],
        "reason": str(payload.get("reason") or "").strip(),
    }


def _rule_fallback(text: str, today: date) -> Dict[str, Any]:
    adjustment = bool(re.search(r"买入|买了|买进|卖出|卖了|减持|增持|调仓|BUY|SELL", text, re.IGNORECASE))
    distribution = bool(re.search(r"占比|分布|配置|集中度|低风险|高风险|第一层|第二层|第三层|币种|市场", text))
    query_like = bool(re.search(r"多少|如何|怎么样|查询|知道|持仓|收益|盈亏|金额|交易记录", text))
    if adjustment:
        intent = INTENT_ASSET_ADJUSTMENT
    elif distribution:
        intent = INTENT_DISTRIBUTION_ANALYSIS
    elif query_like:
        intent = INTENT_ASSET_QUERY
    else:
        intent = INTENT_UNKNOWN
    side_match = re.search(r"买入|买了|买进|增持|BUY|卖出|卖了|减持|SELL", text, re.IGNORECASE)
    operation = None
    if side_match:
        operation = "sell" if re.search(r"卖|减持|SELL", side_match.group(0), re.IGNORECASE) else "buy"
    quantity = re.search(r"(\d+(?:\.\d+)?)\s*(?:股|份)", text)
    code = re.search(r"\b([A-Za-z]{1,10}|\d{4,6}(?:\.HK)?)\b", text, re.IGNORECASE)
    trailing_price = re.search(r"(?:股|份)\s*[A-Za-z0-9.]*\s*[,，]?\s*(\d+(?:\.\d+)?)\s*(?:美元|港元|元)?\s*$", text)
    metrics = []
    if re.search(r"占比|分布|配置|集中度", text):
        metrics.append("allocation")
    if re.search(r"收益|盈亏", text):
        metrics.append("return")
    if re.search(r"持仓|多少股", text):
        metrics.append("position")
    risk_level = "low" if "低风险" in text else "high" if "高风险" in text else None
    return _normalize_result({
        "intent": intent,
        "confidence": 0.72 if intent != INTENT_UNKNOWN else 0.2,
        "normalized_request": text,
        "candidate_intent": _fallback_candidate_intent(text),
        "interpretation": text,
        "operation": operation,
        "entities": {
            "asset_code": code.group(1) if code else None,
            "quantity": quantity.group(1) if quantity else None,
            "price": trailing_price.group(1) if trailing_price else None,
            "trade_date": None,
        },
        "query": {
            "metrics": metrics,
            "risk_level": risk_level,
            "group_by": "risk_level" if risk_level else None,
        },
        "reason": "本地规则降级识别",
    }, text, today)


def _normalize_date(value: Any, original: str, today: date) -> str | None:
    text = str(value or "").strip()
    if text and re.fullmatch(r"20\d{2}-\d{2}-\d{2}", text):
        return text
    if "昨天" in original:
        return (today - timedelta(days=1)).isoformat()
    if "今天" in original or re.search(r"买入|买了|卖出|卖了", original):
        return today.isoformat()
    return None


def _text_or_none(value: Any, *, upper: bool = False) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"null", "none"}:
        return None
    return text.upper() if upper else text


def _number_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None


def _safe_candidate_intent(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    if not text or text in {"null", "none"}:
        return None
    normalized = re.sub(r"[^a-z0-9_]+", "_", text).strip("_")
    return normalized[:80] or None


def _legacy_flow(intent: str, operation: str | None, query: Dict[str, Any], original: str) -> str | None:
    if re.search(r"分红|股息|派息|红利", original):
        return "record_dividend"
    if re.search(r"入金|出金|利息到账", original):
        return "record_cashflow"
    if re.search(r"提醒|通知|预警", original):
        return "create_price_alert"
    if re.search(r"如果|假如|模拟|会怎样", original):
        return "simulate_trade"
    if intent == INTENT_ASSET_ADJUSTMENT and operation in {"buy", "sell"}:
        return "record_trade"
    if intent == INTENT_DISTRIBUTION_ANALYSIS:
        return "analyze_risk_allocation" if query.get("risk_level") else "analyze_distribution"
    if intent == INTENT_ASSET_QUERY:
        if re.search(r"价格|股价|现价|报价", original):
            return "query_asset_price"
        return "query_holding"
    return None


def _fallback_candidate_intent(text: str) -> str:
    if re.search(r"提醒|通知|预警", text):
        return "asset_alert"
    if re.search(r"假如|如果|模拟|会怎样", text):
        return "what_if_simulation"
    if re.search(r"入金|出金|分红|股息", text):
        return "cashflow_record"
    return "unclassified_asset_request"


def _apply_domain_boundary(result: Dict[str, Any], original: str) -> Dict[str, Any]:
    """Keep cashflow events out of the trade executor while preserving registered capabilities."""
    if re.search(r"分红|股息|派息|红利|入金|出金|利息到账", original):
        corrected = dict(result)
        corrected["intent"] = INTENT_UNKNOWN
        corrected["flow"] = "record_dividend" if re.search(r"分红|股息|派息|红利", original) else "record_cashflow"
        corrected["candidate_intent"] = corrected["flow"]
        config = flow_config(corrected["flow"])
        corrected["speech_act"] = "record"
        corrected["domain"] = "cashflow"
        if corrected["flow"] == "record_dividend":
            slots = dict(corrected.get("slots") or {})
            entities = dict(corrected.get("entities") or {})
            if entities.get("asset_name"):
                slots.setdefault("asset_name", entities["asset_name"])
            if entities.get("asset_code"):
                slots.setdefault("asset_code", entities["asset_code"])
            slots.setdefault("payment_date", entities.get("trade_date") or date.today().isoformat())
            corrected["slots"] = slots
            corrected["missing_slots"] = ["asset_code"] if not slots.get("asset_code") else []
        corrected["capability"] = {
            "status": (
                "incomplete" if config and config.get("available") and corrected.get("missing_slots")
                else "matched" if config and config.get("available")
                else "unsupported"
            ),
            "available": bool(config and config.get("available")),
            "risk": config.get("risk") if config else "write",
            "requires_confirmation": True,
            "executor": config.get("executor") if config else None,
        }
        corrected["interpretation"] = str(result.get("interpretation") or f"记录现金流事件：{original}")
        corrected["reason"] = "识别到分红、股息或资金进出，强制保持在现金流域，避免误入证券交易执行器。"
        corrected["domain_boundary_override"] = True
        return corrected
    return result
