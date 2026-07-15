"""Deterministic typed slot resolvers used after LLM command generation."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, Iterable, List

import re


SECURITY_ALIASES: Dict[str, List[Dict[str, str]]] = {
    "紫金矿业": [
        {"asset_code": "601899", "asset_name": "紫金矿业", "market": "A股", "currency": "CNY"},
        {"asset_code": "02899.HK", "asset_name": "紫金矿业", "market": "港股", "currency": "HKD"},
    ],
    "贵州茅台": [{"asset_code": "600519", "asset_name": "贵州茅台", "market": "A股", "currency": "CNY"}],
    "茅台": [{"asset_code": "600519", "asset_name": "贵州茅台", "market": "A股", "currency": "CNY"}],
    "拼多多": [{"asset_code": "PDD", "asset_name": "拼多多", "market": "美股", "currency": "USD"}],
    "腾讯": [{"asset_code": "0700.HK", "asset_name": "腾讯控股", "market": "港股", "currency": "HKD"}],
    "腾讯控股": [{"asset_code": "0700.HK", "asset_name": "腾讯控股", "market": "港股", "currency": "HKD"}],
}


def resolve_typed_slots(
    recognition: Dict[str, Any],
    portfolio_assets: Iterable[Dict[str, Any]],
    *,
    original_text: str,
    current_date: date | None = None,
) -> Dict[str, Any]:
    result = dict(recognition)
    result["entities"] = dict(recognition.get("entities") or {})
    result["query"] = dict(recognition.get("query") or {})
    result["slots"] = dict(recognition.get("slots") or {})
    trace = dict(recognition.get("decision_trace") or {})
    trace["resolvers"] = []

    asset_resolution = resolve_asset_slot(result, list(portfolio_assets), original_text)
    result["asset_resolution"] = asset_resolution
    trace["resolvers"].append({"resolver": "asset", **asset_resolution})
    if asset_resolution["status"] == "resolved":
        selected = asset_resolution["selected"]
        result["entities"].update({
            "asset_code": selected["asset_code"],
            "asset_name": selected.get("asset_name"),
            "currency": selected.get("currency") or result["entities"].get("currency"),
        })
        result["query"]["asset_code"] = selected["asset_code"]
        result["slots"].update({
            "asset_code": selected["asset_code"],
            "asset_name": selected.get("asset_name"),
            "market": selected.get("market"),
            "currency": selected.get("currency"),
        })
        if result.get("flow") == "record_dividend":
            result["slots"].update({
                "asset_type": selected.get("asset_type"),
                "quantity": selected.get("quantity"),
                "fx_rate": selected.get("fx_rate"),
            })
        missing = [
            item for item in list(result.get("missing_slots") or [])
            if item not in {"asset_code", "asset_code_or_name", "asset_name"}
        ]
        result["missing_slots"] = missing
        capability = dict(result.get("capability") or {})
        if capability.get("available"):
            capability["status"] = "incomplete" if missing else "matched"
        result["capability"] = capability

    time_resolution = resolve_time_slot(result, original_text, current_date=current_date)
    result["time_resolution"] = time_resolution
    trace["resolvers"].append({"resolver": "time", **time_resolution})
    if time_resolution["status"] == "resolved":
        result["query"]["period"] = time_resolution["normalized"]
        result["slots"]["period"] = time_resolution["normalized"]

    if asset_resolution["status"] == "ambiguous":
        result["capability"] = {**dict(result.get("capability") or {}), "status": "ambiguous"}
        result["clarification"] = {
            "question": f"“{asset_resolution['mention']}”对应多个证券，请选择市场。",
            "options": asset_resolution["candidates"],
        }
    elif asset_resolution["status"] == "unresolved" and _flow_requires_asset(result.get("flow")):
        result["capability"] = {**dict(result.get("capability") or {}), "status": "incomplete"}
        missing = list(result.get("missing_slots") or [])
        if "asset_code" not in missing:
            missing.append("asset_code")
        result["missing_slots"] = missing

    result["decision_trace"] = trace
    return result


def resolve_asset_slot(
    recognition: Dict[str, Any],
    portfolio_assets: List[Dict[str, Any]],
    original_text: str,
) -> Dict[str, Any]:
    entities = recognition.get("entities") or {}
    query = recognition.get("query") or {}
    slots = recognition.get("slots") or {}
    mention = _first_text(
        _portfolio_mention_from_text(original_text, portfolio_assets),
        entities.get("asset_name"), slots.get("asset_name"), _mention_from_text(original_text),
        entities.get("asset_code"), query.get("asset_code"), slots.get("asset_code"),
    )
    if not mention:
        return {"status": "not_requested", "mention": None, "source": None, "selected": None, "candidates": []}
    normalized = _normalize_security_text(mention)
    market_hint = _market_hint(original_text, slots.get("market") or query.get("market"))

    portfolio_matches = []
    for asset in portfolio_assets:
        code = _normalize_security_text(asset.get("asset_code"))
        name = _normalize_security_text(asset.get("asset_name"))
        if normalized in {code, name} or (name and (normalized in name or name in normalized)):
            portfolio_matches.append(_asset_candidate(asset, in_portfolio=True))
    portfolio_matches = _filter_market(portfolio_matches, market_hint)
    if len(portfolio_matches) == 1:
        return {"status": "resolved", "mention": mention, "source": "portfolio", "selected": portfolio_matches[0], "candidates": portfolio_matches}
    if len(portfolio_matches) > 1:
        return {"status": "ambiguous", "mention": mention, "source": "portfolio", "selected": None, "candidates": portfolio_matches}

    alias_matches = []
    for alias, candidates in SECURITY_ALIASES.items():
        if normalized == _normalize_security_text(alias):
            alias_matches.extend({**item, "in_portfolio": False} for item in candidates)
    alias_matches = _filter_market(alias_matches, market_hint)
    if len(alias_matches) == 1:
        return {"status": "resolved", "mention": mention, "source": "security_alias", "selected": alias_matches[0], "candidates": alias_matches}
    if len(alias_matches) > 1:
        return {"status": "ambiguous", "mention": mention, "source": "security_alias", "selected": None, "candidates": alias_matches}

    if re.fullmatch(r"[A-Z]{1,10}|\d{4,6}(?:\.HK)?", str(mention).upper()):
        code = str(mention).upper()
        market, currency = _infer_market_currency(code, market_hint)
        selected = {"asset_code": code, "asset_name": "", "market": market, "currency": currency, "in_portfolio": False}
        return {"status": "resolved", "mention": mention, "source": "literal_code", "selected": selected, "candidates": [selected]}
    return {"status": "unresolved", "mention": mention, "source": None, "selected": None, "candidates": []}


def resolve_time_slot(recognition: Dict[str, Any], original_text: str, *, current_date: date | None = None) -> Dict[str, Any]:
    today = current_date or date.today()
    period = (recognition.get("query") or {}).get("period") or (recognition.get("slots") or {}).get("period")
    text = str(period or original_text or "")
    if "今天" in text or "现在" in text or "当前" in text:
        return {"status": "resolved", "mention": "当前", "normalized": {"type": "as_of", "date": today.isoformat()}}
    if "昨天" in text:
        return {"status": "resolved", "mention": "昨天", "normalized": {"type": "as_of", "date": (today - timedelta(days=1)).isoformat()}}
    if "近一周" in text or "最近一周" in text:
        return {"status": "resolved", "mention": "近一周", "normalized": {"type": "range", "start": (today - timedelta(days=7)).isoformat(), "end": today.isoformat()}}
    if "近一个月" in text or "最近一个月" in text:
        return {"status": "resolved", "mention": "近一个月", "normalized": {"type": "range", "start": (today - timedelta(days=30)).isoformat(), "end": today.isoformat()}}
    return {"status": "defaulted", "mention": None, "normalized": {"type": "as_of", "date": today.isoformat()}}


def _flow_requires_asset(flow: Any) -> bool:
    return str(flow or "") in {"record_trade", "query_asset_price", "simulate_trade", "record_dividend", "create_price_alert"}


def _portfolio_mention_from_text(text: str, portfolio_assets: List[Dict[str, Any]]) -> str | None:
    normalized_text = _normalize_security_text(text)
    candidates = []
    for asset in portfolio_assets:
        for value in [asset.get("asset_name"), asset.get("asset_code")]:
            normalized = _normalize_security_text(value)
            if normalized and normalized in normalized_text:
                candidates.append((len(normalized), str(value)))
    return max(candidates, default=(0, None))[1]


def _mention_from_text(text: str) -> str | None:
    aliases = sorted(SECURITY_ALIASES, key=len, reverse=True)
    for alias in aliases:
        if alias in text:
            return alias
    code = re.search(r"\b([A-Za-z]{1,10}|\d{4,6}(?:\.HK)?)\b", text, re.IGNORECASE)
    return code.group(1) if code else None


def _market_hint(text: str, explicit: Any) -> str | None:
    value = str(explicit or "")
    if value:
        return value
    if "A股" in text or "沪市" in text or "上交所" in text:
        return "A股"
    if "港股" in text or "香港" in text:
        return "港股"
    if "美股" in text:
        return "美股"
    return None


def _filter_market(candidates: List[Dict[str, Any]], market_hint: str | None) -> List[Dict[str, Any]]:
    if not market_hint:
        return candidates
    normalized = _normalize_security_text(market_hint)
    return [item for item in candidates if normalized in _normalize_security_text(item.get("market"))]


def _asset_candidate(asset: Dict[str, Any], *, in_portfolio: bool) -> Dict[str, Any]:
    return {
        "asset_code": str(asset.get("asset_code") or "").upper(),
        "asset_name": str(asset.get("asset_name") or ""),
        "market": str(asset.get("market") or ""),
        "currency": str(asset.get("currency") or "").upper(),
        "asset_type": str(asset.get("asset_type") or ""),
        "quantity": _number_or_none(asset.get("quantity")),
        "price": _number_or_none(asset.get("price")),
        "fx_rate": _number_or_none(asset.get("fx_rate")),
        "value_cny": _number_or_none(asset.get("value_cny")),
        "in_portfolio": in_portfolio,
    }


def _infer_market_currency(code: str, market_hint: str | None) -> tuple[str, str]:
    if market_hint:
        if "港" in market_hint:
            return "港股", "HKD"
        if "美" in market_hint:
            return "美股", "USD"
        return "A股", "CNY"
    if code.endswith(".HK") or re.fullmatch(r"\d{4,5}", code):
        return "港股", "HKD"
    if re.fullmatch(r"\d{6}", code):
        return "A股", "CNY"
    return "美股", "USD"


def _normalize_security_text(value: Any) -> str:
    return re.sub(r"[\s·._-]+", "", str(value or "").strip().upper())


def _first_text(*values: Any) -> str | None:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return None


def _number_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None
