from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
from pathlib import Path
import math
import time
import json

from domain.analyzer import AssetAnalyzer
from storage.manager import StorageManager
from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderResult, normalize_market
from providers.registry import registry
import uuid

app = FastAPI(title="Asset Manager API")
US_CLOSE_PRICE_SOURCES = {"fmp"}
CN_A_CLOSE_PRICE_SOURCES = {"tushare"}
HK_CLOSE_PRICE_SOURCES = {"akshare"}
FX_CLOSE_SOURCES = {"fmp"}
PROVIDER_CACHE_TTL_SECONDS = 300
LIVE_PRICE_CACHE_TTL_SECONDS = 60
TRADE_HISTORY_LIMIT = 50
_provider_cache: Dict[tuple, tuple] = {}

# Setup references (injected later)
storage_mgr: StorageManager = None
asset_analyzer: AssetAnalyzer = None

class AssetEntry(BaseModel):
    uid: Optional[str] = None
    layer: str
    asset_type: str
    asset_code: str
    asset_name: Optional[str] = ""
    market: str
    currency: str
    quantity: float
    price: float
    fx_rate: float
    record_date: str

class FxRatesUpdate(BaseModel):
    usd: float
    hkd: float

class TradeEntry(BaseModel):
    uid: Optional[str] = None
    trade_date: str
    asset_code: str
    asset_name: Optional[str] = ""
    market: str
    currency: str
    side: str
    quantity: float
    price: float
    fee: float = 0.0
    tax: float = 0.0
    notes: Optional[str] = ""

class PortfolioGroupMember(BaseModel):
    asset_code: str
    target_pct: float = 0.0

class PortfolioGroup(BaseModel):
    id: Optional[str] = None
    name: str
    members: List[PortfolioGroupMember]


@app.get("/api/fee-policy")
def get_fee_policy():
    return _load_fee_policy()


@app.post("/api/fee-policy")
def update_fee_policy(policy: Dict[str, object]):
    try:
        storage_mgr._backup()
        with open(storage_mgr.fee_policy_path, "w", encoding="utf-8") as f:
            json.dump(policy, f, ensure_ascii=False, indent=2)
        return {"status": "success", "data": policy}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/portfolio-groups")
def get_portfolio_groups():
    return _load_portfolio_groups()


@app.post("/api/portfolio-groups")
def update_portfolio_groups(groups: List[PortfolioGroup]):
    try:
        normalized = []
        for group in groups:
            group_id = (group.id or group.name or str(uuid.uuid4())).strip() or str(uuid.uuid4())
            members = []
            seen_codes = set()
            for member in group.members:
                code = str(member.asset_code or "").strip().upper()
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                members.append({"asset_code": code, "target_pct": round(_to_float(member.target_pct), 4)})
            normalized.append({"id": group_id, "name": str(group.name or group_id).strip(), "members": members})
        storage_mgr._backup()
        storage_mgr.portfolio_groups_path.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"status": "success", "data": normalized}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/cache/clear")
def clear_cache():
    _provider_cache.clear()
    deleted = []
    for path in [storage_mgr.cached_prices_path, storage_mgr.historical_prices_path, storage_mgr.historical_fx_path]:
        if path.exists():
            path.unlink()
            deleted.append(path.name)
    return {"status": "success", "deleted": deleted, "memory_cache_cleared": True}


@app.get("/api/trades")
def get_trades(asset_code: Optional[str] = None):
    default_columns = [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes"
    ]
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
    if df.empty:
        return []

    if asset_code:
        code = asset_code.strip().upper()
        df = df[df["asset_code"].astype(str).str.upper() == code]

    if df.empty:
        return []

    df = df.sort_values(["date", "uid"], ascending=[False, False]).fillna("")
    return df.to_dict(orient="records")


@app.post("/api/trades")
def add_trade(entry: TradeEntry):
    try:
        before_state = _capture_trade_state()
        side = str(entry.side or "").strip().upper()
        if side not in {"BUY", "SELL"}:
            raise HTTPException(status_code=400, detail="side must be BUY or SELL")

        quantity = _to_float(entry.quantity)
        price = _to_float(entry.price)
        fee = _to_float(entry.fee)
        tax = _to_float(entry.tax)
        if quantity <= 0:
            raise HTTPException(status_code=400, detail="quantity must be greater than 0")
        if price < 0:
            raise HTTPException(status_code=400, detail="price must be >= 0")

        currency = str(entry.currency or "CNY").upper()
        fee_source = "manual" if fee > 0 or tax > 0 else "none"
        gross_local = round(quantity * price, 6)

        net_local = round(gross_local + fee + tax, 6) if side == "BUY" else round(gross_local - fee - tax, 6)

        row_uid = entry.uid if entry.uid else str(uuid.uuid4())
        row = {
            "uid": row_uid,
            "date": entry.trade_date,
            "asset_code": str(entry.asset_code or "").strip().upper(),
            "asset_name": str(entry.asset_name or "").strip(),
            "market": entry.market,
            "currency": currency,
            "side": side,
            "quantity": quantity,
            "price": price,
            "fee": fee,
            "tax": tax,
            "fee_source": fee_source,
            "fx_rate": 1.0,
            "gross_local": gross_local,
            "net_local": net_local,
            "gross_cny": 0.0,
            "net_cny": 0.0,
            "notes": str(entry.notes or "").strip(),
        }

        df = pd.DataFrame([row])
        storage_mgr._append_csv_safe(storage_mgr.trades_path, df, unique_cols=["uid"])
        _sync_assets_from_trade_positions({row["asset_code"]})
        _record_trade_action(f"trade {side} {row['asset_code']}", before_state, _capture_trade_state())
        return {"status": "success", "message": f"saved {row['asset_code']} {side}", "data": row}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/trades/id/{uid}")
