"""Deterministic portfolio tools used by the strict action executor.

The model never performs these calculations. Every number comes from the data
files owned by ``StorageManager`` and can therefore be reproduced in tests.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List

import pandas as pd


LAYER_ORDER = ["第一层", "第二层", "第三层", "未分层"]
INVESTMENT_INCOME_TYPES = {"market_realized", "market_unrealized", "dividend", "interest", "fx", "fees_tax"}


def _number(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "" or pd.isna(value):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _layer(value: Any) -> str:
    text = str(value or "")
    if "第一" in text or text.strip() == "一":
        return "第一层"
    if "第二" in text or text.strip() == "二":
        return "第二层"
    if "第三" in text or text.strip() == "三":
        return "第三层"
    return "未分层"


def _round(value: Any, digits: int = 2) -> float:
    return round(_number(value), digits)


class ToolExecutionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AssetCopilotTools:
    def __init__(self, storage_manager, *, stale_price_days: int = 7):
        self.storage = storage_manager
        self.stale_price_days = stale_price_days

    def execute(self, tool_name: str, arguments: Dict[str, Any], context: Dict[str, Any] | None = None) -> Dict[str, Any]:
        method_name = tool_name.replace(".", "__")
        method = getattr(self, method_name, None)
        if method is None:
            raise ToolExecutionError("TOOL_NOT_IMPLEMENTED", f"No deterministic executor for {tool_name}")
        return method(dict(arguments or {}), dict(context or {}))

    # ---------- data helpers ----------

    def _valuations(self) -> pd.DataFrame:
        columns = [
            "uid", "date", "asset_code", "asset_name", "asset_type", "layer", "market", "currency",
            "quantity", "price", "fx_rate", "value_cny",
        ]
        df = self.storage._read_csv_safe(self.storage.valuations_path, columns).copy()
        for column in columns:
            if column not in df.columns:
                df[column] = ""
        if df.empty:
            return df
        df["_date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
        df = df.dropna(subset=["_date"])
        df["asset_code"] = df["asset_code"].fillna("").astype(str).str.upper()
        for column in ["quantity", "price", "fx_rate", "value_cny"]:
            df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0.0)
        return df

    def _cashflows(self) -> pd.DataFrame:
        columns = [
            "uid", "date", "type", "asset_code", "asset_name", "currency", "amount_basis",
            "per_share_amount", "quantity", "gross_local", "tax_local", "net_local", "fx_rate",
            "gross_cny", "tax_cny", "net_cny", "amount_cny", "status", "source_type", "source_id", "notes",
        ]
        df = self.storage._read_csv_safe(self.storage.cashflows_path, columns).copy()
        for column in columns:
            if column not in df.columns:
                df[column] = ""
        if df.empty:
            return df
        df["_date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
        df = df.dropna(subset=["_date"])
        df["type"] = df["type"].fillna("").astype(str).str.lower()
        df["asset_code"] = df["asset_code"].fillna("").astype(str).str.upper()
        for column in ["gross_cny", "tax_cny", "net_cny", "amount_cny", "gross_local", "tax_local", "net_local", "fx_rate"]:
            df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0.0)
        return df

    def _trades(self) -> pd.DataFrame:
        columns = [
            "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
            "fee", "tax", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes",
        ]
        df = self.storage._read_csv_safe(self.storage.trades_path, columns).copy()
        for column in columns:
            if column not in df.columns:
                df[column] = ""
        if df.empty:
            return df
        df["_date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
        df = df.dropna(subset=["_date"])
        df["asset_code"] = df["asset_code"].fillna("").astype(str).str.upper()
        df["side"] = df["side"].fillna("").astype(str).str.upper()
        for column in ["quantity", "price", "fee", "tax", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny"]:
            df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0.0)
        return df

    def _snapshot(self, requested: str, filters: Dict[str, Any] | None = None) -> Dict[str, Any]:
        target = date.fromisoformat(str(requested))
        df = self._valuations()
        if df.empty:
            return {"available": False, "requested_as_of": requested, "reason": "NO_SNAPSHOTS"}
        earliest = min(df["_date"])
        latest = max(df["_date"])
        if target < earliest:
            return {
                "available": False, "requested_as_of": requested, "reason": "SNAPSHOT_BEFORE_EARLIEST",
                "earliest_available": earliest.isoformat(), "latest_available": latest.isoformat(),
            }
        work = df[df["_date"] <= target].sort_values(["_date"], kind="mergesort")
        work = work.drop_duplicates(subset=["asset_code"], keep="last")
        filters = dict(filters or {})
        if filters.get("layer"):
            expected = _layer(filters["layer"])
            work = work[work["layer"].map(_layer) == expected]
        if filters.get("currency"):
            work = work[work["currency"].fillna("").astype(str).str.upper() == str(filters["currency"]).upper()]
        if filters.get("asset_code"):
            work = work[work["asset_code"] == str(filters["asset_code"]).upper()]
        assets: List[Dict[str, Any]] = []
        totals = defaultdict(float)
        for _, row in work.iterrows():
            value = _number(row.get("value_cny"))
            if not value:
                value = _number(row.get("quantity")) * _number(row.get("price")) * (_number(row.get("fx_rate"), 1.0) or 1.0)
            layer = _layer(row.get("layer"))
            totals[layer] += value
            assets.append({
                "asset_code": str(row.get("asset_code") or ""),
                "asset_name": str(row.get("asset_name") or ""),
                "asset_type": str(row.get("asset_type") or ""),
                "layer": layer,
                "market": str(row.get("market") or ""),
                "currency": str(row.get("currency") or "CNY").upper(),
                "quantity": _round(row.get("quantity"), 8),
                "price": _round(row.get("price"), 8),
                "fx_rate": _round(row.get("fx_rate") or 1.0, 8),
                "value_cny": _round(value),
                "valuation_date": row.get("_date").isoformat(),
            })
        total = sum(totals.values())
        return {
            "available": True,
            "requested_as_of": requested,
            "actual_as_of": max((item["valuation_date"] for item in assets), default=earliest.isoformat()),
            "earliest_available": earliest.isoformat(),
            "latest_available": latest.isoformat(),
            "total_asset_cny": _round(total),
            "asset_count": len(assets),
            "layers": [
                {"layer": layer, "value_cny": _round(totals[layer]), "allocation_pct": _round(totals[layer] / total * 100, 4) if total else 0.0}
                for layer in LAYER_ORDER if totals[layer]
            ],
            "assets": assets,
            "source": "valuations.csv",
        }

    @staticmethod
    def _asset_map(snapshot: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        return {str(item.get("asset_code") or "").upper(): item for item in snapshot.get("assets", [])}

    @staticmethod
    def _in_period(df: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
        if df.empty:
            return df
        start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        return df[(df["_date"] > start_date) & (df["_date"] <= end_date)].copy()

    def _realized_trade_events(self) -> List[Dict[str, Any]]:
        df = self._trades()
        if df.empty:
            return []
        states: Dict[str, Dict[str, float]] = defaultdict(lambda: {"quantity": 0.0, "cost_cny": 0.0})
        events: List[Dict[str, Any]] = []
        work = df.reset_index().sort_values(["_date", "index"], kind="mergesort")
        for _, row in work.iterrows():
            code = str(row.get("asset_code") or "").upper()
            side = str(row.get("side") or "").upper()
            quantity = _number(row.get("quantity"))
            fx = _number(row.get("fx_rate"), 1.0) or 1.0
            gross = _number(row.get("gross_cny")) or (_number(row.get("gross_local")) * fx) or (quantity * _number(row.get("price")) * fx)
            fees = (_number(row.get("fee")) + _number(row.get("tax"))) * fx
            state = states[code]
            if side in {"BUY", "RESET"}:
                cost = _number(row.get("net_cny")) or (_number(row.get("net_local")) * fx) or (gross + fees)
                if side == "RESET":
                    state["quantity"], state["cost_cny"] = quantity, cost
                else:
                    state["quantity"] += quantity
                    state["cost_cny"] += cost
                continue
            if side != "SELL" or quantity <= 0 or state["quantity"] <= 0:
                continue
            sold = min(quantity, state["quantity"])
            avg_cost = state["cost_cny"] / state["quantity"] if state["quantity"] else 0.0
            proceeds = _number(row.get("net_cny")) or (_number(row.get("net_local")) * fx) or (gross - fees)
            pnl = proceeds - avg_cost * sold
            state["quantity"] -= sold
            state["cost_cny"] -= avg_cost * sold
            events.append({
                "date": row.get("_date").isoformat(), "asset_code": code,
                "asset_name": str(row.get("asset_name") or ""), "income_type": "market_realized",
                "amount_cny": _round(pnl), "gross_cny": _round(proceeds), "tax_cny": _round(_number(row.get("tax")) * fx),
            })
        return events

    def _cashflow_components(self, start: str, end: str) -> Dict[str, float]:
        period = self._in_period(self._cashflows(), start, end)
        values = defaultdict(float)
        for _, row in period.iterrows():
            kind = str(row.get("type") or "").lower()
            gross = _number(row.get("gross_cny")) or _number(row.get("amount_cny")) or _number(row.get("net_cny"))
            net = _number(row.get("net_cny")) or _number(row.get("amount_cny")) or gross
            tax = _number(row.get("tax_cny"))
            if kind in {"dividend", "distribution"}:
                values["dividend"] += gross
                values["fees_tax"] -= tax
            elif kind in {"interest", "coupon"}:
                values["interest"] += gross
                values["fees_tax"] -= tax
            elif kind in {"deposit", "contribution", "external_inflow"}:
                values["external_cashflow"] += abs(net)
            elif kind in {"withdrawal", "redemption", "external_outflow"}:
                values["external_cashflow"] -= abs(net)
        trades = self._in_period(self._trades(), start, end)
        if not trades.empty:
            values["fees_tax"] -= sum(
                (_number(row.get("fee")) + _number(row.get("tax"))) * (_number(row.get("fx_rate"), 1.0) or 1.0)
                for _, row in trades.iterrows()
            )
        return values

    def _fx_change(self, start_snapshot: Dict[str, Any], end_snapshot: Dict[str, Any], currency: str | None = None) -> float:
        start_map, end_map = self._asset_map(start_snapshot), self._asset_map(end_snapshot)
        impact = 0.0
        for code in set(start_map) | set(end_map):
            start_asset = start_map.get(code, {})
            end_asset = end_map.get(code, {})
            asset_currency = str(end_asset.get("currency") or start_asset.get("currency") or "CNY").upper()
            if currency and asset_currency != str(currency).upper():
                continue
            if asset_currency == "CNY":
                continue
            quantity = min(_number(start_asset.get("quantity")), _number(end_asset.get("quantity")))
            if quantity <= 0:
                quantity = _number(start_asset.get("quantity")) or _number(end_asset.get("quantity"))
            local_price = _number(start_asset.get("price")) or _number(end_asset.get("price"))
            impact += quantity * local_price * (_number(end_asset.get("fx_rate"), 1.0) - _number(start_asset.get("fx_rate"), 1.0))
        return impact

    # ---------- portfolio tools ----------

    def portfolio__get_snapshot(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        return self._snapshot(args["as_of"])

    def portfolio__get_snapshot_range(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        start = self._snapshot(args["requested_start"])
        end = self._snapshot(args["requested_end"])
        return {
            "requested_start": args["requested_start"], "requested_end": args["requested_end"],
            "start": start, "end": end, "range_available": bool(start.get("available") and end.get("available")),
        }

    def portfolio__get_change_attribution(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        requested_start, requested_end = args["start"], args["end"]
        filters = args.get("filters") if isinstance(args.get("filters"), dict) else {}
        before = self._snapshot(requested_start, filters)
        after = self._snapshot(requested_end, filters)
        coverage_complete = True
        coverage_reason = ""
        actual_start = requested_start
        actual_end = requested_end

        # A return calculation must never pretend that an incomplete valuation
        # history covers the whole requested period.  When only the opening
        # snapshot is missing, calculate the verifiable sub-period and expose
        # the gap explicitly so the UI can give a useful answer without
        # labelling it as a full-period return.
        if (
            not before.get("available")
            and before.get("reason") == "SNAPSHOT_BEFORE_EARLIEST"
            and after.get("available")
            and before.get("earliest_available")
            and str(before["earliest_available"]) <= requested_end
        ):
            actual_start = str(before["earliest_available"])
            before = self._snapshot(actual_start, filters)
            coverage_complete = False
            coverage_reason = "OPENING_SNAPSHOT_MISSING"

        if after.get("available"):
            actual_end = str(after.get("actual_as_of") or requested_end)

        if not before.get("available") or not after.get("available"):
            return {
                "status": "SNAPSHOT_UNAVAILABLE",
                "requested_start": requested_start,
                "requested_end": requested_end,
                "coverage": {
                    "complete": False,
                    "reason_code": str(before.get("reason") or after.get("reason") or "SNAPSHOT_UNAVAILABLE"),
                    "earliest_available": before.get("earliest_available") or after.get("earliest_available"),
                    "latest_available": before.get("latest_available") or after.get("latest_available"),
                },
            }

        start, end = actual_start, actual_end
        change = _number(after["total_asset_cny"]) - _number(before["total_asset_cny"])
        components = self._cashflow_components(start, end)
        fx = self._fx_change(before, after)
        components["fx"] = fx
        explained_without_market = sum(components[key] for key in ["external_cashflow", "fx", "dividend", "interest", "fees_tax"])
        components["market"] = change - explained_without_market
        realized = sum(
            _number(item["amount_cny"]) for item in self._realized_trade_events()
            if start < item["date"] <= end and (not filters.get("asset_code") or item["asset_code"] == str(filters["asset_code"]).upper())
        )
        components["market_realized"] = realized
        components["market_unrealized"] = components["market"] - realized
        investment_return = sum(components[key] for key in ["market", "fx", "dividend", "interest", "fees_tax"])
        ordered = {key: _round(components[key]) for key in ["external_cashflow", "market", "market_realized", "market_unrealized", "fx", "dividend", "interest", "fees_tax"]}
        return {
            "status": "COMPLETED" if coverage_complete else "PARTIAL_COVERAGE",
            "requested_start": requested_start, "requested_end": requested_end,
            "start": start, "end": end,
            "start_total_cny": _round(before["total_asset_cny"]), "end_total_cny": _round(after["total_asset_cny"]),
            "total_change_cny": _round(change),
            "change_pct": _round(change / _number(before["total_asset_cny"]) * 100, 4) if _number(before["total_asset_cny"]) else None,
            "components": ordered, "investment_return_cny": _round(investment_return),
            "investment_return_pct": _round(investment_return / _number(before["total_asset_cny"]) * 100, 4) if _number(before["total_asset_cny"]) else None,
            "reconciliation_residual_cny": _round(change - (components["external_cashflow"] + investment_return)),
            "coverage": {
                "complete": coverage_complete,
                "reason_code": coverage_reason,
                "requested_start": requested_start,
                "requested_end": requested_end,
                "actual_start": start,
                "actual_end": end,
                "earliest_available": before.get("earliest_available"),
                "latest_available": after.get("latest_available"),
                "asset_count": after["asset_count"],
                "market_value_cny": after["total_asset_cny"],
                "market_value_pct": 100.0,
            },
            "definition": "投资收益=市场价格收益+汇率影响+分红+利息+费用税费；外部入金和出金不属于投资收益。",
        }

    def portfolio__get_layer_allocation_change(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        before, after = self._snapshot(args["start"]), self._snapshot(args["end"])
        if not before.get("available") or not after.get("available"):
            return {"status": "SNAPSHOT_UNAVAILABLE", "start": before, "end": after}
        before_map = {item["layer"]: item for item in before["layers"]}
        after_map = {item["layer"]: item for item in after["layers"]}
        return {
            "status": "COMPLETED", "start": args["start"], "end": args["end"],
            "layers": [{
                "layer": layer,
                "start_value_cny": _round(before_map.get(layer, {}).get("value_cny")),
                "end_value_cny": _round(after_map.get(layer, {}).get("value_cny")),
                "value_change_cny": _round(_number(after_map.get(layer, {}).get("value_cny")) - _number(before_map.get(layer, {}).get("value_cny"))),
                "start_pct": _round(before_map.get(layer, {}).get("allocation_pct"), 4),
                "end_pct": _round(after_map.get(layer, {}).get("allocation_pct"), 4),
                "percentage_point_change": _round(_number(after_map.get(layer, {}).get("allocation_pct")) - _number(before_map.get(layer, {}).get("allocation_pct")), 4),
            } for layer in LAYER_ORDER],
        }

    def portfolio__get_asset_contribution(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        code = str(args["asset_code"]).upper()
        before, after = self._snapshot(args["start"], {"asset_code": code}), self._snapshot(args["end"], {"asset_code": code})
        if not before.get("available") or not after.get("available"):
            return {"status": "SNAPSHOT_UNAVAILABLE", "start": before, "end": after}
        start_value, end_value = _number(before["total_asset_cny"]), _number(after["total_asset_cny"])
        trades = self._in_period(self._trades(), args["start"], args["end"])
        if not trades.empty:
            trades = trades[trades["asset_code"] == code]
        buys = sum(_number(row.get("net_cny")) or _number(row.get("net_local")) * (_number(row.get("fx_rate"), 1.0) or 1.0) for _, row in trades[trades["side"] == "BUY"].iterrows()) if not trades.empty else 0.0
        sells = sum(_number(row.get("net_cny")) or _number(row.get("net_local")) * (_number(row.get("fx_rate"), 1.0) or 1.0) for _, row in trades[trades["side"] == "SELL"].iterrows()) if not trades.empty else 0.0
        cashflows = self._in_period(self._cashflows(), args["start"], args["end"])
        if not cashflows.empty:
            cashflows = cashflows[cashflows["asset_code"] == code]
        dividend = sum(_number(row.get("net_cny")) or _number(row.get("amount_cny")) for _, row in cashflows[cashflows["type"].isin(["dividend", "distribution"])].iterrows()) if not cashflows.empty else 0.0
        contribution = end_value - start_value - buys + sells + dividend
        fx = self._fx_change(before, after)
        return {
            "status": "COMPLETED", "asset_code": code, "start": args["start"], "end": args["end"],
            "start_value_cny": _round(start_value), "end_value_cny": _round(end_value),
            "net_capital_invested_cny": _round(buys - sells), "dividend_cny": _round(dividend),
            "fx_contribution_cny": _round(fx), "price_and_other_contribution_cny": _round(contribution - fx),
            "total_contribution_cny": _round(contribution),
        }

    def portfolio__get_fx_attribution(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        before, after = self._snapshot(args["start"]), self._snapshot(args["end"])
        if not before.get("available") or not after.get("available"):
            return {"status": "SNAPSHOT_UNAVAILABLE", "start": before, "end": after}
        currency = str(args["currency"]).upper()
        return {"status": "COMPLETED", "currency": currency, "start": args["start"], "end": args["end"], "fx_impact_cny": _round(self._fx_change(before, after, currency))}

    def portfolio__reconcile_change(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        loader = context.get("result_loader")
        source = loader(args["attribution_result_ref"]) if callable(loader) else context.get("attribution_result")
        if isinstance(source, dict) and "result" in source:
            source = source["result"]
        if not isinstance(source, dict) or not source:
            raise ToolExecutionError("RESULT_REF_NOT_FOUND", "Attribution result_ref does not exist")
        components = source.get("components") or {}
        explained = _number(components.get("external_cashflow")) + sum(_number(components.get(key)) for key in ["market", "fx", "dividend", "interest", "fees_tax"])
        residual = _number(source.get("total_change_cny")) - explained
        return {
            "status": "COMPLETED", "start": args["start"], "end": args["end"],
            "total_change_cny": _round(source.get("total_change_cny")), "explained_change_cny": _round(explained),
            "residual_cny": _round(residual), "reconciled": abs(residual) < 0.01,
            "suggested_checks": [] if abs(residual) < 0.01 else ["missing_cashflow", "stale_or_missing_price", "missing_fx_rate"],
        }

    # ---------- simulation tools ----------

    def simulation__trade(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        as_of = str(context.get("current_date") or date.today().isoformat())
        snapshot = self._snapshot(as_of)
        if not snapshot.get("available"):
            raise ToolExecutionError("SNAPSHOT_UNAVAILABLE", "No portfolio snapshot is available")
        code, side = str(args["asset_code"]).upper(), str(args["side"]).upper()
        assets = self._asset_map(snapshot)
        asset = assets.get(code)
        if not asset:
            raise ToolExecutionError("ASSET_NOT_FOUND", f"Asset {code} is not in the portfolio snapshot")
        price_spec = args.get("price_spec") or {"type": "latest_available"}
        price = _number(price_spec.get("value")) if isinstance(price_spec, dict) and price_spec.get("type") == "explicit" else _number(asset.get("price"))
        fx = _number(asset.get("fx_rate"), 1.0) or 1.0
        if price <= 0:
            raise ToolExecutionError("PRICE_UNAVAILABLE", f"No price is available for {code}")
        quantity_spec = args["quantity_spec"]
        if not isinstance(quantity_spec, dict):
            raise ToolExecutionError("INVALID_QUANTITY_SPEC", "quantity_spec must be an object")
        spec_type, spec_value = str(quantity_spec.get("type") or ""), _number(quantity_spec.get("value"))
        current_qty = _number(asset.get("quantity"))
        if spec_type == "ratio":
            quantity = current_qty * spec_value
        elif spec_type in {"units", "quantity"}:
            quantity = spec_value
        elif spec_type == "cash_amount":
            cash_cny = spec_value * (1.0 if str(quantity_spec.get("currency") or "CNY").upper() == "CNY" else fx)
            quantity = cash_cny / (price * fx)
        elif spec_type == "target_weight":
            target_value = _number(snapshot["total_asset_cny"]) * spec_value
            quantity = abs(target_value - _number(asset.get("value_cny"))) / (price * fx)
        else:
            raise ToolExecutionError("INVALID_QUANTITY_SPEC", f"Unsupported quantity_spec.type: {spec_type}")
        if quantity <= 0 or (side == "SELL" and quantity > current_qty + 1e-8):
            raise ToolExecutionError("INVALID_SIMULATION_QUANTITY", "Simulation quantity is invalid or exceeds the position")
        trade_value = quantity * price * fx
        layer_totals = {item["layer"]: _number(item["value_cny"]) for item in snapshot["layers"]}
        before_layers = dict(layer_totals)
        asset_layer = asset["layer"]
        layer_totals[asset_layer] = layer_totals.get(asset_layer, 0.0) + (trade_value if side == "BUY" else -trade_value)
        funding = str(args.get("funding_source") or "")
        if funding and funding in assets:
            cash_layer = assets[funding]["layer"]
            layer_totals[cash_layer] = layer_totals.get(cash_layer, 0.0) + (-trade_value if side == "BUY" else trade_value)
        total_after = sum(layer_totals.values())
        return {
            "status": "SIMULATED", "read_only": True, "asset_code": code, "side": side,
            "quantity": _round(quantity, 8), "price": _round(price, 8), "currency": asset["currency"],
            "trade_value_cny": _round(trade_value), "total_asset_before_cny": _round(snapshot["total_asset_cny"]),
            "total_asset_after_cny": _round(total_after),
            "layers": [{
                "layer": layer, "before_cny": _round(before_layers.get(layer)), "after_cny": _round(layer_totals.get(layer)),
                "after_pct": _round(layer_totals.get(layer, 0.0) / total_after * 100, 4) if total_after else 0.0,
            } for layer in LAYER_ORDER],
            "scenario": {"tool_name": "simulation.trade", "arguments": args},
        }

    def simulation__exit(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        as_of = str(context.get("current_date") or date.today().isoformat())
        snapshot = self._snapshot(as_of, {"asset_code": args["asset_code"]})
        if not snapshot.get("available") or not snapshot.get("assets"):
            raise ToolExecutionError("ASSET_NOT_FOUND", f"Asset {args['asset_code']} is not in the portfolio")
        asset = snapshot["assets"][0]
        scope = args["quantity_scope"]
        ratio = 1.0 if str(scope).lower() == "all" else _number(scope.get("value")) if isinstance(scope, dict) else _number(scope)
        current_value = _number(asset["value_cny"]) * ratio
        proceeds = _number(args["expected_proceeds"])
        currency = str(args.get("currency") or "CNY").upper()
        proceeds_cny = proceeds if currency == "CNY" else proceeds * _number(asset.get("fx_rate"), 1.0)
        return {
            "status": "SIMULATED", "read_only": True, "asset_code": asset["asset_code"], "quantity_scope": scope,
            "current_value_cny": _round(current_value), "expected_proceeds_cny": _round(proceeds_cny),
            "estimated_gain_cny": _round(proceeds_cny - current_value),
            "scenario": {"tool_name": "simulation.exit", "arguments": args},
        }

    def simulation__market_shock(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        as_of = str(context.get("current_date") or date.today().isoformat())
        snapshot = self._snapshot(as_of)
        if not snapshot.get("available"):
            raise ToolExecutionError("SNAPSHOT_UNAVAILABLE", "No portfolio snapshot is available")
        target = args.get("target") if isinstance(args.get("target"), dict) else {}
        matched = []
        for asset in snapshot["assets"]:
            if target.get("currency") and asset["currency"] != str(target["currency"]).upper():
                continue
            if target.get("layer") and asset["layer"] != _layer(target["layer"]):
                continue
            if target.get("asset_type") and str(target["asset_type"]).lower() not in str(asset.get("asset_type") or "").lower() and not (str(target["asset_type"]).lower() == "equity" and any(token in str(asset.get("asset_type") or "").lower() for token in ["stock", "equity", "股票"])):
                continue
            if target.get("asset_code") and asset["asset_code"] != str(target["asset_code"]).upper():
                continue
            matched.append(asset)
        exposure = sum(_number(asset["value_cny"]) for asset in matched)
        impact = exposure * _number(args["change_pct"]) / 100.0
        return {
            "status": "SIMULATED", "read_only": True, "shock_type": args["shock_type"], "target": target,
            "change_pct": _number(args["change_pct"]), "matched_asset_count": len(matched),
            "affected_exposure_cny": _round(exposure), "impact_cny": _round(impact),
            "total_asset_before_cny": _round(snapshot["total_asset_cny"]), "total_asset_after_cny": _round(_number(snapshot["total_asset_cny"]) + impact),
        }

    def simulation__dividend_income(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        as_of = str(context.get("current_date") or date.today().isoformat())
        snapshot = self._snapshot(as_of, {"asset_code": args["asset_code"]})
        if not snapshot.get("available") or not snapshot.get("assets"):
            raise ToolExecutionError("ASSET_NOT_FOUND", f"Asset {args['asset_code']} is not in the portfolio")
        asset = snapshot["assets"][0]
        local = _number(asset["quantity"]) * _number(args["per_unit_amount"]) * int(args["periods"])
        scenario = args.get("fx_scenario") if isinstance(args.get("fx_scenario"), dict) else {}
        fx = _number(scenario.get("rate")) if scenario.get("type") == "explicit" else _number(asset.get("fx_rate"), 1.0)
        return {
            "status": "SIMULATED", "read_only": True, "asset_code": asset["asset_code"],
            "quantity": asset["quantity"], "per_unit_amount": _number(args["per_unit_amount"]),
            "frequency": args["frequency"], "periods": int(args["periods"]), "currency": str(args["currency"]).upper(),
            "gross_local": _round(local), "fx_rate": _round(fx, 8), "gross_cny": _round(local * fx),
        }

    # ---------- income tools ----------

    def _income_events(self, start: str, end: str) -> List[Dict[str, Any]]:
        events = [item for item in self._realized_trade_events() if start <= item["date"] <= end]
        cashflows = self._cashflows()
        if not cashflows.empty:
            cashflows = cashflows[(cashflows["_date"] >= date.fromisoformat(start)) & (cashflows["_date"] <= date.fromisoformat(end))]
        for _, row in cashflows.iterrows():
            kind = str(row.get("type") or "").lower()
            if kind not in {"dividend", "distribution", "interest", "coupon"}:
                continue
            income_type = "dividend" if kind in {"dividend", "distribution"} else "interest"
            gross = _number(row.get("gross_cny")) or _number(row.get("amount_cny")) or _number(row.get("net_cny"))
            tax = _number(row.get("tax_cny"))
            net = _number(row.get("net_cny")) or _number(row.get("amount_cny")) or (gross - tax)
            events.append({
                "date": row.get("_date").isoformat(), "asset_code": str(row.get("asset_code") or "").upper(),
                "asset_name": str(row.get("asset_name") or ""), "income_type": income_type,
                "gross_cny": _round(gross), "tax_cny": _round(tax), "net_cny": _round(net), "amount_cny": _round(net),
                "status": str(row.get("status") or "received").lower(),
            })
            if tax:
                events.append({
                    "date": row.get("_date").isoformat(), "asset_code": str(row.get("asset_code") or "").upper(),
                    "asset_name": str(row.get("asset_name") or ""), "income_type": "fees_tax",
                    "gross_cny": _round(tax), "tax_cny": _round(tax), "net_cny": _round(-tax), "amount_cny": _round(-tax), "status": "received",
                })
        return events

    def income__get_summary(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        requested = [str(item) for item in args["income_types"]]
        unknown = [item for item in requested if item not in INVESTMENT_INCOME_TYPES]
        if unknown:
            raise ToolExecutionError("INVALID_INCOME_TYPE", f"Unsupported income types: {unknown}")
        events = self._income_events(args["start"], args["end"])
        groups = defaultdict(lambda: {"gross_cny": 0.0, "tax_cny": 0.0, "net_cny": 0.0, "event_count": 0})
        group_by = list(args.get("group_by") or [])
        for event in events:
            if event["income_type"] not in requested:
                continue
            key_parts = []
            for field in group_by:
                if field == "year":
                    key_parts.append(event["date"][:4])
                elif field == "income_type":
                    key_parts.append(event["income_type"])
                elif field == "gross_net_tax":
                    key_parts.append(event["income_type"])
                else:
                    key_parts.append(str(event.get(field) or ""))
            key = tuple(key_parts) if key_parts else ("total",)
            bucket = groups[key]
            bucket["gross_cny"] += _number(event.get("gross_cny") or event.get("amount_cny"))
            bucket["tax_cny"] += _number(event.get("tax_cny"))
            bucket["net_cny"] += _number(event.get("net_cny") if event.get("net_cny") is not None else event.get("amount_cny"))
            bucket["event_count"] += 1
        rows = []
        for key, values in groups.items():
            row = {field: key[index] for index, field in enumerate(group_by)} if group_by else {"group": "total"}
            row.update({name: _round(value) if name != "event_count" else int(value) for name, value in values.items()})
            rows.append(row)
        return {
            "status": "COMPLETED", "start": args["start"], "end": args["end"], "income_types": requested,
            "group_by": group_by, "rows": rows,
            "net_total_cny": _round(sum(_number(event.get("amount_cny")) for event in events if event["income_type"] in requested)),
            "definition": "投资收益包含市场价格、汇率、分红、利息和费用税费；外部存取款及卖出本金不计入收益。",
        }

    def income__rank_by_asset(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        requested = set(str(item) for item in args["income_types"])
        events = self._income_events(args["start"], args["end"])
        totals = defaultdict(float)
        names: Dict[str, str] = {}
        basis = str(args.get("amount_basis") or "net_cny")
        for event in events:
            if event["income_type"] not in requested:
                continue
            code = event["asset_code"] or "UNASSIGNED"
            names[code] = event.get("asset_name") or code
            totals[code] += _number(event.get(basis) if event.get(basis) is not None else event.get("amount_cny"))
        rows = [
            {"rank": index + 1, "asset_code": code, "asset_name": names[code], "amount_cny": _round(amount)}
            for index, (code, amount) in enumerate(sorted(totals.items(), key=lambda item: item[1], reverse=True))
        ]
        return {"status": "COMPLETED", "start": args["start"], "end": args["end"], "income_types": sorted(requested), "amount_basis": basis, "rows": rows}

    def income__forecast(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        assumptions = args.get("assumptions") if isinstance(args.get("assumptions"), dict) else {}
        as_of = date.fromisoformat(str(assumptions.get("as_of") or context.get("current_date") or date.today().isoformat()))
        start, end = date.fromisoformat(args["start"]), date.fromisoformat(args["end"])
        types = set(assumptions.get("income_types") or ["dividend", "interest"])
        events = self._income_events(start.isoformat(), min(as_of, end).isoformat())
        received = sum(_number(item.get("amount_cny")) for item in events if item["income_type"] in types and item.get("status") != "pending")
        pending = sum(_number(item.get("amount_cny")) for item in events if item["income_type"] in types and item.get("status") == "pending")
        elapsed_days = max((min(as_of, end) - start).days + 1, 1)
        total_days = max((end - start).days + 1, 1)
        extrapolated = received / elapsed_days * total_days if args["method"] == "run_rate" else received
        return {
            "status": "SIMULATED", "read_only": True, "method": args["method"], "as_of": as_of.isoformat(),
            "received_cny": _round(received), "known_pending_cny": _round(pending),
            "extrapolated_full_period_cny": _round(extrapolated), "forecast_total_cny": _round(extrapolated + pending),
            "income_types": sorted(types),
        }

    # ---------- quality tools ----------

    def quality__run_checks(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        requested = [str(item) for item in args["checks"]]
        checks = [
            "layer_reconciliation", "missing_cost_basis", "performance_coverage", "duplicate_dividend",
            "negative_position", "oversell", "cashflow_currency_mismatch", "stale_price",
        ] if "all" in requested else requested
        issues: List[Dict[str, Any]] = []
        metrics: Dict[str, Any] = {}
        snapshot = self._snapshot(args["as_of"])
        assets = snapshot.get("assets", []) if snapshot.get("available") else []
        asset_map = {item["asset_code"]: item for item in assets}
        trades = self._trades()
        cashflows = self._cashflows()

        if "layer_reconciliation" in checks and snapshot.get("available"):
            layer_total = sum(_number(item["value_cny"]) for item in snapshot["layers"])
            residual = _number(snapshot["total_asset_cny"]) - layer_total
            metrics["layer_reconciliation_residual_cny"] = _round(residual)
            if abs(residual) >= 0.01:
                issues.append({"check": "layer_reconciliation", "severity": "error", "residual_cny": _round(residual)})

        if any(name in checks for name in ["missing_cost_basis", "performance_coverage"]):
            trade_codes = set(trades[trades["side"].isin(["BUY", "RESET"])]["asset_code"]) if not trades.empty else set()
            missing = [asset for asset in assets if asset["asset_code"] not in trade_codes]
            covered_value = sum(_number(asset["value_cny"]) for asset in assets if asset["asset_code"] in trade_codes)
            total = _number(snapshot.get("total_asset_cny"))
            metrics.update({
                "covered_asset_count": len(assets) - len(missing), "total_asset_count": len(assets),
                "covered_market_value_cny": _round(covered_value), "coverage_pct": _round(covered_value / total * 100, 4) if total else 0.0,
            })
            for asset in missing:
                issues.append({"check": "missing_cost_basis", "severity": "warning", "asset_code": asset["asset_code"]})

        if "duplicate_dividend" in checks and not cashflows.empty:
            dividends = cashflows[cashflows["type"].isin(["dividend", "distribution"])].copy()
            if not dividends.empty:
                duplicates = dividends[dividends.duplicated(subset=["date", "asset_code", "currency", "gross_cny"], keep=False)]
                for key, group in duplicates.groupby(["date", "asset_code", "currency", "gross_cny"], dropna=False):
                    issues.append({"check": "duplicate_dividend", "severity": "warning", "candidate_key": [str(value) for value in key], "uids": [str(value) for value in group["uid"].tolist()]})

        if any(name in checks for name in ["negative_position", "oversell"]) and not trades.empty:
            positions = defaultdict(float)
            for _, row in trades.reset_index().sort_values(["_date", "index"], kind="mergesort").iterrows():
                code, side, quantity = row["asset_code"], row["side"], _number(row["quantity"])
                if side in {"BUY", "RESET"}:
                    positions[code] = quantity if side == "RESET" else positions[code] + quantity
                elif side == "SELL":
                    before = positions[code]
                    positions[code] -= quantity
                    if quantity > before + 1e-8:
                        issues.append({"check": "oversell", "severity": "error", "asset_code": code, "date": row["_date"].isoformat(), "available": _round(before, 8), "sold": _round(quantity, 8)})
            for code, quantity in positions.items():
                if quantity < -1e-8:
                    issues.append({"check": "negative_position", "severity": "error", "asset_code": code, "quantity": _round(quantity, 8)})

        if "cashflow_currency_mismatch" in checks and not cashflows.empty:
            for _, row in cashflows.iterrows():
                code = str(row.get("asset_code") or "").upper()
                expected = str(asset_map.get(code, {}).get("currency") or "").upper()
                actual = str(row.get("currency") or "").upper()
                if code and expected and actual and expected != actual:
                    issues.append({"check": "cashflow_currency_mismatch", "severity": "warning", "uid": str(row.get("uid") or ""), "asset_code": code, "expected": expected, "actual": actual})

        if "stale_price" in checks:
            as_of = date.fromisoformat(args["as_of"])
            for asset in assets:
                age = (as_of - date.fromisoformat(asset["valuation_date"])).days
                if age > self.stale_price_days:
                    issues.append({"check": "stale_price", "severity": "warning", "asset_code": asset["asset_code"], "age_days": age, "threshold_days": self.stale_price_days})
        return {"status": "COMPLETED", "as_of": args["as_of"], "checks": checks, "issues": issues, "issue_count": len(issues), "metrics": metrics}

    # ---------- draft-only write tools ----------

    def portfolio__adjust_assets_batch(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        creator = context.get("draft_creator")
        if callable(creator):
            return creator("portfolio_adjustment", args, "")
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": args}

    def holding__reconcile_position(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        creator = context.get("draft_creator")
        if callable(creator):
            return creator("position_reconciliation", args, "")
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": args}

    def holding__record_fund_redemption(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        creator = context.get("draft_creator")
        if callable(creator):
            return creator("fund_redemption", args, "")
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": args}

    def cashflow__record_dividend(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        draft = {"type": "dividend", **args}
        if draft.get("per_share_amount") is not None:
            draft["amount_basis"] = "per_share"
        elif draft.get("gross_amount") is not None:
            draft["amount_basis"] = "total"
        creator = _context.get("draft_creator")
        if callable(creator):
            return creator("dividend", draft, "")
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": draft}

    def cashflow__record_interest(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        draft = {"type": "interest", **args}
        creator = _context.get("draft_creator")
        if callable(creator):
            return creator("interest", draft, "")
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": draft}

    def cashflow__record_external(self, args: Dict[str, Any], _context: Dict[str, Any]) -> Dict[str, Any]:
        draft = {"type": str(args["cashflow_type"]).lower(), **args}
        creator = _context.get("draft_creator")
        if callable(creator):
            return creator("external", draft, "")
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": draft}

    def trade__create_draft(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        source_ref = str(args.get("scenario_result_ref") or "")
        if args.get("scenario_result_ref"):
            loader = context.get("result_loader")
            source = loader(args["scenario_result_ref"]) if callable(loader) else {}
            if isinstance(source, dict) and "result" in source:
                source = source["result"]
            if not source:
                raise ToolExecutionError("RESULT_REF_NOT_FOUND", "Scenario result_ref does not exist")
            scenario = source.get("scenario") or {}
            draft = dict(scenario.get("arguments") or {})
            for key in ["side", "asset_code", "quantity", "price", "currency"]:
                if source.get(key) is not None:
                    draft[key] = source[key]
        else:
            draft = dict(args.get("trade") or {})
        creator = context.get("draft_creator")
        if callable(creator):
            return creator("trade", draft, source_ref)
        return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "draft": draft}

    def command__confirm(self, args: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        confirmer = context.get("command_confirmer")
        if not callable(confirmer):
            raise ToolExecutionError("CONFIRM_HANDLER_UNAVAILABLE", "Command confirmation handler is not configured")
        result = confirmer(str(args["command_id"]), int(args["expected_version"]))
        return {"status": "EXECUTED", "persisted_business_data": True, "confirmation": result}
