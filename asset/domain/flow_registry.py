"""Declarative capabilities exposed to the natural-language command generator."""

from __future__ import annotations

from typing import Any, Dict


FLOW_REGISTRY: Dict[str, Dict[str, Any]] = {
    "record_trade": {
        "domain": "trade",
        "speech_acts": ["execute", "record"],
        "description": "记录一笔已经发生的证券买入或卖出交易；不用于模拟、分红或资金进出。",
        "required_slots": ["side", "asset_code", "quantity", "price", "trade_date"],
        "optional_slots": ["asset_name", "currency", "fee", "tax", "notes"],
        "risk": "write",
        "requires_confirmation": True,
        "available": True,
        "executor": "trade.create",
    },
    "query_holding": {
        "domain": "holding",
        "speech_acts": ["query"],
        "description": "查询单项资产或整个组合的持仓数量、市值、成本和盈亏。",
        "required_slots": [],
        "optional_slots": ["asset_code", "metrics", "period"],
        "risk": "read",
        "requires_confirmation": False,
        "available": True,
        "executor": "portfolio.query",
    },
    "query_asset_price": {
        "domain": "market_data",
        "speech_acts": ["query"],
        "description": "查询某个明确证券当前或指定时间的价格；必须先解析到唯一证券和市场，不能回退为全组合查询。",
        "required_slots": ["asset_code"],
        "optional_slots": ["asset_name", "market", "currency", "period"],
        "risk": "read",
        "requires_confirmation": False,
        "available": True,
        "executor": "market_data.query_price",
    },
    "analyze_risk_allocation": {
        "domain": "allocation",
        "speech_acts": ["query", "analyze"],
        "description": "按风险层分析资产市值、组合占比、集中度和对应收益。",
        "required_slots": ["risk_level"],
        "optional_slots": ["metrics", "period"],
        "risk": "compute",
        "requires_confirmation": False,
        "available": True,
        "executor": "portfolio.analyze_risk",
    },
    "analyze_distribution": {
        "domain": "allocation",
        "speech_acts": ["query", "analyze"],
        "description": "按市场、币种、资产类型或层级分析组合分布。",
        "required_slots": ["group_by"],
        "optional_slots": ["market", "currency", "layer", "metrics", "period"],
        "risk": "compute",
        "requires_confirmation": False,
        "available": True,
        "executor": "portfolio.analyze_distribution",
    },
    "simulate_trade": {
        "domain": "trade",
        "speech_acts": ["simulate"],
        "description": "模拟证券买卖对持仓、现金和组合分布的影响，不写入交易。",
        "required_slots": ["side", "asset_code"],
        "optional_slots": ["quantity", "price", "target_weight"],
        "risk": "simulate",
        "requires_confirmation": False,
        "available": False,
        "executor": None,
    },
    "record_dividend": {
        "domain": "cashflow",
        "speech_acts": ["record"],
        "description": "记录已到账或用户明确要求登记的现金分红、股息或派息。支持每股/每份分红与总到账金额；不用于证券买卖。",
        "required_slots": ["asset_code", "payment_date"],
        "optional_slots": [
            "asset_name", "amount_basis", "per_share_amount", "gross_amount",
            "quantity", "currency", "tax", "net_amount", "fx_rate", "notes"
        ],
        "risk": "write",
        "requires_confirmation": True,
        "available": True,
        "executor": "cashflow.record_dividend",
    },
    "record_cashflow": {
        "domain": "cashflow",
        "speech_acts": ["record"],
        "description": "记录入金、出金、利息到账或其他账户现金流。",
        "required_slots": ["cashflow_type", "amount", "date"],
        "optional_slots": ["currency", "notes"],
        "risk": "write",
        "requires_confirmation": True,
        "available": False,
        "executor": None,
    },
    "create_price_alert": {
        "domain": "alert",
        "speech_acts": ["configure"],
        "description": "创建证券价格达到、跌破或涨破指定阈值的提醒。",
        "required_slots": ["asset_code", "condition", "price"],
        "optional_slots": ["currency", "expires_at"],
        "risk": "write",
        "requires_confirmation": True,
        "available": False,
        "executor": None,
    },
}


def public_flow_registry() -> Dict[str, Dict[str, Any]]:
    return {name: dict(config) for name, config in FLOW_REGISTRY.items()}


def flow_config(flow_name: str | None) -> Dict[str, Any] | None:
    if not flow_name:
        return None
    config = FLOW_REGISTRY.get(str(flow_name))
    return dict(config) if config else None