def delete_trade(uid: str):
    try:
        before_state = _capture_trade_state()
        default_columns = ["uid"]
        df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
        if df.empty:
            return {"status": "success", "message": "empty"}
        deleted_codes = set(df[df["uid"].astype(str) == uid].get("asset_code", pd.Series(dtype=str)).fillna("").astype(str).str.upper())
        df = df[df["uid"].astype(str) != uid]
        df.to_csv(storage_mgr.trades_path, index=False)
        _sync_assets_from_trade_positions(deleted_codes)
        _record_trade_action(f"delete trade {uid}", before_state, _capture_trade_state())
        return {"status": "success", "message": "deleted"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/trades/position-summary")
def get_trade_position_summary():
    default_columns = [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes"
    ]
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
    if df.empty:
        return []
    return _build_trade_position_summary(df)


@app.get("/api/trades/history")
def get_trade_history():
    undo_stack = _read_json_stack(storage_mgr.trade_undo_stack_path)
    redo_stack = _read_json_stack(storage_mgr.trade_redo_stack_path)
    return {
        "undo_count": len(undo_stack),
        "redo_count": len(redo_stack),
        "latest_undo": _history_summary(undo_stack[-1]) if undo_stack else None,
        "latest_redo": _history_summary(redo_stack[-1]) if redo_stack else None,
    }


@app.post("/api/trades/undo")
def undo_trade_action():
    undo_stack = _read_json_stack(storage_mgr.trade_undo_stack_path)
    if not undo_stack:
        return {"status": "empty", "message": "no action to undo"}
    redo_stack = _read_json_stack(storage_mgr.trade_redo_stack_path)
    entry = undo_stack.pop()
    _restore_trade_state(entry["before"])
    _sync_assets_from_trade_positions()
    redo_stack.append(entry)
    _write_json_stack(storage_mgr.trade_undo_stack_path, undo_stack)
    _write_json_stack(storage_mgr.trade_redo_stack_path, redo_stack)
    _append_trade_action_log("undo", entry)
    return {"status": "success", "action": _history_summary(entry)}


@app.post("/api/trades/redo")
def redo_trade_action():
    redo_stack = _read_json_stack(storage_mgr.trade_redo_stack_path)
    if not redo_stack:
        return {"status": "empty", "message": "no action to redo"}
    undo_stack = _read_json_stack(storage_mgr.trade_undo_stack_path)
    entry = redo_stack.pop()
    _restore_trade_state(entry["after"])
    _sync_assets_from_trade_positions()
    undo_stack.append(entry)
    _write_json_stack(storage_mgr.trade_undo_stack_path, undo_stack)
    _write_json_stack(storage_mgr.trade_redo_stack_path, redo_stack)
    _append_trade_action_log("redo", entry)
    return {"status": "success", "action": _history_summary(entry)}


@app.post("/api/trades/bootstrap-from-assets")
def bootstrap_trades_from_assets():
    before_state = _capture_trade_state()
    if not storage_mgr.valuations_path.exists():
        return {"status": "success", "created": 0, "skipped": 0, "message": "no assets"}

    assets_df = pd.read_csv(storage_mgr.valuations_path)
    if assets_df.empty:
        return {"status": "success", "created": 0, "skipped": 0, "message": "no assets"}

    assets_df = assets_df.sort_values("date").drop_duplicates(subset=["asset_code"], keep="last").fillna("")
    default_columns = [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes"
    ]
    trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
    existing_codes = set()
    if not trades_df.empty and "asset_code" in trades_df.columns:
        existing_codes = set(trades_df["asset_code"].fillna("").astype(str).str.upper())

    rows = []
    skipped = 0
    for _, asset in assets_df.iterrows():
        asset_dict = asset.to_dict()
        asset_code = str(asset_dict.get("asset_code", "")).strip().upper()
        if not asset_code or asset_code in existing_codes or not _is_stock_asset(asset_dict):
            skipped += 1
            continue

        quantity = _to_float(asset_dict.get("quantity"))
        price = _to_float(asset_dict.get("price"))
        if quantity <= 0 or price < 0:
            skipped += 1
            continue

        gross_local = round(quantity * price, 6)
        rows.append({
            "uid": f"bootstrap-{asset_dict.get('uid') or asset_code}",
            "date": str(asset_dict.get("date") or date.today().isoformat()),
            "asset_code": asset_code,
            "asset_name": str(asset_dict.get("asset_name", "")).strip(),
            "market": str(asset_dict.get("market", "")).strip(),
            "currency": str(asset_dict.get("currency", "CNY") or "CNY").upper(),
            "side": "BUY",
            "quantity": quantity,
            "price": price,
            "fee": 0.0,
            "tax": 0.0,
            "fee_source": "none",
            "fx_rate": 1.0,
            "gross_local": gross_local,
            "net_local": gross_local,
            "gross_cny": 0.0,
            "net_cny": 0.0,
            "notes": "initial position imported from current asset snapshot",
        })

    if rows:
        storage_mgr._append_csv_safe(storage_mgr.trades_path, pd.DataFrame(rows), unique_cols=["uid"])
        _sync_assets_from_trade_positions({str(row["asset_code"]).upper() for row in rows})
        _record_trade_action("bootstrap current assets", before_state, _capture_trade_state())
    return {"status": "success", "created": len(rows), "skipped": skipped}


@app.get("/api/portfolio/timeseries")
def get_portfolio_timeseries(start: Optional[str] = None, end: Optional[str] = None, freq: str = "daily"):
    default_columns = [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes"
    ]
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
    if df.empty:
        return []

    try:
        rows = _build_portfolio_timeseries(df, start, end)
        if freq.lower() in {"weekly", "week", "w"}:
            rows = _resample_weekly(rows)
        elif freq.lower() not in {"daily", "day", "d"}:
            raise HTTPException(status_code=400, detail="freq must be daily or weekly")
        return rows
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/fx/latest")
def get_latest_fx_rates():
    pairs = [("USD", "CNY"), ("CNY", "USD"), ("HKD", "CNY"), ("CNY", "HKD")]
    return {f"{base}_{quote}": _fetch_fx_rate(base, quote) for base, quote in pairs}

@app.get("/api/assets")
def get_assets():
    if not storage_mgr.valuations_path.exists():
        return []
    df = pd.read_csv(storage_mgr.valuations_path)
    if df.empty:
        return []
        
    # Keep only the latest entry for each asset_code 
    # to avoid older rows overwriting or disappearing when dates differ
    df = df.sort_values('date', kind='mergesort').drop_duplicates(subset=['asset_code'], keep='last')
    
    df = df.fillna("")
    return df.to_dict(orient="records")

@app.get("/api/assets/current-prices")
def get_current_prices(live: bool = False):
    if not storage_mgr.valuations_path.exists():
        return []

    df = pd.read_csv(storage_mgr.valuations_path)
    if df.empty:
        return []

    df = df.sort_values('date', kind='mergesort').drop_duplicates(subset=['asset_code'], keep='last')
    df = df.fillna("")

    assets = [asset for asset in df.to_dict(orient="records") if _is_stock_asset(asset)]
    fx_results = _fetch_fx_rates_for_assets(assets)
    trade_costs = _load_trade_cost_basis()
    price_results = _fetch_us_return_prices(assets, use_live=live)
    price_results.update(_fetch_ah_return_prices(assets))

    rows = []
    for asset in assets:
        symbol = str(asset.get("asset_code", "")).strip().upper()
        recorded_price = _to_float(asset.get("price"))
        quantity = _to_float(asset.get("quantity"))
        trade_cost = trade_costs.get(symbol)
        cost_price_local = _to_float(trade_cost.get("avg_cost_local")) if trade_cost else 0.0
        cost_price_cny = 0.0
        cost_value_cny = 0.0
        cost_source = "trade" if cost_price_local > 0 else "asset_entry"
        recorded_fx_rate = _to_float(asset.get("fx_rate")) or 1.0
        fx_rate = recorded_fx_rate
        market = normalize_market(str(asset.get("market", "")))
        current_price = recorded_price
        source = "manual"
        error = ""
        fx_source = "manual"
        fx_error = ""

        currency = str(asset.get("currency", "CNY") or "CNY").upper()
        if currency != "CNY":
            fx_result = fx_results.get(currency) or {"ok": False, "error": f"FX unavailable for {currency}/CNY", "source": "registry"}
            if fx_result["ok"]:
                fx_rate = _to_float(fx_result["rate"])
                fx_source = fx_result["source"]
                asset["fx_as_of"] = fx_result.get("date", "")
            else:
                fx_error = fx_result["error"]

        if market in {Market.US, Market.CN_A, Market.HK} and symbol:
            result = price_results.get(symbol)
            if result and result.ok:
                current_price = _extract_price(result.data)
                price_kind = result.raw.get("price_kind", "previous_close") if isinstance(result.raw, dict) else "previous_close"
                source = f"{result.source}_{price_kind}"
                asset["price_as_of"] = result.raw.get("date", "") if isinstance(result.raw, dict) else ""
                asset["price_kind"] = price_kind
                asset["live_requested"] = live
            elif result:
                error = result.error or "provider price unavailable"

        if cost_source == "asset_entry":
            cost_price_local = recorded_price
        cost_price_cny = cost_price_local * fx_rate
        cost_value_cny = round(quantity * cost_price_local * fx_rate, 2)

        current_value_cny = round(quantity * current_price * fx_rate, 2)
        gain_cny = round(current_value_cny - cost_value_cny, 2)
        gain_pct = round((current_value_cny / cost_value_cny - 1) * 100, 2) if cost_value_cny else 0

        rows.append({
            **asset,
            "current_price": current_price,
            "cost_price_local": round(cost_price_local, 6),
            "cost_price_cny": round(cost_price_cny, 6),
            "cost_source": cost_source,
            "fx_rate": fx_rate,
            "recorded_fx_rate": recorded_fx_rate,
            "fx_source": fx_source,
            "fx_error": fx_error,
            "current_value_cny": current_value_cny,
            "cost_value_cny": cost_value_cny,
            "gain_cny": gain_cny,
            "gain_pct": gain_pct,
            "price_source": source,
            "price_error": error,
        })

    return rows

def _is_stock_asset(asset: Dict[str, object]) -> bool:
    asset_type = str(asset.get("asset_type", ""))
    return "股票" in asset_type or "Stock" in asset_type

def _fetch_fx_rates_for_assets(assets: List[Dict[str, object]]) -> Dict[str, Dict[str, object]]:
    currencies = sorted({str(asset.get("currency", "CNY") or "CNY").upper() for asset in assets})
    results: Dict[str, Dict[str, object]] = {}
    for currency in currencies:
        if currency == "CNY":
            continue
        results[currency] = _fetch_fx_rate(currency, "CNY")
    return results

def _load_trade_cost_basis() -> Dict[str, Dict[str, object]]:
    default_columns = [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes"
    ]
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
    if df.empty:
        return {}
    summary = _build_trade_position_summary(df)
    return {
        str(row.get("asset_code", "")).upper(): row
        for row in summary
        if _to_float(row.get("position_qty")) > 0 and _to_float(row.get("avg_cost_local")) > 0
    }

def _is_us_market_open(now: Optional[datetime] = None) -> bool:
    eastern = ZoneInfo("America/New_York")
    now_et = (now or datetime.now(tz=eastern)).astimezone(eastern)
    if now_et.weekday() >= 5:
        return False
    return dt_time(9, 30) <= now_et.time() < dt_time(16, 0)

def _fetch_us_return_prices(assets: List[Dict[str, object]], use_live: bool):
    if not use_live:
        return _fetch_us_price_requests(assets, "previous_close", PROVIDER_CACHE_TTL_SECONDS)

    live_results = _fetch_us_price_requests(assets, "live", LIVE_PRICE_CACHE_TTL_SECONDS)
    failed_assets = [asset for asset in assets if normalize_market(str(asset.get("market", ""))) == Market.US and not live_results.get(str(asset.get("asset_code", "")).strip().upper(), ProviderResult.failure("registry", "missing live result")).ok]
    if failed_assets:
        fallback_results = _fetch_us_price_requests(failed_assets, "previous_close", PROVIDER_CACHE_TTL_SECONDS)
        live_results.update(fallback_results)
    return live_results

def _fetch_ah_return_prices(assets: List[Dict[str, object]]):
    results = _fetch_market_price_requests(assets, {Market.CN_A}, CN_A_CLOSE_PRICE_SOURCES, PROVIDER_CACHE_TTL_SECONDS)
    results.update(_fetch_market_price_requests(assets, {Market.HK}, HK_CLOSE_PRICE_SOURCES, PROVIDER_CACHE_TTL_SECONDS))
    return results

def _fetch_market_price_requests(assets: List[Dict[str, object]], markets: set, allowed_provider_ids: set, cache_ttl_seconds: int):
    requests = {}
    for asset in assets:
        symbol = str(asset.get("asset_code", "")).strip().upper()
        market = normalize_market(str(asset.get("market", "")))
        if not symbol or market not in markets:
            continue
        requests[symbol] = DataRequest(
            category=DataCategory.PRICE,
            symbol=symbol,
            market=market,
            asset_type=AssetType.EQUITY,
            currency=str(asset.get("currency", "CNY") or "CNY"),
            as_of=date.today(),
            fields=("price",),
            params={"price_kind": "previous_close"},
        )

    if not requests:
        return {}

    results = {}
    pending = {}
    for symbol, request in requests.items():
        cache_key = _provider_cache_key(request, allowed_provider_ids)
        cached = _get_provider_cache(cache_key, cache_ttl_seconds)
        if cached is not None:
            results[symbol] = cached
        else:
            pending[symbol] = (request, cache_key)

    if not pending:
        return results

    max_workers = min(8, len(pending))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(registry.fetch, request, allowed_provider_ids): (symbol, cache_key)
            for symbol, (request, cache_key) in pending.items()
        }
        for future in as_completed(futures):
            symbol, cache_key = futures[future]
            try:
                result = _tag_price_result(future.result(), "previous_close")
                results[symbol] = result
                _set_provider_cache(cache_key, result)
            except Exception as error:
                results[symbol] = ProviderResult.failure("registry", str(error))
    return results

