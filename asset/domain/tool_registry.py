"""Strict tool registry and validation for the asset copilot.

DeepSeek may select a tool and supply arguments. Only this module decides whether
the selection is registered, structurally valid, and allowed by policy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List


CALL_TOOL = "CALL_TOOL"
REQUEST_CLARIFICATION = "REQUEST_CLARIFICATION"
REJECT_ACTION = "REJECT_ACTION"
PRESENT_RESULT = "PRESENT_RESULT"
ALLOWED_ACTION_TYPES = {CALL_TOOL, REQUEST_CLARIFICATION, REJECT_ACTION, PRESENT_RESULT}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    risk: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    defaults: Dict[str, Any] = field(default_factory=dict)


def _spec(
    name: str,
    description: str,
    risk: str,
    required: Iterable[str] = (),
    optional: Iterable[str] = (),
    defaults: Dict[str, Any] | None = None,
) -> ToolSpec:
    return ToolSpec(name, description, risk, tuple(required), tuple(optional), dict(defaults or {}))


TOOL_REGISTRY: Dict[str, ToolSpec] = {
    # Portfolio snapshots and attribution.
    "portfolio.get_snapshot": _spec("portfolio.get_snapshot", "读取指定日期的组合快照", "read", ["as_of"]),
    "portfolio.get_snapshot_range": _spec(
        "portfolio.get_snapshot_range", "查找请求区间内可用的起止快照", "read", ["requested_start", "requested_end"]
    ),
    "portfolio.get_change_attribution": _spec(
        "portfolio.get_change_attribution", "解释组合总资产变化及投资收益构成", "compute", ["start", "end"],
        ["scope", "filters", "breakdown"],
        {"scope": "portfolio", "filters": {}, "breakdown": ["external_cashflow", "market", "fx", "dividend", "interest", "fees_tax", "realization_status"]},
    ),
    "portfolio.get_layer_allocation_change": _spec(
        "portfolio.get_layer_allocation_change", "比较两期三层资产金额和占比", "compute", ["start", "end"]
    ),
    "portfolio.get_asset_contribution": _spec(
        "portfolio.get_asset_contribution", "计算单项资产对组合的收益贡献", "compute", ["asset_code", "start", "end"]
    ),
    "portfolio.get_fx_attribution": _spec(
        "portfolio.get_fx_attribution", "计算指定币种的汇率影响", "compute", ["currency", "start", "end"]
    ),
    "portfolio.reconcile_change": _spec(
        "portfolio.reconcile_change", "核对资产变化与归因之和", "compute", ["start", "end", "attribution_result_ref"]
    ),

    # Read-only simulations.
    "simulation.trade": _spec(
        "simulation.trade", "模拟买卖对现金、持仓和三层占比的影响", "simulate",
        ["side", "asset_code", "quantity_spec"], ["price_spec", "funding_source"],
        {"price_spec": {"type": "latest_available"}, "funding_source": None},
    ),
    "simulation.exit": _spec(
        "simulation.exit", "模拟全部或部分退出一项资产", "simulate",
        ["asset_code", "quantity_scope", "expected_proceeds"], ["currency"], {"currency": "CNY"},
    ),
    "simulation.market_shock": _spec(
        "simulation.market_shock", "模拟价格或汇率冲击", "simulate", ["shock_type", "target", "change_pct"]
    ),
    "simulation.dividend_income": _spec(
        "simulation.dividend_income", "按当前持仓模拟未来分红", "simulate",
        ["asset_code", "per_unit_amount", "currency", "frequency", "periods"], ["fx_scenario"],
        {"fx_scenario": {"type": "latest_available"}},
    ),

    # Income and data quality.
    "income.get_summary": _spec(
        "income.get_summary", "汇总价格、汇率、分红、利息与费用税费收益", "compute",
        ["start", "end", "income_types"], ["group_by"], {"group_by": []},
    ),
    "income.rank_by_asset": _spec(
        "income.rank_by_asset", "按资产排列分红与利息等收益", "compute",
        ["start", "end", "income_types"], ["amount_basis"], {"amount_basis": "net_cny"},
    ),
    "income.forecast": _spec(
        "income.forecast", "基于已到账、已知待到账与外推预测收入", "simulate",
        ["start", "end", "method"], ["assumptions"], {"assumptions": {}},
    ),
    "quality.run_checks": _spec(
        "quality.run_checks", "执行组合数据质量检查", "read", ["checks"], ["as_of", "scope"], {"scope": "portfolio"},
    ),

    # Cashflow capture required by attribution and income reporting.
    "cashflow.record_dividend": _spec(
        "cashflow.record_dividend", "创建分红到账草稿", "write_draft",
        ["date", "asset_code"],
        ["asset_name", "amount_basis", "per_share_amount", "quantity", "gross_amount", "currency", "tax", "fx_rate", "notes"],
    ),
    "cashflow.record_interest": _spec(
        "cashflow.record_interest", "创建利息到账草稿", "write_draft",
        ["date", "amount", "currency"], ["asset_code", "asset_name", "tax", "fx_rate", "notes"],
    ),
    "cashflow.record_external": _spec(
        "cashflow.record_external", "创建外部入金或出金草稿", "write_draft",
        ["date", "cashflow_type", "amount", "currency"], ["account_code", "fx_rate", "notes"],
    ),
    "portfolio.adjust_assets_batch": _spec(
        "portfolio.adjust_assets_batch",
        "把汇总资产拆分为基金持仓、分币种现金余额和历史分红，并生成一张原子确认草稿",
        "write_draft",
        ["as_of", "source_asset_code", "positions", "cash_balances"],
        ["dividends", "archive_source", "notes"],
        {"dividends": [], "archive_source": True, "notes": ""},
    ),
    "holding.reconcile_position": _spec(
        "holding.reconcile_position",
        "按最终总股数对账现有持仓，适用于股票归属、转入和数量修正；工具计算增量并保留资产元数据",
        "write_draft",
        ["as_of", "asset_code", "target_quantity", "event_type"],
        ["cost_price_spec", "notes"],
        {"cost_price_spec": {"type": "latest_valuation"}, "notes": ""},
    ),
    "holding.record_fund_redemption": _spec(
        "holding.record_fund_redemption",
        "记录已发生的基金赎回或卖出，按现有估值建立缺失的持仓基线，并修正操作日后的剩余份额",
        "write_draft",
        ["date", "asset_code", "quantity", "nav"],
        ["fee", "tax", "notes"],
        {"fee": 0.0, "tax": 0.0, "notes": ""},
    ),

    # Existing write chain and system actions.
    "trade.create_draft": _spec(
        "trade.create_draft", "创建待确认交易草稿", "write_draft", [], ["scenario_result_ref", "trade"]
    ),
    "command.confirm": _spec("command.confirm", "确认并执行待确认命令", "write", ["command_id", "expected_version"]),
    "system.request_clarification": _spec(
        "system.request_clarification", "展示缺失参数和可选项", "none", ["required_slots", "question_code"], ["options", "options_from_result_ref"]
    ),
    "system.reject_action": _spec("system.reject_action", "拒绝非法、未知或越权动作", "none", ["reason_code"], ["detail"]),
    "system.present_tool_result": _spec("system.present_tool_result", "展示工具结果引用", "none", ["result_ref"], ["template"]),
    "system.present_tool_error": _spec("system.present_tool_error", "展示工具错误，不补造数字", "none", ["error_code"], ["tool_name", "detail"]),
}


DATE_ARGUMENTS = {"as_of", "start", "end", "requested_start", "requested_end", "date"}


def public_tool_registry() -> Dict[str, Dict[str, Any]]:
    return {
        name: {
            "description": spec.description,
            "risk": spec.risk,
            "required_arguments": list(spec.required),
            "optional_arguments": list(spec.optional),
            "defaults": spec.defaults,
        }
        for name, spec in TOOL_REGISTRY.items()
    }


def recent_range(current_date: date | None = None) -> tuple[str, str]:
    today = current_date or date.today()
    return (today - timedelta(days=30)).isoformat(), today.isoformat()


def _missing(value: Any) -> bool:
    return value is None or value == "" or value == []


def _valid_iso_date(value: Any) -> bool:
    try:
        date.fromisoformat(str(value))
        return True
    except (TypeError, ValueError):
        return False


def normalize_action(candidate: Any) -> Dict[str, Any]:
    payload = dict(candidate) if isinstance(candidate, dict) else {}
    action_type = str(payload.get("action_type") or CALL_TOOL).strip().upper()
    tool_name = str(payload.get("tool_name") or "").strip()
    arguments = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
    return {
        "action_id": str(payload.get("action_id") or ""),
        "action_type": action_type,
        "tool_name": tool_name,
        "arguments": dict(arguments),
        "reason_code": str(payload.get("reason_code") or "TOOL_CALL_REQUESTED"),
    }


def apply_tool_defaults(action: Dict[str, Any], current_date: date | None = None) -> Dict[str, Any]:
    normalized = normalize_action(action)
    spec = TOOL_REGISTRY.get(normalized["tool_name"])
    if spec:
        args = dict(spec.defaults)
        args.update(normalized["arguments"])
        if normalized["tool_name"] == "quality.run_checks" and _missing(args.get("as_of")):
            args["as_of"] = (current_date or date.today()).isoformat()
        normalized["arguments"] = args
    return normalized


def validate_action(action: Dict[str, Any], *, flow_risk: str | None = None, current_date: date | None = None) -> Dict[str, Any]:
    """Return a valid action or a deterministic clarification/rejection action."""
    normalized = apply_tool_defaults(action, current_date=current_date)
    action_type = normalized["action_type"]
    tool_name = normalized["tool_name"]
    arguments = normalized["arguments"]

    if action_type not in ALLOWED_ACTION_TYPES:
        return rejection("INVALID_ACTION_TYPE", f"Unsupported action_type: {action_type}")
    if tool_name not in TOOL_REGISTRY:
        return rejection("UNKNOWN_TOOL", f"Unregistered tool: {tool_name}")
    spec = TOOL_REGISTRY[tool_name]
    expected_system_type = {
        "system.request_clarification": REQUEST_CLARIFICATION,
        "system.reject_action": REJECT_ACTION,
        "system.present_tool_result": PRESENT_RESULT,
        "system.present_tool_error": PRESENT_RESULT,
    }.get(tool_name)
    if expected_system_type and action_type != expected_system_type:
        return rejection("ACTION_TOOL_MISMATCH", f"{tool_name} requires {expected_system_type}")
    if not expected_system_type and action_type != CALL_TOOL:
        return rejection("ACTION_TOOL_MISMATCH", f"{tool_name} requires {CALL_TOOL}")
    if flow_risk == "simulate" and spec.risk in {"write", "write_draft"}:
        return rejection("SIMULATION_WRITE_FORBIDDEN", f"Simulation flow cannot call {tool_name}")

    invalid_dates = [key for key in DATE_ARGUMENTS if key in arguments and not _missing(arguments[key]) and not _valid_iso_date(arguments[key])]
    if invalid_dates:
        return clarification(invalid_dates, "INVALID_DATE_ARGUMENT")
    missing = [key for key in spec.required if _missing(arguments.get(key))]
    if tool_name == "trade.create_draft" and _missing(arguments.get("scenario_result_ref")) and _missing(arguments.get("trade")):
        missing = ["scenario_result_ref_or_trade"]
    if tool_name == "cashflow.record_dividend" and _missing(arguments.get("gross_amount")) and _missing(arguments.get("per_share_amount")):
        missing = list(dict.fromkeys(missing + ["gross_amount_or_per_share_amount"]))
    if missing:
        return clarification(missing, "MISSING_REQUIRED_ARGUMENT")

    start = arguments.get("start") or arguments.get("requested_start")
    end = arguments.get("end") or arguments.get("requested_end")
    if start and end and _valid_iso_date(start) and _valid_iso_date(end) and date.fromisoformat(str(start)) > date.fromisoformat(str(end)):
        return clarification(["start", "end"], "INVALID_DATE_RANGE")
    if tool_name == "simulation.trade" and str(arguments.get("side") or "").upper() not in {"BUY", "SELL"}:
        return clarification(["side"], "INVALID_TRADE_SIDE")
    if tool_name == "simulation.market_shock" and str(arguments.get("shock_type") or "").lower() not in {"price", "fx"}:
        return clarification(["shock_type"], "INVALID_SHOCK_TYPE")
    if tool_name == "cashflow.record_external" and str(arguments.get("cashflow_type") or "").lower() not in {"deposit", "withdrawal"}:
        return clarification(["cashflow_type"], "INVALID_EXTERNAL_CASHFLOW_TYPE")
    if tool_name == "portfolio.adjust_assets_batch":
        if not isinstance(arguments.get("positions"), list) or not arguments.get("positions"):
            return clarification(["positions"], "INVALID_POSITION_LIST")
        if not isinstance(arguments.get("cash_balances"), list) or not arguments.get("cash_balances"):
            return clarification(["cash_balances"], "INVALID_CASH_BALANCE_LIST")
        if not isinstance(arguments.get("dividends", []), list):
            return clarification(["dividends"], "INVALID_DIVIDEND_LIST")
    if tool_name == "holding.reconcile_position":
        if str(arguments.get("event_type") or "").lower() not in {"vesting", "transfer_in", "position_correction"}:
            return clarification(["event_type"], "INVALID_POSITION_EVENT_TYPE")
        try:
            if float(arguments.get("target_quantity")) <= 0:
                return clarification(["target_quantity"], "INVALID_TARGET_QUANTITY")
        except (TypeError, ValueError):
            return clarification(["target_quantity"], "INVALID_TARGET_QUANTITY")
        price_spec = arguments.get("cost_price_spec")
        if not isinstance(price_spec, dict) or str(price_spec.get("type") or "") not in {"latest_valuation", "explicit"}:
            return clarification(["cost_price_spec"], "INVALID_COST_PRICE_SPEC")
        if price_spec.get("type") == "explicit" and _missing(price_spec.get("price")):
            return clarification(["cost_price_spec.price"], "MISSING_EXPLICIT_COST_PRICE")
    if tool_name == "holding.record_fund_redemption":
        for key in ["quantity", "nav"]:
            try:
                if float(arguments.get(key)) <= 0:
                    return clarification([key], f"INVALID_{key.upper()}")
            except (TypeError, ValueError):
                return clarification([key], f"INVALID_{key.upper()}")
    return normalized


def clarification(required_slots: List[str], question_code: str, options: List[Any] | None = None) -> Dict[str, Any]:
    args: Dict[str, Any] = {"required_slots": list(required_slots), "question_code": question_code}
    if options:
        args["options"] = options
    return {
        "action_id": "",
        "action_type": REQUEST_CLARIFICATION,
        "tool_name": "system.request_clarification",
        "arguments": args,
        "reason_code": question_code,
    }


def rejection(reason_code: str, detail: str = "") -> Dict[str, Any]:
    return {
        "action_id": "",
        "action_type": REJECT_ACTION,
        "tool_name": "system.reject_action",
        "arguments": {"reason_code": reason_code, "detail": detail},
        "reason_code": reason_code,
    }
