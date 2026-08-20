"""Secondary security-name lookup for commands that omit a ticker/code."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Any, Callable, Dict, Iterable, List

import re


SEARCH_MARKETS = ("A股", "港股", "美股")

# A tiny resilience catalog keeps common commands usable when a quote vendor is
# temporarily unavailable. Vendor results always take precedence.
FALLBACK_SECURITIES = (
    {"asset_code": "600162", "asset_name": "香江控股", "market": "A股", "currency": "CNY"},
)


def search_security(mention: str, *, max_results: int = 10) -> Dict[str, Any]:
    """Search A-share, Hong Kong, and US security masters for a name/code."""
    query = _normalize(mention)
    bundled = _matching_rows(FALLBACK_SECURITIES, query)
    bundled_exact = [
        item for item in bundled
        if query in {_normalize(item["asset_code"]), _normalize(item["asset_name"])}
    ]
    if len(bundled_exact) == 1:
        return {
            "status": "resolved",
            "mention": mention,
            "selected": bundled_exact[0],
            "candidates": bundled_exact,
            "searched_markets": list(SEARCH_MARKETS),
            "source": "bundled_security_master",
            "errors": {},
        }
    candidates: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}

    with ThreadPoolExecutor(max_workers=len(SEARCH_MARKETS)) as pool:
        futures = {pool.submit(_fetch_market_rows, market): market for market in SEARCH_MARKETS}
        for future in as_completed(futures):
            market = futures[future]
            try:
                rows = future.result()
                candidates.extend(_matching_rows(rows, query))
            except Exception as error:  # A failed market must not suppress the others.
                errors[market] = str(error)

    candidates.extend(bundled)
    candidates = _dedupe(candidates)
    exact = [item for item in candidates if query in {_normalize(item["asset_code"]), _normalize(item["asset_name"])}]
    selected_pool = exact or candidates
    status = "resolved" if len(selected_pool) == 1 else "ambiguous" if selected_pool else "unresolved"
    return {
        "status": status,
        "mention": mention,
        "selected": selected_pool[0] if status == "resolved" else None,
        "candidates": selected_pool[:max_results],
        "searched_markets": list(SEARCH_MARKETS),
        "errors": errors,
    }


def resolve_security_clarification(
    text: str,
    payload: Dict[str, Any],
    *,
    lookup: Callable[[str], Dict[str, Any]] = search_security,
    current_date: date | None = None,
) -> Dict[str, Any]:
    """Replace a missing-code clarification with a confirmable trade when unique."""
    result = dict(payload or {})
    actions = [dict(item) for item in (result.get("actions") or []) if isinstance(item, dict)]
    if not _is_missing_security_clarification(actions):
        return result

    mention = _security_mention(text, actions)
    if not mention:
        return result
    resolution = lookup(mention)
    result["security_lookup"] = resolution
    selected = resolution.get("selected") if resolution.get("status") == "resolved" else None
    if selected:
        trade, missing = _trade_from_text(text, selected, current_date=current_date)
        if not missing:
            result.update({
                "flow": "record_trade",
                "flow_risk": "write_draft",
                "actions": [{
                    "action_type": "CALL_TOOL",
                    "tool_name": "trade.create_draft",
                    "arguments": {"trade": trade},
                    "reason_code": "SECURITY_CODE_RESOLVED_BY_SECONDARY_LOOKUP",
                }],
            })
            trace = dict(result.get("decision_trace") or {})
            assumptions = list(trace.get("assumptions") or [])
            assumptions.append(f"证券名称经A股、港股和美股二次检索唯一匹配为 {selected['asset_code']}")
            trace["assumptions"] = assumptions
            result["decision_trace"] = trace
            return result

    options = list(resolution.get("candidates") or [])
    question_code = "SECURITY_LOOKUP_AMBIGUOUS" if options else "SECURITY_LOOKUP_NOT_FOUND"
    result.update({
        "flow": result.get("flow") or "clarify_action",
        "flow_risk": "none",
        "actions": [{
            "action_type": "REQUEST_CLARIFICATION",
            "tool_name": "system.request_clarification",
            "arguments": {
                "required_slots": ["asset_code"],
                "question_code": question_code,
                "options": options,
            },
            "reason_code": question_code,
        }],
    })
    return result


def _fetch_market_rows(market: str) -> List[Dict[str, str]]:
    import akshare as ak

    if market == "A股":
        frame, currency = ak.stock_zh_a_spot_em(), "CNY"
    elif market == "港股":
        frame, currency = ak.stock_hk_spot_em(), "HKD"
    else:
        frame, currency = ak.stock_us_spot_em(), "USD"
    code_col = _column(frame.columns, "代码", "code", "symbol")
    name_col = _column(frame.columns, "名称", "name")
    rows = []
    for row in frame[[code_col, name_col]].fillna("").to_dict(orient="records"):
        code = _format_code(row[code_col], market)
        name = str(row[name_col]).strip()
        if code and name:
            rows.append({"asset_code": code, "asset_name": name, "market": market, "currency": currency})
    return rows


def _column(columns: Iterable[Any], *names: str) -> Any:
    normalized = {_normalize(item): item for item in columns}
    for name in names:
        if _normalize(name) in normalized:
            return normalized[_normalize(name)]
    raise KeyError(f"security master columns do not contain any of {names}")


def _matching_rows(rows: Iterable[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    matches = []
    for raw in rows:
        item = dict(raw)
        code, name = _normalize(item.get("asset_code")), _normalize(item.get("asset_name"))
        if query and (query in {code, name} or query in name or name in query):
            item["source"] = item.get("source") or "security_master"
            matches.append(item)
    return matches


def _dedupe(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result, seen = [], set()
    for item in items:
        key = (str(item.get("market")), str(item.get("asset_code")).upper())
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _format_code(value: Any, market: str) -> str:
    code = str(value or "").strip().upper()
    if market == "港股":
        digits = re.sub(r"\D", "", code)
        return f"{digits.lstrip('0').zfill(4)}.HK" if digits else ""
    if market == "美股" and re.fullmatch(r"\d+\.[A-Z][A-Z0-9.-]*", code):
        return code.split(".", 1)[1]
    return code


def _is_missing_security_clarification(actions: List[Dict[str, Any]]) -> bool:
    aliases = {"asset_code", "security_code", "ticker", "code"}
    for action in actions:
        args = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
        trade = args.get("trade") if isinstance(args.get("trade"), dict) else {}
        if str(action.get("tool_name") or "") == "trade.create_draft":
            asset_code = str(trade.get("asset_code") or "").strip()
            if not _looks_like_code(asset_code):
                return True
        direct_asset_code = str(args.get("asset_code") or "").strip()
        if direct_asset_code and not _looks_like_code(direct_asset_code):
            return True
        if str(action.get("action_type") or "").upper() != "REQUEST_CLARIFICATION":
            continue
        required = {str(item).strip().lower() for item in (args.get("required_slots") or [])}
        question = str(args.get("question_code") or "").upper()
        if required & aliases or any(word in question for word in ("ASSET_CODE", "SECURITY_CODE", "TICKER")):
            return True
    return False


def _security_mention(text: str, actions: List[Dict[str, Any]]) -> str:
    for action in actions:
        args = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}
        trade = args.get("trade") if isinstance(args.get("trade"), dict) else {}
        for key in ("asset_name", "security_name", "asset_code"):
            if str(trade.get(key) or "").strip():
                value = str(trade[key]).strip()
                if key != "asset_code" or not _looks_like_code(value):
                    return value
        direct_asset_code = str(args.get("asset_code") or "").strip()
        if direct_asset_code and not _looks_like_code(direct_asset_code):
            return direct_asset_code
    patterns = (
        r"(?:买入|买进|购入|卖出|减持)\s*([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z·&.-]{1,30}?)(?=\s*\d+(?:\.\d+)?\s*(?:股|份))",
        r"\d+(?:\.\d+)?\s*(?:股|份)\s*([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z·&.-]{1,30}?)(?=\s*(?:，|,|价格|成交价|@|$))",
    )
    for pattern in patterns:
        match = re.search(pattern, str(text or ""), re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return ""


def _trade_from_text(text: str, asset: Dict[str, Any], *, current_date: date | None = None) -> tuple[Dict[str, Any], List[str]]:
    original = str(text or "")
    side_match = re.search(r"买入|买进|购入|增持|卖出|减持|SELL|BUY", original, re.IGNORECASE)
    quantity_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:股|份)", original)
    price_match = re.search(r"(?:成交价|价格|单价|@)\s*[:：]?\s*(\d+(?:\.\d+)?)", original, re.IGNORECASE)
    if not price_match:
        price_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:元|美元|港元)(?!.*(?:手续费|佣金))", original)
    fee_match = re.search(r"(?:手续费|佣金|费用)\s*[:：]?\s*(\d+(?:\.\d+)?)", original)
    tax_match = re.search(r"(?:印花税|税费|税)\s*[:：]?\s*(\d+(?:\.\d+)?)", original)
    date_match = re.search(r"(20\d{2})\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})\s*(?:日|号)?", original)
    trade_date = current_date or date.today()
    if date_match:
        trade_date = date(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
    side_word = side_match.group(0).upper() if side_match else ""
    side = "SELL" if side_word in {"卖出", "减持", "SELL"} else "BUY" if side_word else ""
    trade = {
        "trade_date": trade_date.isoformat(),
        "asset_code": str(asset.get("asset_code") or "").upper(),
        "asset_name": str(asset.get("asset_name") or ""),
        "market": str(asset.get("market") or ""),
        "currency": str(asset.get("currency") or "").upper(),
        "side": side,
        "quantity": (
            float(quantity_match.group(1)) if quantity_match
            else "ALL" if re.search(r"(?:所有|全部|全数|清仓)", original) else None
        ),
        "price": float(price_match.group(1)) if price_match else None,
        "fee": float(fee_match.group(1)) if fee_match else 0.0,
        "tax": float(tax_match.group(1)) if tax_match else 0.0,
    }
    if re.search(r"(?:股票|证券|券商)账户", original):
        trade["settlement_account"] = {
            "CNY": "BROKER_CASH_CNY", "HKD": "BROKER_CASH_HKD", "USD": "BROKER_CASH_USD",
        }.get(str(asset.get("currency") or "").upper(), "")
    missing = [key for key in ("asset_code", "side", "quantity", "price", "trade_date") if trade.get(key) in (None, "")]
    return trade, missing


def _normalize(value: Any) -> str:
    return re.sub(r"[\s·._-]+", "", str(value or "").strip().upper())


def _looks_like_code(value: Any) -> bool:
    return bool(re.fullmatch(r"(?:[A-Z][A-Z0-9.-]{0,14}|\d{4,6}(?:\.HK)?)", str(value or "").strip().upper()))