def _fetch_us_price_requests(assets: List[Dict[str, object]], price_kind: str, cache_ttl_seconds: int):
    requests = {}
    request_symbols = {}
    for asset in assets:
        symbol = str(asset.get("asset_code", "")).strip().upper()
        if not symbol or normalize_market(str(asset.get("market", ""))) != Market.US:
            continue
        provider_symbol = _provider_price_symbol(symbol, Market.US)
        params = {"price_kind": "previous_close"} if price_kind == "previous_close" else {"price_kind": "live"}
        requests[symbol] = DataRequest(
            category=DataCategory.PRICE,
            symbol=provider_symbol,
            market=Market.US,
            asset_type=AssetType.EQUITY,
            currency=str(asset.get("currency", "USD")) or "USD",
            as_of=date.today(),
            fields=("price",),
            params=params,
        )
        request_symbols[symbol] = provider_symbol

    if not requests:
        return {}

    results = {}
    pending = {}
    for symbol, request in requests.items():
        cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
        cached = _get_provider_cache(cache_key, cache_ttl_seconds)
        if cached is not None:
            results[symbol] = cached
        else:
            pending[symbol] = (request, cache_key)

    if not pending:
        return results

    max_workers = min(8, len(pending))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(registry.fetch, request, US_CLOSE_PRICE_SOURCES): (symbol, cache_key)
            for symbol, (request, cache_key) in pending.items()
        }
        for future in as_completed(futures):
            symbol, cache_key = futures[future]
            try:
                result = future.result()
                result = _tag_price_result(result, price_kind)
                result = _tag_provider_symbol_result(result, request_symbols.get(symbol, symbol))
                results[symbol] = result
                _set_provider_cache(cache_key, result)
            except Exception as error:
                results[symbol] = ProviderResult.failure("registry", str(error))
    return results

def _tag_price_result(result: ProviderResult, price_kind: str) -> ProviderResult:
    if not result.ok:
        return result
    raw = dict(result.raw) if isinstance(result.raw, dict) else {}
    raw["price_kind"] = price_kind
    if price_kind == "live" and not raw.get("date"):
        raw["date"] = datetime.now(tz=ZoneInfo("America/New_York")).isoformat(timespec="seconds")
    return ProviderResult.success(result.source, result.data, result.as_of, raw=raw, warnings=result.warnings)

def _tag_provider_symbol_result(result: ProviderResult, provider_symbol: str) -> ProviderResult:
    if not result.ok:
        return result
    raw = dict(result.raw) if isinstance(result.raw, dict) else {}
    raw["provider_symbol"] = provider_symbol
    return ProviderResult.success(result.source, result.data, result.as_of, raw=raw, warnings=result.warnings)

def _provider_price_symbol(symbol: str, market: Market) -> str:
    normalized = str(symbol or "").strip().upper()
    if market == Market.US and normalized == "SOGV":
        return "SGOV"
    return normalized

def _to_float(value):
    try:
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0

def _extract_price(data):
    if isinstance(data, dict):
        return _to_float(data.get("price"))
    return _to_float(data)

def _fetch_fx_rate(currency: str, target_currency: str, as_of: Optional[date] = None):
    request = DataRequest(
        category=DataCategory.FX,
        market=Market.GLOBAL,
        asset_type=AssetType.FX,
        currency=currency,
        target_currency=target_currency,
        as_of=as_of or date.today(),
        fields=("rate",),
        params={"rate_kind": "previous_close"},
    )
    cache_key = _provider_cache_key(request, FX_CLOSE_SOURCES)
    cached_result = _get_provider_cache(cache_key)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=FX_CLOSE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if result.ok:
        return {
            "ok": True,
            "rate": _to_float(result.data),
            "source": result.source,
            "date": result.raw.get("date", "") if isinstance(result.raw, dict) else "",
            "raw": result.raw,
        }
    return {"ok": False, "rate": None, "source": result.source, "date": "", "error": result.error or "provider FX unavailable"}

def _provider_cache_key(request: DataRequest, allowed_provider_ids) -> tuple:
    return (
        request.category.value,
        request.symbol,
        request.market.value,
        request.asset_type.value,
        request.currency,
        request.target_currency,
        request.as_of.isoformat() if request.as_of else None,
        tuple(request.fields),
        tuple(sorted(request.params.items())),
        tuple(sorted(allowed_provider_ids)) if allowed_provider_ids else None,
    )

def _get_provider_cache(cache_key: tuple, ttl_seconds: int = PROVIDER_CACHE_TTL_SECONDS):
    cached = _provider_cache.get(cache_key)
    if not cached:
        return None
    fetched_at, result = cached
    if time.time() - fetched_at > ttl_seconds:
        _provider_cache.pop(cache_key, None)
        return None
    return result

def _set_provider_cache(cache_key: tuple, result) -> None:
    _provider_cache[cache_key] = (time.time(), result)


def _fetch_asset_close(asset_code: str, market: str, currency: str, as_of: date):
    if normalize_market(market) != Market.US:
        return {"ok": False, "price": None, "source": "manual", "date": "", "error": "historical close provider not configured for this market"}

    request = DataRequest(
        category=DataCategory.PRICE,
        symbol=asset_code,
        market=Market.US,
        asset_type=AssetType.EQUITY,
        currency=currency,
        as_of=as_of + timedelta(days=1),
        fields=("price",),
        params={"price_kind": "previous_close"},
    )
    cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
    cached_result = _get_provider_cache(cache_key)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=US_CLOSE_PRICE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if result.ok:
        return {
            "ok": True,
            "price": _extract_price(result.data),
            "source": result.source,
            "date": result.raw.get("date", "") if isinstance(result.raw, dict) else "",
            "error": "",
        }
    return {"ok": False, "price": None, "source": result.source, "date": "", "error": result.error or "provider price unavailable"}


def _build_portfolio_timeseries(df: pd.DataFrame, start: Optional[str], end: Optional[str]) -> List[Dict[str, object]]:
    work = df.copy()
    work["date"] = pd.to_datetime(work["date"], errors="coerce").dt.date
    work = work.dropna(subset=["date"])
    if work.empty:
        return []

    for col in ["quantity", "price", "fee", "tax", "fx_rate", "net_local", "net_cny"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0.0)
    for col in ["asset_code", "asset_name", "market", "currency", "side", "fee_source"]:
        if col not in work.columns:
            work[col] = ""
        work[col] = work[col].fillna("").astype(str)
    work["asset_code"] = work["asset_code"].str.upper()
    work["side"] = work["side"].str.upper()

    min_trade_date = work["date"].min()
    max_trade_date = work["date"].max()
    start_date = date.fromisoformat(start) if start else min_trade_date
    end_date = date.fromisoformat(end) if end else max(date.today(), max_trade_date)
    if start_date > end_date:
        raise HTTPException(status_code=400, detail="start must be <= end")

    work["_row_order"] = range(len(work))
    work = work[work["date"] <= end_date].sort_values(["date", "_row_order"])
    states: Dict[str, Dict[str, object]] = {}
    rows: List[Dict[str, object]] = []

    pre_start_trades = work[work["date"] < start_date]
    for _, trade in pre_start_trades.iterrows():
        _apply_trade_to_states(states, trade)

    in_range_trades = work[work["date"] >= start_date]
    grouped = {trade_date: group for trade_date, group in in_range_trades.groupby("date")}

    current_date = start_date
    while current_date <= end_date:
        day_trades = grouped.get(current_date)
        if day_trades is not None:
            for _, trade in day_trades.iterrows():
                _apply_trade_to_states(states, trade)

        rows.append(_snapshot_portfolio_state(current_date, states))
        current_date += timedelta(days=1)

    return rows


def _apply_trade_to_states(states: Dict[str, Dict[str, object]], trade) -> None:
    asset_code = str(trade["asset_code"]).upper()
    state = states.setdefault(asset_code, {
        "asset_code": asset_code,
        "asset_name": str(trade.get("asset_name", "")),
        "market": str(trade.get("market", "")),
        "currency": str(trade.get("currency", "CNY") or "CNY").upper(),
        "quantity": 0.0,
        "cost_local": 0.0,
        "realized_local": 0.0,
        "fees_local": 0.0,
        "last_price": 0.0,
        "last_fx_rate": 1.0,
        "warnings": [],
    })

    quantity = float(trade.get("quantity", 0.0))
    net_local = float(trade.get("net_local", 0.0))
    fee = float(trade.get("fee", 0.0)) + float(trade.get("tax", 0.0))
    side = str(trade.get("side", "")).upper()

    state["asset_name"] = str(trade.get("asset_name", "")) or state["asset_name"]
    state["market"] = str(trade.get("market", "")) or state["market"]
    state["currency"] = str(trade.get("currency", "CNY") or "CNY").upper()
    state["last_price"] = float(trade.get("price", 0.0))
    state["fees_local"] = float(state["fees_local"]) + fee

    if side == "BUY":
        state["quantity"] = float(state["quantity"]) + quantity
        state["cost_local"] = float(state["cost_local"]) + net_local
        return

    if side == "RESET":
        state["quantity"] = quantity
        state["cost_local"] = net_local
        return

    if side != "SELL":
        state["warnings"].append(f"Unknown side {side} ignored")
        return

    current_qty = float(state["quantity"])
    if current_qty <= 0:
        state["warnings"].append(f"SELL without position on {trade['date']}")
        return

    sell_qty = min(quantity, current_qty)
    if quantity > current_qty:
        state["warnings"].append(f"SELL qty {quantity:.4f} exceeds position {current_qty:.4f} on {trade['date']}")
    avg_local = float(state["cost_local"]) / current_qty if current_qty else 0.0
    state["realized_local"] = float(state["realized_local"]) + net_local - avg_local * sell_qty
    state["cost_local"] = float(state["cost_local"]) - avg_local * sell_qty
    state["quantity"] = current_qty - sell_qty
    if abs(float(state["quantity"])) < 1e-10:
        state["quantity"] = 0.0
        state["cost_local"] = 0.0


def _snapshot_portfolio_state(snapshot_date: date, states: Dict[str, Dict[str, object]]) -> Dict[str, object]:
    holdings = []
    total_value_cny = 0.0
    cost_basis_cny = 0.0
    realized_pnl_cny = 0.0
    total_fees_cny = 0.0
    estimated_fees_cny = 0.0

    for state in states.values():
        quantity = float(state["quantity"])
        currency = str(state["currency"]).upper()
        fx_rate = 1.0
        fx_source = "CNY" if currency == "CNY" else "provider"
        fx_error = ""
        if currency != "CNY":
            fx_result = _fetch_fx_rate(currency, "CNY", snapshot_date + timedelta(days=1))
            if fx_result["ok"]:
                fx_rate = _to_float(fx_result["rate"])
                fx_source = fx_result["source"]
            else:
                fx_error = fx_result["error"]

        realized_pnl_cny += float(state["realized_local"]) * fx_rate
        total_fees_cny += float(state["fees_local"]) * fx_rate
        if quantity <= 0:
            continue

        price_result = _fetch_asset_close(str(state["asset_code"]), str(state["market"]), currency, snapshot_date)
        close_price = float(state["last_price"] or 0.0)
        price_source = "trade"
        price_error = ""
        if price_result["ok"]:
            close_price = _to_float(price_result["price"])
            price_source = price_result["source"]
        else:
            price_error = price_result["error"]

        market_value_cny = quantity * close_price * fx_rate
        cost_cny = float(state["cost_local"]) * fx_rate
        total_value_cny += market_value_cny
        cost_basis_cny += cost_cny
        holdings.append({
            "asset_code": state["asset_code"],
            "asset_name": state["asset_name"],
            "market": state["market"],
            "currency": currency,
            "quantity": round(quantity, 8),
            "close_price": round(close_price, 6),
            "price_source": price_source,
            "price_error": price_error,
            "fx_rate": round(fx_rate, 6),
            "fx_source": fx_source,
            "fx_error": fx_error,
            "market_value_cny": round(market_value_cny, 2),
            "cost_basis_cny": round(cost_cny, 2),
            "unrealized_pnl_cny": round(market_value_cny - cost_cny, 2),
            "warnings": state["warnings"],
        })

    unrealized_pnl_cny = total_value_cny - cost_basis_cny
    return {
        "date": snapshot_date.isoformat(),
        "total_value_cny": round(total_value_cny, 2),
        "cost_basis_cny": round(cost_basis_cny, 2),
        "unrealized_pnl_cny": round(unrealized_pnl_cny, 2),
        "realized_pnl_cny": round(realized_pnl_cny, 2),
        "net_pnl_cny": round(unrealized_pnl_cny + realized_pnl_cny, 2),
        "total_fees_cny": round(total_fees_cny, 2),
        "estimated_fees_cny": round(estimated_fees_cny, 2),
        "holdings": holdings,
    }


def _resample_weekly(rows: List[Dict[str, object]]) -> List[Dict[str, object]]:
    if not rows:
        return []
    latest_by_week = {}
    for row in rows:
        row_date = date.fromisoformat(str(row["date"]))
        week_key = row_date.isocalendar()[:2]
        latest_by_week[week_key] = row
    return list(latest_by_week.values())


def _default_fee_policy() -> Dict[str, object]:
    return {
        "version": "1.0",
        "enabled": False,
        "estimate_when_fee_zero": False,
        "rules": {
            "美股|USD": {"rate": 0.0003, "minimum": 1.0, "maximum": None},
            "US|USD": {"rate": 0.0003, "minimum": 1.0, "maximum": None},
            "港股|HKD": {"rate": 0.0003, "minimum": 15.0, "maximum": None},
            "HK|HKD": {"rate": 0.0003, "minimum": 15.0, "maximum": None},
            "A股|CNY": {"rate": 0.00025, "minimum": 5.0, "maximum": None},
            "CN_A|CNY": {"rate": 0.00025, "minimum": 5.0, "maximum": None},
        },
    }


def _load_fee_policy() -> Dict[str, object]:
    if not storage_mgr.fee_policy_path.exists():
        return _default_fee_policy()
    try:
        with open(storage_mgr.fee_policy_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _default_fee_policy()
        return data
    except (OSError, json.JSONDecodeError):
        return _default_fee_policy()


def _default_portfolio_groups() -> List[Dict[str, object]]:
    return [{
        "id": "default-pdd-btg",
        "name": "PDD + BTG",
        "members": [
            {"asset_code": "PDD", "target_pct": 50.0},
            {"asset_code": "BTG", "target_pct": 50.0},
        ],
    }]


def _load_portfolio_groups() -> List[Dict[str, object]]:
    if not storage_mgr.portfolio_groups_path.exists():
        return _default_portfolio_groups()
    try:
        data = json.loads(storage_mgr.portfolio_groups_path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return _default_portfolio_groups()
        groups = []
        for group in data:
            if not isinstance(group, dict):
                continue
            members = []
            for member in group.get("members", []):
                if not isinstance(member, dict):
                    continue
                code = str(member.get("asset_code", "")).strip().upper()
                if code:
                    members.append({"asset_code": code, "target_pct": _to_float(member.get("target_pct"))})
            groups.append({
                "id": str(group.get("id") or group.get("name") or str(uuid.uuid4())),
                "name": str(group.get("name") or "未命名组合"),
                "members": members,
            })
        return groups or _default_portfolio_groups()
    except (OSError, json.JSONDecodeError):
        return _default_portfolio_groups()


def _estimate_trade_fee(market: str, currency: str, gross_local: float) -> float:
    policy = _load_fee_policy()
    if not policy.get("enabled", True) or not policy.get("estimate_when_fee_zero", True):
        return 0.0

    rules = policy.get("rules", {})
    if not isinstance(rules, dict):
        return 0.0

    normalized_market = normalize_market(market).value
    rule = rules.get(f"{market}|{currency}") or rules.get(f"{normalized_market}|{currency}") or rules.get(f"*|{currency}") or rules.get("*")
    if not isinstance(rule, dict):
        return 0.0

    rate = _to_float(rule.get("rate"))
    minimum = _to_float(rule.get("minimum"))
    estimated = gross_local * rate
    if minimum > 0:
        estimated = max(estimated, minimum)
    maximum = rule.get("maximum")
    if maximum is not None:
        max_fee = _to_float(maximum)
        if max_fee > 0:
            estimated = min(estimated, max_fee)
    return round(estimated, 6)


def _capture_trade_state() -> Dict[str, Optional[str]]:
    return {
        "trades_csv": storage_mgr.trades_path.read_text(encoding="utf-8") if storage_mgr.trades_path.exists() else None,
        "valuations_csv": storage_mgr.valuations_path.read_text(encoding="utf-8") if storage_mgr.valuations_path.exists() else None,
    }


def _restore_trade_state(state: Dict[str, Optional[str]]) -> None:
    for key, path in [("trades_csv", storage_mgr.trades_path), ("valuations_csv", storage_mgr.valuations_path)]:
        content = state.get(key)
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(content, encoding="utf-8")


def _read_json_stack(path: Path) -> List[Dict[str, object]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _write_json_stack(path: Path, stack: List[Dict[str, object]]) -> None:
    path.write_text(json.dumps(stack[-TRADE_HISTORY_LIMIT:], ensure_ascii=False, indent=2), encoding="utf-8")


def _history_summary(entry: Dict[str, object]) -> Dict[str, object]:
    return {"id": entry.get("id"), "ts": entry.get("ts"), "action": entry.get("action")}


def _append_trade_action_log(event: str, entry: Dict[str, object]) -> None:
    line = {"event": event, "ts": datetime.now().isoformat(timespec="seconds"), "action": _history_summary(entry)}
    with open(storage_mgr.trade_action_log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def _record_trade_action(action: str, before_state: Dict[str, Optional[str]], after_state: Dict[str, Optional[str]]) -> None:
    if before_state == after_state:
        return
    entry = {
        "id": str(uuid.uuid4()),
        "ts": datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "before": before_state,
        "after": after_state,
    }
    undo_stack = _read_json_stack(storage_mgr.trade_undo_stack_path)
    undo_stack.append(entry)
    _write_json_stack(storage_mgr.trade_undo_stack_path, undo_stack)
    _write_json_stack(storage_mgr.trade_redo_stack_path, [])
    _append_trade_action_log("record", entry)


def _trade_columns() -> List[str]:
    return [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "notes"
    ]


def _upsert_asset_reset_trade(asset_row: Dict[str, object]) -> None:
    asset_code = str(asset_row.get("asset_code", "")).strip().upper()
    if not asset_code or not _is_stock_asset(asset_row):
        return
    quantity = _to_float(asset_row.get("quantity"))
    price = _to_float(asset_row.get("price"))
    gross_local = round(quantity * price, 6)
    reset_uid = f"asset-reset-{asset_code}"
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    if not df.empty:
        df = df[df["uid"].astype(str) != reset_uid]
    reset_row = {
        "uid": reset_uid,
        "date": str(asset_row.get("date") or date.today().isoformat()),
        "asset_code": asset_code,
        "asset_name": str(asset_row.get("asset_name", "")).strip(),
        "market": str(asset_row.get("market", "")).strip(),
        "currency": str(asset_row.get("currency", "CNY") or "CNY").upper(),
        "side": "RESET",
        "quantity": quantity,
        "price": price,
        "fee": 0.0,
        "tax": 0.0,
        "fee_source": "none",
        "fx_rate": 1.0,
        "gross_local": gross_local,
        "net_local": gross_local,
        "gross_cny": 0.0,
        "net_cny": 0.0,
        "notes": "position reset from asset editor",
    }
    df = pd.concat([df, pd.DataFrame([reset_row])], ignore_index=True)
    df.to_csv(storage_mgr.trades_path, index=False)


def _sync_assets_from_trade_positions(asset_codes: Optional[set] = None) -> None:
    trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    if trades_df.empty:
        return
    summaries = _build_trade_position_summary(trades_df)
    if asset_codes:
        normalized_codes = {str(code).upper() for code in asset_codes if str(code).strip()}
        summaries = [item for item in summaries if item["asset_code"] in normalized_codes]
    if not summaries:
        return

    valuations_df = storage_mgr._read_csv_safe(storage_mgr.valuations_path, [
        "uid", "date", "asset_code", "asset_name", "asset_type", "layer", "market", "currency", "quantity", "price", "fx_rate", "value_cny"
    ])
    latest_assets = {}
    if not valuations_df.empty and "asset_code" in valuations_df.columns:
        latest = valuations_df.sort_values("date").drop_duplicates(subset=["asset_code"], keep="last")
        latest_assets = {str(row["asset_code"]).upper(): row.to_dict() for _, row in latest.iterrows()}

    rows = []
    today = date.today().isoformat()
    for summary in summaries:
        existing = latest_assets.get(summary["asset_code"], {})
        currency = str(summary.get("currency", "") or existing.get("currency", "CNY") or "CNY").upper()
        market = str(summary.get("market", "") or existing.get("market", ""))
        quantity = _to_float(summary.get("position_qty"))
        price = _latest_asset_price(summary["asset_code"], market, currency, _to_float(existing.get("price")) or _to_float(summary.get("avg_cost_local")))
        fx_rate = _latest_asset_fx(currency, _to_float(existing.get("fx_rate")) or 1.0)
        rows.append({
            "uid": existing.get("uid") or f"trade-sync-{summary['asset_code']}",
            "date": today,
            "asset_code": summary["asset_code"],
            "asset_name": summary.get("asset_name", ""),
            "asset_type": existing.get("asset_type") or "单只股票 (Stock)",
            "layer": existing.get("layer") or "第三层",
            "market": market,
            "currency": currency,
            "quantity": quantity,
            "price": price,
            "fx_rate": fx_rate,
            "value_cny": round(quantity * price * fx_rate, 2),
        })
    if rows:
        storage_mgr._append_csv_safe(storage_mgr.valuations_path, pd.DataFrame(rows), unique_cols=["date", "asset_code"])


def _build_trade_position_summary(df: pd.DataFrame) -> List[Dict[str, object]]:
    if df.empty:
        return []

    work = df.copy()
    for col in ["quantity", "price", "fee", "tax", "fx_rate", "net_local", "net_cny"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0.0)
    work["asset_code"] = work["asset_code"].astype(str).str.upper()
    work["side"] = work["side"].astype(str).str.upper()
    work["_row_order"] = range(len(work))
    work = work.sort_values(["asset_code", "_row_order"], ascending=[True, True])

    summaries: List[Dict[str, object]] = []
    for asset_code, grp in work.groupby("asset_code"):
        quantity = 0.0
        cost_local = 0.0
        realized_local = 0.0
        warnings: List[str] = []

        last_row = grp.iloc[-1]
        for _, row in grp.iterrows():
            side = row["side"]
            q = float(row["quantity"])
            net_local = float(row.get("net_local", 0.0))

            if side == "BUY":
                quantity += q
                cost_local += net_local
                continue

            if side == "RESET":
                quantity = q
                cost_local = net_local
                continue

            if side != "SELL":
                warnings.append(f"Unknown side {side} ignored")
                continue

            if quantity <= 0:
                warnings.append(f"SELL without position on {row['date']}")
                continue

            sell_qty = min(q, quantity)
            if q > quantity:
                warnings.append(f"SELL qty {q:.4f} exceeds position {quantity:.4f} on {row['date']}")

            avg_local_before_sell = cost_local / quantity if quantity else 0.0
            realized_local += net_local - avg_local_before_sell * sell_qty

            cost_local -= avg_local_before_sell * sell_qty
            quantity -= sell_qty

            if abs(quantity) < 1e-10:
                quantity = 0.0
                cost_local = 0.0

        avg_cost_local = cost_local / quantity if quantity > 0 else 0.0

        summaries.append({
            "asset_code": asset_code,
            "asset_name": str(last_row.get("asset_name", "")),
            "market": str(last_row.get("market", "")),
            "currency": str(last_row.get("currency", "")),
            "position_qty": round(quantity, 8),
            "avg_cost_local": round(avg_cost_local, 6),
            "avg_cost_cny": 0.0,
            "position_cost_local": round(cost_local, 6),
            "position_cost_cny": 0.0,
            "realized_pnl_local": round(realized_local, 6),
            "realized_pnl_cny": 0.0,
            "trade_count": int(len(grp)),
            "warnings": warnings,
        })

    summaries.sort(key=lambda item: (item["market"], item["asset_code"]))
    return summaries


def _latest_asset_price(asset_code: str, market: str, currency: str, fallback_price: float) -> float:
    market_enum = normalize_market(market)
    if market_enum == Market.US:
        result = _fetch_asset_close(asset_code, market, currency, date.today())
        if result.get("ok"):
            return _to_float(result.get("price"))
        return fallback_price

    if market_enum in {Market.CN_A, Market.HK}:
        request = DataRequest(
            category=DataCategory.PRICE,
            symbol=asset_code,
            market=market_enum,
            asset_type=AssetType.EQUITY,
            currency=currency,
            as_of=date.today(),
            fields=("price",),
            params={"price_kind": "previous_close"},
        )
        allowed_sources = HK_CLOSE_PRICE_SOURCES if market_enum == Market.HK else CN_A_CLOSE_PRICE_SOURCES
        result = registry.fetch(request, allowed_provider_ids=allowed_sources)
        if result.ok:
            return _extract_price(result.data)

    return fallback_price


def _latest_asset_fx(currency: str, fallback_fx: float) -> float:
    if str(currency or "CNY").upper() == "CNY":
        return 1.0
    fx_result = _fetch_fx_rate(str(currency).upper(), "CNY")
    if fx_result["ok"]:
        return _to_float(fx_result["rate"])
    return fallback_fx

@app.post("/api/assets")
def add_or_update_asset(entry: AssetEntry):
    try:
        before_state = _capture_trade_state()
        # Use string format directly to prevent type mismatch in drop_duplicates
        dt_str = entry.record_date
        fx_rate = entry.fx_rate
        if entry.currency and entry.currency.upper() != "CNY":
            fx_result = _fetch_fx_rate(entry.currency, "CNY")
            if fx_result["ok"]:
                fx_rate = fx_result["rate"]
        value_cny = round(entry.quantity * entry.price * fx_rate, 2)
        
        sys_layer = entry.layer.split("：")[0]
        
        c_str = entry.asset_code.strip() if entry.asset_code else ""
        n_str = entry.asset_name.strip() if entry.asset_name else ""
        
        # If cash, auto generate
        if "现金" in entry.asset_type:
            if not c_str:
                c_str = f"CASH_{entry.currency}" if entry.currency else "CASH"
            if not n_str:
                n_str = f"{entry.currency}现金" if entry.currency else "现金"
                
        # Generate uid if none provided
        row_uid = entry.uid if entry.uid else str(uuid.uuid4())
                
        new_row = {
            "uid": row_uid,
            "date": dt_str,
            "asset_code": c_str,
            "asset_name": n_str,
            "asset_type": entry.asset_type,
            "layer": sys_layer,
            "market": entry.market,
            "currency": entry.currency,
            "quantity": entry.quantity,
            "price": entry.price,
            "fx_rate": fx_rate,
            "value_cny": value_cny
        }
        
        df = pd.DataFrame([new_row])
        # Force string type for date & uid in the append to ensure drop_duplicates works
        storage_mgr._append_csv_safe(storage_mgr.valuations_path, df, unique_cols=["uid"])
        if _is_stock_asset(new_row):
            _upsert_asset_reset_trade(new_row)
            _sync_assets_from_trade_positions({str(new_row["asset_code"]).upper()})
            _record_trade_action(f"asset reset {new_row['asset_code']}", before_state, _capture_trade_state())
        return {"status": "success", "message": f"成功保存 {c_str}", "data": new_row}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.delete("/api/assets/{uid}")
def delete_asset(uid: str):
    """Delete an asset for a specific date (or just remove it from the latest date)."""
    try:
        before_state = _capture_trade_state()
        if not storage_mgr.valuations_path.exists():
            return {"status": "success"}
        
        df = pd.read_csv(storage_mgr.valuations_path)
        # remove the row matching uid
        df = df[df['uid'] != uid]
        df.to_csv(storage_mgr.valuations_path, index=False)
        _record_trade_action(f"delete asset {uid}", before_state, _capture_trade_state())
        return {"status": "success", "message": f"Deleted"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/assets/fx")
def update_fx_rates(rates: FxRatesUpdate):
    """Bulk update FX rates for all assets."""
    try:
        if not storage_mgr.valuations_path.exists():
            return {"status": "success"}
            
        df = pd.read_csv(storage_mgr.valuations_path)
        if df.empty:
            return {"status": "success"}
            
        mask_usd = (df['currency'] == 'USD')
        mask_hkd = (df['currency'] == 'HKD')
        
        df.loc[mask_usd, 'fx_rate'] = rates.usd
        df.loc[mask_hkd, 'fx_rate'] = rates.hkd
        
        # update value_cny for changed rows
        mask_update = mask_usd | mask_hkd
        # Ensure quantity, price, fx_rate are numeric
        for col in ['quantity', 'price', 'fx_rate']:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)
            
        df.loc[mask_update, 'value_cny'] = round(df.loc[mask_update, 'quantity'] * df.loc[mask_update, 'price'] * df.loc[mask_update, 'fx_rate'], 2)
        
        df.to_csv(storage_mgr.valuations_path, index=False)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/assets/history")
def get_assets_history():
    if not storage_mgr.valuations_path.exists():
        return []
    _refresh_today_analysis_snapshot()
    df = pd.read_csv(storage_mgr.valuations_path)
    if df.empty:
        return []
    df = _normalize_history_layers(df)
    df = _mark_history_before_latest_reset(df)
    df = df.fillna("")
    return df.to_dict(orient="records")


def _refresh_today_analysis_snapshot() -> None:
    if not storage_mgr.valuations_path.exists():
        return

    _sync_assets_from_trade_positions()
    df = pd.read_csv(storage_mgr.valuations_path)
    if df.empty:
        return

    latest = df.sort_values("date", kind="mergesort").drop_duplicates(subset=["asset_code"], keep="last")
    today = date.today().isoformat()
    rows = []
    for _, row in latest.iterrows():
        item = row.to_dict()
        item["date"] = today
        if not str(item.get("uid", "") or "").strip():
            item["uid"] = str(uuid.uuid4())

        if _is_stock_asset(item):
            currency = str(item.get("currency", "CNY") or "CNY").upper()
            market = str(item.get("market", "") or "")
            quantity = _to_float(item.get("quantity"))
            price = _latest_asset_price(str(item.get("asset_code", "")), market, currency, _to_float(item.get("price")))
            fx_rate = _latest_asset_fx(currency, _to_float(item.get("fx_rate")) or 1.0)
            item["quantity"] = quantity
            item["price"] = price
            item["fx_rate"] = fx_rate
            item["value_cny"] = round(quantity * price * fx_rate, 2)

        rows.append(item)

    if rows:
        storage_mgr._append_csv_safe(storage_mgr.valuations_path, pd.DataFrame(rows), unique_cols=["date", "asset_code"])


def _mark_history_before_latest_reset(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or not storage_mgr.trades_path.exists():
        return df
    trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    if trades_df.empty or "side" not in trades_df.columns:
        return df

    resets = trades_df[trades_df["side"].astype(str).str.upper() == "RESET"].copy()
    if resets.empty:
        return df
    resets["date"] = pd.to_datetime(resets["date"], errors="coerce")
    resets = resets.dropna(subset=["date"])
    latest_reset_by_code = resets.groupby(resets["asset_code"].astype(str).str.upper())["date"].max().to_dict()
    if not latest_reset_by_code:
        return df

    work = df.copy()
    work["_date_for_filter"] = pd.to_datetime(work["date"], errors="coerce")
    work["before_latest_reset"] = False
    for _, row in work.iterrows():
        code = str(row.get("asset_code", "")).upper()
        reset_date = latest_reset_by_code.get(code)
        row_date = row.get("_date_for_filter")
        if reset_date is not None and not pd.isna(row_date) and _is_stock_asset(row.to_dict()) and row_date < reset_date:
            work.at[_, "before_latest_reset"] = True
    return work.drop(columns=["_date_for_filter"])


def _normalize_history_layers(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    work = df.copy()
    config_by_code = {asset.code.upper(): asset for asset in storage_mgr.load_config().assets}
    latest_by_code = {}
    if "asset_code" in work.columns:
        latest = work.sort_values("date", kind="mergesort").drop_duplicates(subset=["asset_code"], keep="last")
        latest_by_code = {str(row.get("asset_code", "")).upper(): row.to_dict() for _, row in latest.iterrows()}

    for idx, row in work.iterrows():
        code = str(row.get("asset_code", "")).upper()
        layer = str(row.get("layer", "") or "").strip()
        if not layer:
            config_asset = config_by_code.get(code)
            latest_row = latest_by_code.get(code, {})
            layer = (config_asset.layer if config_asset else "") or str(latest_row.get("layer", "") or "") or "未分层"
            work.at[idx, "layer"] = layer
        if not str(row.get("asset_name", "") or "").strip():
            config_asset = config_by_code.get(code)
            if config_asset:
                work.at[idx, "asset_name"] = config_asset.name
    return work

# Mount static files to serve index.html
static_dir = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

@app.get("/", response_class=HTMLResponse)
def get_index():
    with open(static_dir / "index.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/returns", response_class=HTMLResponse)
def get_returns():
    with open(static_dir / "returns.html", "r", encoding="utf-8") as f:
        return f.read()

