from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
from pathlib import Path
import math
import time
import json
import shutil
import threading
import os

from config import ONEDRIVE_DIR, REPORT_PATH, RUNTIME_SETTINGS_PATH, load_runtime_settings, save_runtime_settings
from domain.analyzer import AssetAnalyzer
from storage.historical_prices import HistoricalPriceStore
from storage.manager import StorageManager
from agents.app.api import configure_agent_api, router as agent_router
from providers.bootstrap import register_standard_providers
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
TRADE_HISTORY_LIMIT = 20
DATA_MODE_OPTIONS = {"live", "debug"}
_provider_cache: Dict[tuple, tuple] = {}

# Setup references (injected later)
storage_mgr: StorageManager = None
asset_analyzer: AssetAnalyzer = None
_live_storage_mgr: Optional[StorageManager] = None
_debug_storage_mgr: Optional[StorageManager] = None
_active_data_mode = "live"
_historical_price_store: Optional[HistoricalPriceStore] = None
_historical_build_thread: Optional[threading.Thread] = None
_historical_build_lock = threading.Lock()


def _runtime_mode_state_path(live_base_dir: Path) -> Path:
    return Path(live_base_dir) / "runtime_mode.json"


def _load_persisted_runtime_mode(live_base_dir: Path) -> str:
    state_path = _runtime_mode_state_path(live_base_dir)
    if not state_path.exists():
        return "live"
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "live"
    mode = str(payload.get("mode") or "live").strip().lower() if isinstance(payload, dict) else "live"
    return mode if mode in DATA_MODE_OPTIONS else "live"


def _persist_runtime_mode(live_base_dir: Path, mode: str) -> None:
    normalized_mode = str(mode or "live").strip().lower()
    if normalized_mode not in DATA_MODE_OPTIONS:
        normalized_mode = "live"
    state_path = _runtime_mode_state_path(live_base_dir)
    state_path.write_text(
        json.dumps({"mode": normalized_mode, "updated_at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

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
    note: Optional[str] = ""

class PortfolioGroupMember(BaseModel):
    asset_code: str
    target_pct: float = 0.0

class PortfolioGroup(BaseModel):
    id: Optional[str] = None
    name: str
    members: List[PortfolioGroupMember]


class AssetVisibilityUpdate(BaseModel):
    visibility: str
    reason: Optional[str] = ""


class RebalancePreviewRequest(BaseModel):
    group_id: str
    rebalance_date: Optional[str] = None
    cash_delta: float = 0.0
    reason: Optional[str] = ""
    note: Optional[str] = ""
    order_overrides: List[Dict[str, object]] = []


class RebalanceSaveRequest(RebalancePreviewRequest):
    rebalance_id: Optional[str] = None
    status: Optional[str] = "PLANNED"


class RebalanceExecuteRequest(BaseModel):
    trade_date: Optional[str] = None
    note: Optional[str] = ""


class CapitalRotationEntry(BaseModel):
    rotation_id: Optional[str] = None
    date: str
    name: str
    source_asset_codes: List[str] = []
    target_asset_codes: List[str] = []
    sell_trade_uids: List[str] = []
    buy_trade_uids: List[str] = []
    status: Optional[str] = "ACTIVE"
    notes: Optional[str] = ""


class RuntimeModeUpdate(BaseModel):
    mode: str
    clone_live: bool = True
    reset_debug: bool = False


class RuntimeStorageUpdate(BaseModel):
    live_base_dir: str
    clone_current: bool = True


def _data_file_paths(manager: StorageManager) -> List[Path]:
    return [
        manager.config_path,
        manager.snapshots_path,
        manager.valuations_path,
        manager.trades_path,
        manager.fee_policy_path,
        manager.historical_prices_path,
        manager.historical_fx_path,
        manager.cashflows_path,
        manager.cached_prices_path,
        manager.provider_cache_path,
        manager.provider_prices_us_path,
        manager.provider_financial_metrics_us_path,
        manager.provider_line_items_us_path,
        manager.provider_company_facts_us_path,
        manager.agent_runs_path,
        manager.portfolio_groups_path,
        manager.asset_visibility_path,
        manager.rebalance_events_path,
        manager.rebalance_orders_path,
        manager.capital_rotations_path,
        manager.trade_undo_stack_path,
        manager.trade_redo_stack_path,
        manager.trade_action_log_path,
    ]


def _default_debug_base_dir(live_base_dir: Path) -> Path:
    return live_base_dir.parent / f"{live_base_dir.name}_debug"


def _normalize_data_dir(path_value: str | Path) -> Path:
    path_text = str(path_value or "").strip().strip('"').strip("'")
    if not path_text:
        raise HTTPException(status_code=400, detail="data directory cannot be empty")
    return Path(path_text).expanduser().resolve()


def _sync_provider_registry(cache_path: Path) -> None:
    registry._price_providers.clear()
    registry._fx_providers.clear()
    registry._pos_providers.clear()
    registry._providers.clear()
    register_standard_providers(REPORT_PATH, cache_path, target_registry=registry)


def _sync_provider_historical_store() -> None:
    global _historical_price_store
    if storage_mgr is not None:
        _historical_price_store = HistoricalPriceStore(storage_mgr.historical_prices_path)
        registry.use_historical_price_store(_historical_price_store)


def configure_runtime_storage(live_base_dir: str | Path, debug_base_dir: Optional[str | Path] = None) -> None:
    global storage_mgr, asset_analyzer, _live_storage_mgr, _debug_storage_mgr, _active_data_mode

    live_path = _normalize_data_dir(live_base_dir)
    debug_path = _normalize_data_dir(debug_base_dir) if debug_base_dir else _default_debug_base_dir(live_path)
    _live_storage_mgr = StorageManager(live_path)
    _debug_storage_mgr = StorageManager(debug_path)
    initial_mode = _load_persisted_runtime_mode(live_path)
    storage_mgr = _debug_storage_mgr if initial_mode == "debug" else _live_storage_mgr
    asset_analyzer = AssetAnalyzer(storage_mgr)
    _active_data_mode = initial_mode
    _provider_cache.clear()
    _sync_provider_registry(storage_mgr.cached_prices_path)
    _sync_provider_historical_store()


def _ensure_runtime_storage_state() -> None:
    global storage_mgr, asset_analyzer, _live_storage_mgr, _debug_storage_mgr, _active_data_mode

    if storage_mgr is None:
        configure_runtime_storage(ONEDRIVE_DIR)
        return

    if _live_storage_mgr is None:
        live_path = Path(getattr(storage_mgr, "base_dir", ONEDRIVE_DIR))
        _live_storage_mgr = storage_mgr
        _debug_storage_mgr = StorageManager(_default_debug_base_dir(live_path))
        _active_data_mode = "live"
        if asset_analyzer is None:
            asset_analyzer = AssetAnalyzer(storage_mgr)


def _debug_has_seed_data() -> bool:
    _ensure_runtime_storage_state()
    return any(path.exists() for path in _data_file_paths(_debug_storage_mgr))


def _clone_live_data_to_debug() -> None:
    _ensure_runtime_storage_state()
    _debug_storage_mgr.base_dir.mkdir(parents=True, exist_ok=True)
    for source_path, target_path in zip(_data_file_paths(_live_storage_mgr), _data_file_paths(_debug_storage_mgr)):
        if source_path.exists():
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target_path)
        else:
            target_path.unlink(missing_ok=True)


def _set_active_data_mode(mode: str) -> None:
    global storage_mgr, asset_analyzer, _active_data_mode

    _ensure_runtime_storage_state()
    normalized_mode = str(mode or "live").strip().lower()
    if normalized_mode not in DATA_MODE_OPTIONS:
        raise HTTPException(status_code=400, detail="mode must be live or debug")

    storage_mgr = _debug_storage_mgr if normalized_mode == "debug" else _live_storage_mgr
    asset_analyzer = AssetAnalyzer(storage_mgr)
    _active_data_mode = normalized_mode
    _persist_runtime_mode(_live_storage_mgr.base_dir, normalized_mode)
    _provider_cache.clear()
    _sync_provider_registry(storage_mgr.cached_prices_path)
    _sync_provider_historical_store()


def _runtime_mode_payload() -> Dict[str, object]:
    _ensure_runtime_storage_state()
    settings = load_runtime_settings()
    return {
        "mode": _active_data_mode,
        "live_base_dir": str(_live_storage_mgr.base_dir),
        "debug_base_dir": str(_debug_storage_mgr.base_dir),
        "debug_has_seed_data": _debug_has_seed_data(),
        "persisted_data_dir": str(settings.get("data_dir") or ""),
        "settings_path": str(RUNTIME_SETTINGS_PATH),
        "env_data_dir": os.getenv("ONEDRIVE_DIR", ""),
    }


def _switch_live_storage_dir(new_live_dir: Path, clone_current: bool) -> None:
    _ensure_runtime_storage_state()
    old_live_mgr = _live_storage_mgr
    new_live_dir.mkdir(parents=True, exist_ok=True)
    if clone_current and old_live_mgr is not None and old_live_mgr.base_dir.resolve() != new_live_dir.resolve():
        new_live_mgr = StorageManager(new_live_dir)
        for source_path, target_path in zip(_data_file_paths(old_live_mgr), _data_file_paths(new_live_mgr)):
            if source_path.exists():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_path, target_path)
    settings = load_runtime_settings()
    settings["data_dir"] = str(new_live_dir)
    settings["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_runtime_settings(settings)
    configure_runtime_storage(new_live_dir)


@app.get("/api/runtime-mode")
def get_runtime_mode():
    return {"status": "success", "data": _runtime_mode_payload()}


@app.post("/api/runtime-mode")
def update_runtime_mode(payload: RuntimeModeUpdate):
    _ensure_runtime_storage_state()
    normalized_mode = str(payload.mode or "live").strip().lower()
    if normalized_mode not in DATA_MODE_OPTIONS:
        raise HTTPException(status_code=400, detail="mode must be live or debug")

    if payload.reset_debug or (normalized_mode == "debug" and payload.clone_live and not _debug_has_seed_data()):
        _clone_live_data_to_debug()
    _set_active_data_mode(normalized_mode)
    return {"status": "success", "data": _runtime_mode_payload()}


@app.post("/api/runtime-storage")
def update_runtime_storage(payload: RuntimeStorageUpdate):
    new_live_dir = _normalize_data_dir(payload.live_base_dir)
    _switch_live_storage_dir(new_live_dir, payload.clone_current)
    return {"status": "success", "data": _runtime_mode_payload()}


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
    for path in [storage_mgr.cached_prices_path, storage_mgr.historical_fx_path, storage_mgr.provider_cache_path]:
        if path.exists():
            path.unlink()
            deleted.append(path.name)
    return {"status": "success", "deleted": deleted, "memory_cache_cleared": True, "historical_prices_preserved": True}


@app.get("/api/trades")
def get_trades(asset_code: Optional[str] = None):
    default_columns = [
        "uid", "date", "asset_code", "asset_name", "market", "currency", "side", "quantity", "price",
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "source_type", "source_id", "notes"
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
            "source_type": "manual_trade",
            "source_id": "",
            "notes": _trade_note_text(entry),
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
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "source_type", "source_id", "notes"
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
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "source_type", "source_id", "notes"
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
            "source_type": "bootstrap",
            "source_id": "",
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
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "source_type", "source_id", "notes"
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


@app.get("/api/capital-rotations")
def get_capital_rotations():
    return _build_capital_rotation_performance()


@app.post("/api/capital-rotations")
def save_capital_rotation(entry: CapitalRotationEntry):
    try:
        row = _normalize_capital_rotation_entry(entry)
        df = _read_capital_rotations_df()
        if not df.empty:
            df = df[df["rotation_id"].astype(str) != row["rotation_id"]]
        df = pd.concat([df, pd.DataFrame([row], columns=_capital_rotation_columns())], ignore_index=True)
        storage_mgr._append_csv_safe(storage_mgr.capital_rotations_path, df, unique_cols=["rotation_id"])
        return {"status": "success", "data": _build_capital_rotation_performance(row["rotation_id"])}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/capital-rotations/{rotation_id}")
def delete_capital_rotation(rotation_id: str):
    try:
        df = _read_capital_rotations_df()
        if df.empty:
            return {"status": "success", "deleted": rotation_id}
        df = df[df["rotation_id"].astype(str) != str(rotation_id)]
        storage_mgr._backup()
        if df.empty:
            storage_mgr.capital_rotations_path.unlink(missing_ok=True)
        else:
            df.to_csv(storage_mgr.capital_rotations_path, index=False)
        return {"status": "success", "deleted": rotation_id}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/fx/latest")
def get_latest_fx_rates():
    pairs = [("USD", "CNY"), ("CNY", "USD"), ("HKD", "CNY"), ("CNY", "HKD")]
    return {f"{base}_{quote}": _fetch_fx_rate(base, quote) for base, quote in pairs}

@app.get("/api/assets")
def get_assets(include_hidden: bool = False):
    if not storage_mgr.valuations_path.exists():
        return []
    df = pd.read_csv(storage_mgr.valuations_path)
    if df.empty:
        return []
        
    # Keep only the latest entry for each asset_code 
    # to avoid older rows overwriting or disappearing when dates differ
    df = df.sort_values('date', kind='mergesort').drop_duplicates(subset=['asset_code'], keep='last')
    df = _attach_asset_visibility(df)
    if not include_hidden:
        df = _filter_hidden_assets_df(df)
    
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
    df = _filter_hidden_assets_df(df)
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
        fx_debug_status = "录入汇率"
        fx_debug_detail = "未发起 FX provider 查询"

        currency = str(asset.get("currency", "CNY") or "CNY").upper()
        if currency != "CNY":
            fx_result = fx_results.get(currency) or {"ok": False, "error": f"FX unavailable for {currency}/CNY", "source": "registry"}
            if fx_result["ok"]:
                fx_rate = _to_float(fx_result["rate"])
                fx_source = fx_result["source"]
                asset["fx_as_of"] = fx_result.get("date", "")
                if fx_result.get("stale"):
                    fx_debug_status = "历史 FX 回退"
                    fx_debug_detail = str((fx_result.get("raw") or {}).get("fallback_reason") or "provider 不可用，改用最近已保存 FX")
                else:
                    fx_as_of = str(asset.get("fx_as_of") or date.today().isoformat())
                    fx_debug_status = "当日 FX" if fx_as_of == date.today().isoformat() else "最近收盘 FX"
                    fx_debug_detail = f"{fx_source} {fx_as_of}"
            else:
                fx_rate = recorded_fx_rate or 1.0
                fx_source = "recorded_close"
                fx_error = f"{fx_result['error']} (fallback to recorded fx)"
                fx_debug_status = "录入汇率回退"
                fx_debug_detail = fx_error
        else:
            fx_debug_status = "本币无需 FX"
            fx_debug_detail = "CNY 资产直接使用 1.0"

        if market in {Market.US, Market.CN_A, Market.HK} and symbol:
            result = price_results.get(symbol)
            if result and result.ok:
                fetched_price = _extract_price(result.data)
                price_kind = result.raw.get("price_kind", "previous_close") if isinstance(result.raw, dict) else "previous_close"
                if fetched_price > 0:
                    current_price = fetched_price
                    source = _price_source_label(result.source, price_kind)
                    asset["price_as_of"] = result.raw.get("date", "") if isinstance(result.raw, dict) else ""
                    asset["price_kind"] = price_kind
                    asset["live_requested"] = live
                else:
                    source = "recorded_close"
                    error = "provider returned empty price, fallback to recorded close"
            elif result:
                error = result.error or "provider price unavailable"

        if cost_source == "asset_entry":
            cost_price_local = recorded_price
        cost_value_local = round(quantity * cost_price_local, 2)
        cost_price_cny = cost_price_local * fx_rate
        cost_value_cny = round(quantity * cost_price_local * fx_rate, 2)

        current_value_local = round(quantity * current_price, 2)
        current_value_cny = round(quantity * current_price * fx_rate, 2)
        gain_local = round(current_value_local - cost_value_local, 2)
        gain_cny = round(current_value_cny - cost_value_cny, 2)
        gain_pct = round((current_value_cny / cost_value_cny - 1) * 100, 2) if cost_value_cny else 0

        rows.append({
            **asset,
            "current_price": current_price,
            "cost_price_local": round(cost_price_local, 6),
            "cost_value_local": cost_value_local,
            "cost_price_cny": round(cost_price_cny, 6),
            "cost_source": cost_source,
            "fx_rate": fx_rate,
            "recorded_fx_rate": recorded_fx_rate,
            "fx_source": fx_source,
            "fx_error": fx_error,
            "fx_debug_status": fx_debug_status,
            "fx_debug_detail": fx_debug_detail,
            "current_value_local": current_value_local,
            "current_value_cny": current_value_cny,
            "gain_local": gain_local,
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
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "source_type", "source_id", "notes"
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


def _historical_price_progress_payload() -> Dict[str, object]:
    _ensure_runtime_storage_state()
    store = _historical_price_store or HistoricalPriceStore(storage_mgr.historical_prices_path)
    path = storage_mgr.historical_prices_path
    rows = 0
    if path.exists():
        try:
            rows = max(sum(1 for _ in path.open("r", encoding="utf-8-sig")) - 1, 0)
        except OSError:
            rows = 0
    running = _historical_build_thread is not None and _historical_build_thread.is_alive()
    return {
        **store.progress.to_dict(),
        "running": running,
        "exists": path.exists(),
        "rows": rows,
        "path": str(path),
        "mode": _active_data_mode,
    }


def _historical_price_assets() -> List[Dict[str, object]]:
    default_columns = ["date", "asset_code", "asset_name", "market", "currency", "asset_type", "quantity", "price", "fx_rate"]
    df = storage_mgr._read_csv_safe(storage_mgr.valuations_path, default_columns)
    if df.empty:
        return []
    if "date" in df.columns:
        df = df.sort_values("date", kind="mergesort")
    df = df.drop_duplicates(subset=["asset_code"], keep="last").fillna("")
    return [row for row in df.to_dict(orient="records") if _is_stock_asset(row)]


def _build_historical_prices_for_manager(manager: StorageManager) -> None:
    global storage_mgr, _historical_price_store

    store = HistoricalPriceStore(manager.historical_prices_path)
    _historical_price_store = store
    registry.use_historical_price_store(store)
    previous_storage = storage_mgr
    storage_mgr = manager
    try:
        assets = _historical_price_assets()
        store.start_progress(len(assets))
        for asset in assets:
            symbol = str(asset.get("asset_code", "")).strip().upper()
            market = normalize_market(str(asset.get("market", "")))
            currency = str(asset.get("currency", "") or "").strip().upper() or None
            if not symbol or market not in {Market.US, Market.CN_A, Market.HK}:
                store.advance_progress(symbol=symbol, market=market.value if isinstance(market, Market) else str(market), failed=True)
                continue
            result = registry.get_latest_price(
                symbol,
                market=market,
                asset_type=AssetType.EQUITY,
                as_of=date.today(),
                mode="close",
                allow_stale_days=30,
                currency_hint=currency,
            )
            if result.ok:
                store.upsert_result(symbol, market, date.today(), "close", result)
            store.advance_progress(symbol=symbol, market=market.value, failed=not result.ok)
    finally:
        storage_mgr = previous_storage
        if storage_mgr is manager:
            _historical_price_store = store


@app.get("/api/provider/historical-progress")
def get_provider_historical_progress():
    return {"status": "success", "data": _historical_price_progress_payload()}


@app.post("/api/provider/historical-build")
def start_provider_historical_build():
    global _historical_build_thread

    _ensure_runtime_storage_state()
    with _historical_build_lock:
        if _historical_build_thread is not None and _historical_build_thread.is_alive():
            return {"status": "success", "data": _historical_price_progress_payload(), "message": "historical build already running"}
        manager = storage_mgr
        _historical_build_thread = threading.Thread(target=_build_historical_prices_for_manager, args=(manager,), daemon=True)
        _historical_build_thread.start()
    return {"status": "success", "data": _historical_price_progress_payload()}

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


def _extract_rate(data):
    if isinstance(data, dict):
        return _to_float(data.get("rate"))
    return _to_float(data)


def _price_source_label(provider_id: object, price_kind: object) -> str:
    provider = str(provider_id or "manual").strip()
    kind = str(price_kind or "previous_close").strip().lower()
    if kind == "live":
        return f"{provider} 实时价格"
    return f"{provider} 最近收盘"

def _historical_fx_columns() -> List[str]:
    return ["date", "currency", "target_currency", "close", "source", "error"]


def _read_historical_fx_df() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.historical_fx_path, _historical_fx_columns())
    for col in _historical_fx_columns():
        if col not in df.columns:
            df[col] = ""
    if not df.empty:
        df["currency"] = df["currency"].astype(str).str.upper()
        df["target_currency"] = df["target_currency"].astype(str).str.upper()
        df["date"] = df["date"].astype(str)
    return df[_historical_fx_columns()]


def _latest_saved_fx_row(currency: str, target_currency: str, as_of: date) -> Optional[Dict[str, object]]:
    df = _read_historical_fx_df()
    if df.empty:
        return None
    matches = df[
        (df["currency"].astype(str).str.upper() == str(currency or "").upper())
        & (df["target_currency"].astype(str).str.upper() == str(target_currency or "").upper())
        & (df["date"].astype(str) <= as_of.isoformat())
    ]
    if matches.empty:
        return None
    matches = matches.sort_values("date", kind="mergesort")
    return matches.iloc[-1].to_dict()


def _saved_fx_result(currency: str, target_currency: str, as_of: date) -> Optional[Dict[str, object]]:
    row = _latest_saved_fx_row(currency, target_currency, as_of)
    if not row:
        return None
    close = _to_float(row.get("close"))
    if close <= 0:
        return None
    row_date = str(row.get("date") or "")
    exact_match = row_date == as_of.isoformat()
    return {
        "ok": True,
        "rate": close,
        "source": str(row.get("source") or "historical_fx"),
        "date": row_date,
        "raw": {"date": row_date, "from": "historical_fx", "exact_match": exact_match},
        "stale": not exact_match,
    }


def _save_historical_fx(currency: str, target_currency: str, as_of: date, rate: float, source: str, error: str = "") -> None:
    row = {
        "date": as_of.isoformat(),
        "currency": str(currency or "").upper(),
        "target_currency": str(target_currency or "").upper(),
        "close": round(_to_float(rate), 8),
        "source": str(source or "historical_fx"),
        "error": str(error or ""),
    }
    storage_mgr._append_csv_safe(storage_mgr.historical_fx_path, pd.DataFrame([row]), unique_cols=["date", "currency", "target_currency"])


def _fetch_fx_rate(currency: str, target_currency: str, as_of: Optional[date] = None):
    requested_date = as_of or date.today()
    source_currency = str(currency or "").strip().upper()
    dest_currency = str(target_currency or "").strip().upper()
    if not source_currency or not dest_currency:
        return {"ok": False, "rate": None, "source": "registry", "date": "", "error": "currency and target_currency are required"}
    if source_currency == dest_currency:
        return {"ok": True, "rate": 1.0, "source": "identity", "date": requested_date.isoformat(), "raw": {"date": requested_date.isoformat()}}

    saved_result = _saved_fx_result(source_currency, dest_currency, requested_date)
    if saved_result is not None and str(saved_result.get("date") or "") == requested_date.isoformat():
        return saved_result

    request = DataRequest(
        category=DataCategory.FX,
        market=Market.GLOBAL,
        asset_type=AssetType.FX,
        currency=source_currency,
        target_currency=dest_currency,
        as_of=requested_date,
        fields=("rate",),
        params={"rate_kind": "previous_close"},
    )
    cache_key = _provider_cache_key(request, FX_CLOSE_SOURCES)
    cached_result = _get_provider_cache(cache_key, 86400)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=FX_CLOSE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if result.ok:
        rate_value = _extract_rate(result.data)
        if rate_value > 0:
            _save_historical_fx(source_currency, dest_currency, requested_date, rate_value, result.source)
            return {
                "ok": True,
                "rate": rate_value,
                "source": result.source,
                "date": result.raw.get("date", "") if isinstance(result.raw, dict) else "",
                "raw": result.raw,
            }

    fallback_saved = saved_result or _saved_fx_result(source_currency, dest_currency, requested_date)
    if fallback_saved is not None:
        fallback_saved["raw"] = {**(fallback_saved.get("raw") or {}), "fallback_reason": (result.error if result and not result.ok else "provider returned empty FX rate")}
        return fallback_saved
    return {"ok": False, "rate": None, "source": getattr(result, "source", "registry"), "date": "", "error": (result.error if result else "provider FX unavailable") or "provider FX unavailable"}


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


def _provider_cache_params(cache_key: tuple) -> Dict[str, object]:
    params = cache_key[8] if len(cache_key) > 8 else ()
    return {str(key): value for key, value in params}


def _provider_cache_data_type(cache_key: tuple) -> str:
    params = _provider_cache_params(cache_key)
    return str(params.get("price_kind") or params.get("rate_kind") or str(cache_key[0]).lower()).strip().lower()


def _should_cache_provider_result(cache_key: tuple) -> bool:
    return _provider_cache_data_type(cache_key) != "live"


def _provider_cache_request_key(cache_key: tuple) -> str:
    return json.dumps(cache_key, ensure_ascii=False, default=str)


def _provider_cache_columns() -> List[str]:
    return [
        "cache_id",
        "request_seq",
        "data_type",
        "symbol",
        "market",
        "provider_id",
        "request_key",
        "request_params_json",
        "response_json",
        "raw_json",
        "warnings_json",
        "ok",
        "error",
        "requested_at",
        "as_of",
        "note",
    ]


def _json_dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: object, default: object):
    if value is None:
        return default
    try:
        if pd.isna(value):
            return default
    except (TypeError, ValueError):
        pass
    if value == "":
        return default
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def _read_provider_cache_df() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.provider_cache_path, _provider_cache_columns())
    for col in _provider_cache_columns():
        if col not in df.columns:
            df[col] = ""
    return df[_provider_cache_columns()]


def _provider_result_from_cache_row(row: Dict[str, object]) -> ProviderResult:
    as_of = None
    as_of_str = str(row.get("as_of") or "").strip()
    if as_of_str:
        try:
            as_of = date.fromisoformat(as_of_str)
        except ValueError:
            as_of = None

    ok = str(row.get("ok", "")).strip().lower() in {"1", "true", "yes"}
    if ok:
        return ProviderResult.success(
            str(row.get("provider_id") or "registry"),
            _json_loads(row.get("response_json"), None),
            as_of=as_of,
            raw=_json_loads(row.get("raw_json"), None),
            warnings=_json_loads(row.get("warnings_json"), []),
        )
    return ProviderResult.failure(
        str(row.get("provider_id") or "registry"),
        str(row.get("error") or "provider error"),
        warnings=_json_loads(row.get("warnings_json"), []),
    )


def _read_provider_cache_file(cache_key: tuple, ttl_seconds: int) -> Optional[ProviderResult]:
    df = _read_provider_cache_df()
    if df.empty:
        return None
    request_key = _provider_cache_request_key(cache_key)
    matches = df[df["request_key"].astype(str) == request_key]
    if matches.empty:
        return None
    matches = matches.sort_values("request_seq", kind="mergesort")
    for _, match in matches.iloc[::-1].iterrows():
        row = match.to_dict()
        if str(row.get("ok", "")).strip().lower() not in {"1", "true", "yes"}:
            continue
        requested_at = str(row.get("requested_at") or "").strip()
        if requested_at:
            try:
                fetched_at = datetime.fromisoformat(requested_at)
                if (datetime.now() - fetched_at).total_seconds() > ttl_seconds:
                    continue
            except ValueError:
                continue
        return _provider_result_from_cache_row(row)
    return None


def _append_provider_cache_file(cache_key: tuple, result: ProviderResult) -> None:
    existing = _read_provider_cache_df()
    next_seq = 1 if existing.empty else int(pd.to_numeric(existing["request_seq"], errors="coerce").fillna(0).max()) + 1
    row = {
        "cache_id": str(uuid.uuid4()),
        "request_seq": next_seq,
        "data_type": _provider_cache_data_type(cache_key),
        "symbol": str(cache_key[1] or ""),
        "market": str(cache_key[2] or ""),
        "provider_id": result.source,
        "request_key": _provider_cache_request_key(cache_key),
        "request_params_json": _json_dumps(_provider_cache_params(cache_key)),
        "response_json": _json_dumps(result.data),
        "raw_json": _json_dumps(result.raw),
        "warnings_json": _json_dumps(result.warnings),
        "ok": result.ok,
        "error": result.error or "",
        "requested_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": result.as_of.isoformat() if result.as_of else "",
        "note": "",
    }
    df_new = pd.DataFrame([row], columns=_provider_cache_columns())
    if storage_mgr.provider_cache_path.exists():
        df_new.to_csv(storage_mgr.provider_cache_path, mode="a", header=False, index=False)
    else:
        df_new.to_csv(storage_mgr.provider_cache_path, index=False)

def _get_provider_cache(cache_key: tuple, ttl_seconds: int = PROVIDER_CACHE_TTL_SECONDS):
    if not _should_cache_provider_result(cache_key):
        return None
    cached = _provider_cache.get(cache_key)
    if not cached:
        disk_cached = _read_provider_cache_file(cache_key, ttl_seconds)
        if disk_cached is not None:
            _provider_cache[cache_key] = (time.time(), disk_cached)
        return disk_cached
    fetched_at, result = cached
    if time.time() - fetched_at > ttl_seconds:
        _provider_cache.pop(cache_key, None)
        return _read_provider_cache_file(cache_key, ttl_seconds)
    return result

def _set_provider_cache(cache_key: tuple, result) -> None:
    if not _should_cache_provider_result(cache_key):
        return
    if not getattr(result, "ok", False):
        return
    _provider_cache[cache_key] = (time.time(), result)
    _append_provider_cache_file(cache_key, result)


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


def _parse_iso_date_param(value: str, field_name: str) -> date:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError as error:
        raise HTTPException(status_code=400, detail=f"{field_name} must be YYYY-MM-DD") from error


def _normalize_saved_price_bar_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ticker": str(row.get("symbol") or "").upper(),
        "open": _to_float(row.get("open")),
        "close": _to_float(row.get("close")),
        "high": _to_float(row.get("high")),
        "low": _to_float(row.get("low")),
        "volume": int(_to_float(row.get("volume"))),
        "time": str(row.get("date") or ""),
        "provider_id": str(row.get("provider_id") or "storage"),
        "market": str(row.get("market") or "US"),
        "period_type": str(row.get("period_type") or "daily"),
    }


def _saved_provider_price_bars(symbol: str, start_date: date, end_date: date) -> List[Dict[str, Any]]:
    df = storage_mgr.load_provider_prices_us(symbol)
    if df.empty:
        return []
    work = df.copy()
    work["date"] = work["date"].astype(str)
    matches = work[(work["date"] >= start_date.isoformat()) & (work["date"] <= end_date.isoformat())].sort_values("date", kind="mergesort")
    if matches.empty:
        return []
    return [_normalize_saved_price_bar_row(row) for row in matches.to_dict(orient="records")]


def _has_saved_price_bar_coverage(rows: List[Dict[str, Any]], start_date: date, end_date: date) -> bool:
    if not rows:
        return False
    dates = sorted(str(row.get("time") or "") for row in rows if row.get("time"))
    if not dates:
        return False
    return dates[0] <= start_date.isoformat() and dates[-1] >= end_date.isoformat()


def _persist_provider_price_bars(symbol: str, rows: List[Dict[str, Any]], provider_id: str) -> None:
    storage_mgr.save_provider_prices_us([
        {
            "symbol": symbol,
            "ticker": symbol,
            "date": row.get("time") or row.get("date"),
            "time": row.get("time") or row.get("date"),
            "open": row.get("open"),
            "high": row.get("high"),
            "low": row.get("low"),
            "close": row.get("close"),
            "volume": row.get("volume"),
            "provider_id": provider_id,
            "market": "US",
            "period_type": "daily",
        }
        for row in rows
    ])


def _fetch_provider_price_bars(symbol: str, start_date: date, end_date: date) -> Dict[str, Any]:
    saved_rows = _saved_provider_price_bars(symbol, start_date, end_date)
    if _has_saved_price_bar_coverage(saved_rows, start_date, end_date):
        return {"rows": saved_rows, "source": "local", "saved": True}

    request = DataRequest(
        category=DataCategory.PRICE_BARS,
        symbol=symbol,
        market=Market.US,
        asset_type=AssetType.EQUITY,
        currency="USD",
        as_of=end_date,
        params={"start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
    )
    cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
    cached_result = _get_provider_cache(cache_key, 86400)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=US_CLOSE_PRICE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if not result.ok:
        if saved_rows:
            return {"rows": saved_rows, "source": "local-stale", "saved": True, "warning": result.error or "provider price bars unavailable"}
        raise HTTPException(status_code=400, detail=result.error or "provider price bars unavailable")

    rows = list(result.data or []) if isinstance(result.data, list) else []
    if rows:
        _persist_provider_price_bars(symbol, rows, result.source)
    refreshed_rows = _saved_provider_price_bars(symbol, start_date, end_date)
    return {"rows": refreshed_rows or rows, "source": result.source, "saved": True}


def _saved_provider_financial_metrics(symbol: str, end_date: date, period: str, limit: int) -> List[Dict[str, Any]]:
    rows = storage_mgr.load_provider_financial_metrics_us(symbol=symbol, period=period)
    filtered = [row for row in rows if str(row.get("report_period") or "") <= end_date.isoformat()]
    filtered.sort(key=lambda row: str(row.get("report_period") or ""), reverse=True)
    return filtered[: max(int(limit or 1), 1)]


def _fetch_provider_financial_metrics(symbol: str, end_date: date, period: str, limit: int) -> Dict[str, Any]:
    normalized_period = str(period or "annual").strip().lower()
    normalized_limit = max(int(limit or 1), 1)
    saved_rows = _saved_provider_financial_metrics(symbol, end_date, normalized_period, normalized_limit)
    if len(saved_rows) >= normalized_limit:
        return {"rows": saved_rows, "source": "local", "saved": True}

    request = DataRequest(
        category=DataCategory.FINANCIAL_METRICS,
        symbol=symbol,
        market=Market.US,
        asset_type=AssetType.EQUITY,
        currency="USD",
        as_of=end_date,
        period=normalized_period,
        limit=normalized_limit,
    )
    cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
    cached_result = _get_provider_cache(cache_key, 86400)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=US_CLOSE_PRICE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if not result.ok:
        if saved_rows:
            return {"rows": saved_rows, "source": "local-stale", "saved": True, "warning": result.error or "provider financial metrics unavailable"}
        raise HTTPException(status_code=400, detail=result.error or "provider financial metrics unavailable")

    rows = list(result.data or []) if isinstance(result.data, list) else []
    if rows:
        storage_mgr.save_provider_financial_metrics_us(rows)
    refreshed_rows = _saved_provider_financial_metrics(symbol, end_date, normalized_period, normalized_limit)
    return {"rows": refreshed_rows or rows[:normalized_limit], "source": result.source, "saved": True}


def _saved_provider_line_items(symbol: str, end_date: date, period: str, limit: int, requested_items: List[str]) -> List[Dict[str, Any]]:
    rows = storage_mgr.load_provider_line_items_us(symbol=symbol, period=period)
    filtered = [row for row in rows if str(row.get("report_period") or "") <= end_date.isoformat()]
    filtered.sort(key=lambda row: str(row.get("report_period") or ""), reverse=True)
    result_rows = filtered[: max(int(limit or 1), 1)]
    if not requested_items:
        return result_rows
    normalized_rows = []
    for row in result_rows:
        normalized = {key: value for key, value in row.items() if key in {"ticker", "report_period", "period", "currency", "updated_at"} or key in requested_items}
        normalized_rows.append(normalized)
    return normalized_rows


def _fetch_provider_line_items(symbol: str, end_date: date, period: str, limit: int, requested_items: List[str]) -> Dict[str, Any]:
    normalized_period = str(period or "annual").strip().lower()
    normalized_limit = max(int(limit or 1), 1)
    saved_rows = _saved_provider_line_items(symbol, end_date, normalized_period, normalized_limit, requested_items)
    if len(saved_rows) >= normalized_limit:
        return {"rows": saved_rows, "source": "local", "saved": True}

    request = DataRequest(
        category=DataCategory.LINE_ITEMS,
        symbol=symbol,
        market=Market.US,
        asset_type=AssetType.EQUITY,
        currency="USD",
        as_of=end_date,
        period=normalized_period,
        limit=normalized_limit,
        fields=tuple(requested_items),
    )
    cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
    cached_result = _get_provider_cache(cache_key, 86400)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=US_CLOSE_PRICE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if not result.ok:
        if saved_rows:
            return {"rows": saved_rows, "source": "local-stale", "saved": True, "warning": result.error or "provider line items unavailable"}
        raise HTTPException(status_code=400, detail=result.error or "provider line items unavailable")
    rows = list(result.data or []) if isinstance(result.data, list) else []
    if rows:
        storage_mgr.save_provider_line_items_us(rows)
    refreshed_rows = _saved_provider_line_items(symbol, end_date, normalized_period, normalized_limit, requested_items)
    return {"rows": refreshed_rows or rows[:normalized_limit], "source": result.source, "saved": True}


def _saved_provider_company_facts(symbol: str) -> Dict[str, Any]:
    row = storage_mgr.load_provider_company_facts_us(symbol=symbol)
    return row if isinstance(row, dict) else {}


def _fetch_provider_company_facts(symbol: str) -> Dict[str, Any]:
    saved_row = _saved_provider_company_facts(symbol)
    if saved_row:
        return {"row": saved_row, "source": "local", "saved": True}

    request = DataRequest(
        category=DataCategory.COMPANY_FACTS,
        symbol=symbol,
        market=Market.US,
        asset_type=AssetType.EQUITY,
        currency="USD",
        as_of=date.today(),
    )
    cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
    cached_result = _get_provider_cache(cache_key, 86400)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=US_CLOSE_PRICE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if not result.ok:
        raise HTTPException(status_code=400, detail=result.error or "provider company facts unavailable")
    row = dict(result.data or {}) if isinstance(result.data, dict) else {}
    if row:
        storage_mgr.save_provider_company_facts_us(row)
    refreshed_row = _saved_provider_company_facts(symbol)
    return {"row": refreshed_row or row, "source": result.source, "saved": True}


def _saved_provider_market_cap(symbol: str, end_date: date) -> Optional[float]:
    metrics_rows = _saved_provider_financial_metrics(symbol, end_date, "annual", 1)
    if metrics_rows:
        try:
            value = float(metrics_rows[0].get("market_cap"))
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    facts_row = _saved_provider_company_facts(symbol)
    try:
        value = float(facts_row.get("market_cap")) if facts_row else 0.0
        if value > 0:
            return value
    except (TypeError, ValueError):
        return None
    return None


def _fetch_provider_market_cap(symbol: str, end_date: date) -> Dict[str, Any]:
    saved_value = _saved_provider_market_cap(symbol, end_date)
    if saved_value is not None:
        return {"value": saved_value, "source": "local", "saved": True}

    request = DataRequest(
        category=DataCategory.MARKET_CAP,
        symbol=symbol,
        market=Market.US,
        asset_type=AssetType.EQUITY,
        currency="USD",
        as_of=end_date,
    )
    cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
    cached_result = _get_provider_cache(cache_key, 86400)
    result = cached_result if cached_result is not None else registry.fetch(request, allowed_provider_ids=US_CLOSE_PRICE_SOURCES)
    if cached_result is None:
        _set_provider_cache(cache_key, result)
    if not result.ok:
        raise HTTPException(status_code=400, detail=result.error or "provider market cap unavailable")
    value = _to_float(result.data)
    if value > 0:
        storage_mgr.save_provider_company_facts_us({"ticker": symbol, "market_cap": value})
    refreshed_value = _saved_provider_market_cap(symbol, end_date)
    return {"value": refreshed_value if refreshed_value is not None else value, "source": result.source, "saved": True}


@app.get("/api/provider/price-bars")
def get_provider_price_bars(symbol: str, start_date: str, end_date: str):
    _ensure_runtime_storage_state()
    normalized_symbol = _provider_price_symbol(str(symbol or "").strip().upper(), Market.US)
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    start_value = _parse_iso_date_param(start_date, "start_date")
    end_value = _parse_iso_date_param(end_date, "end_date")
    if start_value > end_value:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")
    payload = _fetch_provider_price_bars(normalized_symbol, start_value, end_value)
    return {"status": "success", "data": payload["rows"], "source": payload.get("source", "local"), "count": len(payload["rows"]), "saved": bool(payload.get("saved", False)), "warning": payload.get("warning", "")}


@app.get("/api/provider/financial-metrics")
def get_provider_financial_metrics(symbol: str, end_date: str, period: str = "annual", limit: int = 5):
    _ensure_runtime_storage_state()
    normalized_symbol = _provider_price_symbol(str(symbol or "").strip().upper(), Market.US)
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    end_value = _parse_iso_date_param(end_date, "end_date")
    payload = _fetch_provider_financial_metrics(normalized_symbol, end_value, period, limit)
    return {"status": "success", "data": payload["rows"], "source": payload.get("source", "local"), "count": len(payload["rows"]), "saved": bool(payload.get("saved", False)), "warning": payload.get("warning", "")}


@app.get("/api/provider/line-items")
def get_provider_line_items(symbol: str, end_date: str, line_items: str, period: str = "annual", limit: int = 5):
    _ensure_runtime_storage_state()
    normalized_symbol = _provider_price_symbol(str(symbol or "").strip().upper(), Market.US)
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    requested_items = [item.strip() for item in str(line_items or "").split(",") if item.strip()]
    if not requested_items:
        raise HTTPException(status_code=400, detail="line_items is required")
    end_value = _parse_iso_date_param(end_date, "end_date")
    payload = _fetch_provider_line_items(normalized_symbol, end_value, period, limit, requested_items)
    return {"status": "success", "data": payload["rows"], "source": payload.get("source", "local"), "count": len(payload["rows"]), "saved": bool(payload.get("saved", False)), "warning": payload.get("warning", "")}


@app.get("/api/provider/company-facts")
def get_provider_company_facts(symbol: str):
    _ensure_runtime_storage_state()
    normalized_symbol = _provider_price_symbol(str(symbol or "").strip().upper(), Market.US)
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    payload = _fetch_provider_company_facts(normalized_symbol)
    return {"status": "success", "data": payload["row"], "source": payload.get("source", "local"), "saved": bool(payload.get("saved", False))}


@app.get("/api/provider/market-cap")
def get_provider_market_cap(symbol: str, end_date: str):
    _ensure_runtime_storage_state()
    normalized_symbol = _provider_price_symbol(str(symbol or "").strip().upper(), Market.US)
    if not normalized_symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    end_value = _parse_iso_date_param(end_date, "end_date")
    payload = _fetch_provider_market_cap(normalized_symbol, end_value)
    return {"status": "success", "data": {"ticker": normalized_symbol, "market_cap": payload["value"]}, "source": payload.get("source", "local"), "saved": bool(payload.get("saved", False))}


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


def _capital_rotation_columns() -> List[str]:
    return [
        "rotation_id", "date", "name", "source_asset_codes", "target_asset_codes",
        "sell_trade_uids", "buy_trade_uids", "status", "notes", "created_at", "updated_at"
    ]


def _json_list_cell(values: object) -> str:
    if values is None:
        return "[]"
    if isinstance(values, str):
        items = [item.strip() for item in values.replace("\n", ",").split(",") if item.strip()]
    else:
        try:
            items = [str(item).strip() for item in values if str(item).strip()]
        except TypeError:
            items = []
    return json.dumps(items, ensure_ascii=False)


def _parse_json_list_cell(value: object) -> List[str]:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return []
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except json.JSONDecodeError:
        pass
    return [item.strip() for item in text.replace("|", ",").split(",") if item.strip()]


def _read_capital_rotations_df() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.capital_rotations_path, _capital_rotation_columns())
    for col in _capital_rotation_columns():
        if col not in df.columns:
            df[col] = ""
    return df[_capital_rotation_columns()]


def _normalize_capital_rotation_entry(entry: CapitalRotationEntry) -> Dict[str, object]:
    rotation_date = _parse_iso_date_param(entry.date, "date").isoformat()
    name = str(entry.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    sell_uids = [uid for uid in _parse_json_list_cell(_json_list_cell(entry.sell_trade_uids)) if uid]
    buy_uids = [uid for uid in _parse_json_list_cell(_json_list_cell(entry.buy_trade_uids)) if uid]
    if not sell_uids and not buy_uids:
        raise HTTPException(status_code=400, detail="select at least one sell or buy trade")
    now = datetime.now().isoformat(timespec="seconds")
    existing = {}
    if entry.rotation_id:
        current = _read_capital_rotations_df()
        matches = current[current["rotation_id"].astype(str) == str(entry.rotation_id)]
        if not matches.empty:
            existing = matches.iloc[-1].to_dict()
    return {
        "rotation_id": str(entry.rotation_id or uuid.uuid4()),
        "date": rotation_date,
        "name": name,
        "source_asset_codes": _json_list_cell([str(code).strip().upper() for code in entry.source_asset_codes]),
        "target_asset_codes": _json_list_cell([str(code).strip().upper() for code in entry.target_asset_codes]),
        "sell_trade_uids": _json_list_cell(sell_uids),
        "buy_trade_uids": _json_list_cell(buy_uids),
        "status": str(entry.status or "ACTIVE").strip().upper(),
        "notes": str(entry.notes or "").strip(),
        "created_at": str(existing.get("created_at") or now),
        "updated_at": now,
    }


def _trade_fx_to_cny(row: Dict[str, object]) -> float:
    currency = str(row.get("currency") or "CNY").upper()
    if currency == "CNY":
        return 1.0
    row_fx = _to_float(row.get("fx_rate"))
    if row_fx > 0 and abs(row_fx - 1.0) > 1e-9:
        return row_fx
    return _latest_asset_fx(currency, 1.0)


def _realized_pnl_by_trade_uid(trades_df: pd.DataFrame) -> Dict[str, Dict[str, object]]:
    if trades_df.empty:
        return {}
    work = trades_df.copy()
    for col in ["quantity", "price", "fee", "tax", "net_local", "fx_rate"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0.0)
    for col in ["uid", "date", "asset_code", "asset_name", "market", "currency", "side"]:
        if col not in work.columns:
            work[col] = ""
        work[col] = work[col].fillna("").astype(str)
    work["asset_code"] = work["asset_code"].str.upper()
    work["side"] = work["side"].str.upper()
    work["_row_order"] = range(len(work))
    work = work.sort_values(["asset_code", "date", "_row_order"], kind="mergesort")

    realized: Dict[str, Dict[str, object]] = {}
    for asset_code, grp in work.groupby("asset_code"):
        quantity = 0.0
        cost_local = 0.0
        for _, row in grp.iterrows():
            side = str(row.get("side") or "").upper()
            q = _to_float(row.get("quantity"))
            net_local = _to_float(row.get("net_local"))
            if side == "BUY":
                quantity += q
                cost_local += net_local
                continue
            if side == "RESET":
                quantity = q
                cost_local = net_local
                continue
            if side != "SELL" or quantity <= 0:
                continue
            sell_qty = min(q, quantity)
            avg_local = cost_local / quantity if quantity else 0.0
            pnl_local = net_local - avg_local * sell_qty
            fx_rate = _trade_fx_to_cny(row.to_dict())
            realized[str(row.get("uid") or "")] = {
                "asset_code": asset_code,
                "realized_pnl_local": round(pnl_local, 6),
                "realized_pnl_cny": round(pnl_local * fx_rate, 2),
                "cost_released_local": round(avg_local * sell_qty, 6),
                "cost_released_cny": round(avg_local * sell_qty * fx_rate, 2),
                "proceeds_local": round(net_local, 6),
                "proceeds_cny": round(net_local * fx_rate, 2),
            }
            cost_local -= avg_local * sell_qty
            quantity -= sell_qty
            if abs(quantity) < 1e-10:
                quantity = 0.0
                cost_local = 0.0
    return realized


def _current_target_value_cny(asset_codes: List[str]) -> float:
    if not asset_codes:
        return 0.0
    latest_assets = _latest_asset_snapshot_map(include_hidden=True)
    trade_summary = {
        str(item.get("asset_code") or "").upper(): item
        for item in _build_trade_position_summary(storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns()))
    }
    total = 0.0
    for code in {str(item).strip().upper() for item in asset_codes if str(item).strip()}:
        summary = trade_summary.get(code, {})
        quantity = _to_float(summary.get("position_qty"))
        if quantity <= 0:
            continue
        latest = latest_assets.get(code, {})
        market = str(summary.get("market") or latest.get("market") or "")
        currency = str(summary.get("currency") or latest.get("currency") or "CNY").upper()
        fallback_price = _to_float(latest.get("price")) or _to_float(summary.get("avg_cost_local"))
        price = _latest_asset_price(code, market, currency, fallback_price)
        fx_rate = _latest_asset_fx(currency, _to_float(latest.get("fx_rate")) or 1.0)
        total += quantity * price * fx_rate
    return round(total, 2)


def _build_capital_rotation_performance(rotation_id: Optional[str] = None):
    rotations_df = _read_capital_rotations_df()
    if rotations_df.empty:
        return [] if rotation_id is None else {}
    if rotation_id:
        rotations_df = rotations_df[rotations_df["rotation_id"].astype(str) == str(rotation_id)]
        if rotations_df.empty:
            return {}

    trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    trades_by_uid = {
        str(row.get("uid") or ""): row
        for row in trades_df.fillna("").to_dict(orient="records")
    } if not trades_df.empty else {}
    realized_by_uid = _realized_pnl_by_trade_uid(trades_df)

    rows = []
    for raw in rotations_df.sort_values(["date", "updated_at"], ascending=[False, False], kind="mergesort").to_dict(orient="records"):
        source_codes = [code.upper() for code in _parse_json_list_cell(raw.get("source_asset_codes"))]
        target_codes = [code.upper() for code in _parse_json_list_cell(raw.get("target_asset_codes"))]
        sell_uids = _parse_json_list_cell(raw.get("sell_trade_uids"))
        buy_uids = _parse_json_list_cell(raw.get("buy_trade_uids"))
        sell_trades = [trades_by_uid[uid] for uid in sell_uids if uid in trades_by_uid]
        buy_trades = [trades_by_uid[uid] for uid in buy_uids if uid in trades_by_uid]

        sell_proceeds_cny = sum(_to_float(trade.get("net_local")) * _trade_fx_to_cny(trade) for trade in sell_trades)
        exit_realized_pnl_cny = sum(_to_float(realized_by_uid.get(uid, {}).get("realized_pnl_cny")) for uid in sell_uids)
        buy_cost_cny = sum(_to_float(trade.get("net_local")) * _trade_fx_to_cny(trade) for trade in buy_trades)
        inferred_targets = target_codes or sorted({str(trade.get("asset_code") or "").upper() for trade in buy_trades if trade.get("asset_code")})
        target_current_value_cny = _current_target_value_cny(inferred_targets)
        deploy_unrealized_pnl_cny = target_current_value_cny - buy_cost_cny if buy_cost_cny > 0 else 0.0
        total_rotation_pnl_cny = exit_realized_pnl_cny + deploy_unrealized_pnl_cny

        rows.append({
            "rotation_id": str(raw.get("rotation_id") or ""),
            "date": str(raw.get("date") or ""),
            "name": str(raw.get("name") or ""),
            "source_asset_codes": source_codes,
            "target_asset_codes": inferred_targets,
            "sell_trade_uids": sell_uids,
            "buy_trade_uids": buy_uids,
            "status": str(raw.get("status") or "ACTIVE"),
            "notes": str(raw.get("notes") or ""),
            "sell_proceeds_cny": round(sell_proceeds_cny, 2),
            "buy_cost_cny": round(buy_cost_cny, 2),
            "target_current_value_cny": round(target_current_value_cny, 2),
            "exit_realized_pnl_cny": round(exit_realized_pnl_cny, 2),
            "deploy_unrealized_pnl_cny": round(deploy_unrealized_pnl_cny, 2),
            "total_rotation_pnl_cny": round(total_rotation_pnl_cny, 2),
            "capital_deployed_cny": round(max(buy_cost_cny, sell_proceeds_cny), 2),
            "return_pct": round((total_rotation_pnl_cny / buy_cost_cny) * 100, 2) if buy_cost_cny > 0 else 0.0,
            "sell_trades": sell_trades,
            "buy_trades": buy_trades,
            "created_at": str(raw.get("created_at") or ""),
            "updated_at": str(raw.get("updated_at") or ""),
        })

    return rows[0] if rotation_id else rows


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
        "asset_visibility_csv": storage_mgr.asset_visibility_path.read_text(encoding="utf-8") if storage_mgr.asset_visibility_path.exists() else None,
        "rebalance_events_csv": storage_mgr.rebalance_events_path.read_text(encoding="utf-8") if storage_mgr.rebalance_events_path.exists() else None,
        "rebalance_orders_csv": storage_mgr.rebalance_orders_path.read_text(encoding="utf-8") if storage_mgr.rebalance_orders_path.exists() else None,
        "capital_rotations_csv": storage_mgr.capital_rotations_path.read_text(encoding="utf-8") if storage_mgr.capital_rotations_path.exists() else None,
    }


def _restore_trade_state(state: Dict[str, Optional[str]]) -> None:
    for key, path in [
        ("trades_csv", storage_mgr.trades_path),
        ("valuations_csv", storage_mgr.valuations_path),
        ("asset_visibility_csv", storage_mgr.asset_visibility_path),
        ("rebalance_events_csv", storage_mgr.rebalance_events_path),
        ("rebalance_orders_csv", storage_mgr.rebalance_orders_path),
        ("capital_rotations_csv", storage_mgr.capital_rotations_path),
    ]:
        content = state.get(key)
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(content, encoding="utf-8")


def _drop_latest_asset_snapshots(asset_codes: set[str]) -> None:
    if not asset_codes or not storage_mgr.valuations_path.exists():
        return
    valuations_df = storage_mgr._read_csv_safe(storage_mgr.valuations_path, [
        "uid", "date", "asset_code", "asset_name", "asset_type", "layer", "market", "currency", "quantity", "price", "fx_rate", "value_cny"
    ])
    if valuations_df.empty or "asset_code" not in valuations_df.columns:
        return
    work = valuations_df.copy()
    work["asset_code"] = work["asset_code"].astype(str).str.upper()
    work["date"] = work["date"].astype(str)
    drop_indices = []
    for code in {str(item).strip().upper() for item in asset_codes if str(item).strip()}:
        matches = work[work["asset_code"] == code]
        if matches.empty:
            continue
        drop_indices.append(matches.sort_values("date", kind="mergesort").index[-1])
    if not drop_indices:
        return
    work = work.drop(index=drop_indices)
    if work.empty:
        storage_mgr.valuations_path.unlink(missing_ok=True)
    else:
        work.to_csv(storage_mgr.valuations_path, index=False)


def _trade_note_text(entry: TradeEntry) -> str:
    return str(entry.note or entry.notes or "").strip()


def _asset_visibility_columns() -> List[str]:
    return ["asset_code", "visibility", "reason", "updated_at"]


def _load_asset_visibility_df() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.asset_visibility_path, _asset_visibility_columns())
    for col in _asset_visibility_columns():
        if col not in df.columns:
            df[col] = ""
    if not df.empty:
        df["asset_code"] = df["asset_code"].astype(str).str.upper()
        df = df.sort_values("updated_at", kind="mergesort").drop_duplicates(subset=["asset_code"], keep="last")
    return df[_asset_visibility_columns()]


def _asset_visibility_map() -> Dict[str, Dict[str, str]]:
    df = _load_asset_visibility_df()
    if df.empty:
        return {}
    return {str(row["asset_code"]).upper(): row.to_dict() for _, row in df.iterrows()}


def _set_asset_visibility(asset_code: str, visibility: str, reason: str = "") -> Dict[str, str]:
    code = str(asset_code or "").strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="asset_code is required")

    normalized_visibility = str(visibility or "VISIBLE").strip().upper()
    if normalized_visibility not in {"VISIBLE", "HIDDEN", "ARCHIVED"}:
        raise HTTPException(status_code=400, detail="visibility must be VISIBLE, HIDDEN, or ARCHIVED")

    row = {
        "asset_code": code,
        "visibility": normalized_visibility,
        "reason": str(reason or "").strip(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    df = _load_asset_visibility_df()
    if not df.empty:
        df = df[df["asset_code"] != code]
        df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    else:
        df = pd.DataFrame([row], columns=_asset_visibility_columns())
    df.to_csv(storage_mgr.asset_visibility_path, index=False)
    return row


def _asset_current_position_qty(asset_code: str) -> float:
    trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    if trades_df.empty or "asset_code" not in trades_df.columns:
        return 0.0
    code = str(asset_code or "").strip().upper()
    for item in _build_trade_position_summary(trades_df):
        if str(item.get("asset_code", "")).upper() == code:
            return _to_float(item.get("position_qty"))
    return 0.0


def _asset_has_trade_history(asset_code: str) -> bool:
    trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    if trades_df.empty or "asset_code" not in trades_df.columns:
        return False
    code = str(asset_code or "").strip().upper()
    return bool((trades_df["asset_code"].astype(str).str.upper() == code).any())


def _filter_hidden_assets_df(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "asset_code" not in df.columns:
        return df
    visibility = _asset_visibility_map()
    if not visibility:
        return df
    work = df.copy()
    work["asset_code"] = work["asset_code"].astype(str).str.upper()
    keep_mask = work["asset_code"].map(
        lambda code: visibility.get(code, {}).get("visibility", "VISIBLE") not in {"HIDDEN", "ARCHIVED"}
    )
    return work[keep_mask]


def _attach_asset_visibility(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "asset_code" not in df.columns:
        return df
    visibility = _asset_visibility_map()
    work = df.copy()
    work["asset_code"] = work["asset_code"].astype(str).str.upper()
    work["visibility"] = work["asset_code"].map(lambda code: visibility.get(code, {}).get("visibility", "VISIBLE"))
    work["visibility_reason"] = work["asset_code"].map(lambda code: visibility.get(code, {}).get("reason", ""))
    return work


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
        "fee", "tax", "fee_source", "fx_rate", "gross_local", "net_local", "gross_cny", "net_cny", "source_type", "source_id", "notes"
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
        "source_type": "asset_reset",
        "source_id": asset_code,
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
    visibility = _asset_visibility_map()

    rows = []
    today = date.today().isoformat()
    for summary in summaries:
        quantity = _to_float(summary.get("position_qty"))
        current_visibility = visibility.get(summary["asset_code"], {}).get("visibility", "VISIBLE")
        if quantity > 0 and current_visibility in {"HIDDEN", "ARCHIVED"}:
            _set_asset_visibility(summary["asset_code"], "VISIBLE", "auto restored after new position")
            current_visibility = "VISIBLE"
        if quantity <= 0 and current_visibility in {"HIDDEN", "ARCHIVED"}:
            continue

        existing = latest_assets.get(summary["asset_code"], {})
        currency = str(summary.get("currency", "") or existing.get("currency", "CNY") or "CNY").upper()
        market = str(summary.get("market", "") or existing.get("market", ""))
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


@app.post("/api/assets/{asset_code}/visibility")
def update_asset_visibility(asset_code: str, entry: AssetVisibilityUpdate):
    try:
        code = str(asset_code or "").strip().upper()
        visibility = str(entry.visibility or "VISIBLE").strip().upper()
        if visibility in {"HIDDEN", "ARCHIVED"} and _asset_current_position_qty(code) > 0:
            raise HTTPException(status_code=400, detail="cannot hide asset with open position")
        row = _set_asset_visibility(code, visibility, entry.reason or "")
        return {"status": "success", "data": row}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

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
        target = df[df['uid'].astype(str) == str(uid)] if 'uid' in df.columns else pd.DataFrame()
        if not target.empty:
            asset_row = target.iloc[-1].to_dict()
            asset_code = str(asset_row.get('asset_code', '')).strip().upper()
            if asset_code and _is_stock_asset(asset_row) and _asset_has_trade_history(asset_code) and _asset_current_position_qty(asset_code) <= 0:
                archived = _set_asset_visibility(asset_code, 'ARCHIVED', 'hidden from current assets')
                _record_trade_action(f"archive asset {asset_code}", before_state, _capture_trade_state())
                return {"status": "success", "message": f"Archived {asset_code}", "data": archived}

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
    latest = _filter_hidden_assets_df(latest)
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


def _rebalance_event_columns() -> List[str]:
    return [
        "rebalance_id", "group_id", "group_name", "rebalance_date", "status", "base_currency",
        "total_value", "cash_delta", "reason", "note", "executed_at", "created_at", "updated_at",
    ]


def _rebalance_order_columns() -> List[str]:
    return [
        "order_id", "rebalance_id", "asset_code", "asset_name", "current_quantity", "current_price", "fx_rate",
        "current_weight", "target_weight", "target_value", "delta_value", "side", "suggested_quantity",
        "executed_quantity", "executed_price", "trade_uid", "status", "note", "created_at", "updated_at",
    ]


def _read_rebalance_events_df() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.rebalance_events_path, _rebalance_event_columns())
    for col in _rebalance_event_columns():
        if col not in df.columns:
            df[col] = ""
    string_columns = {
        "rebalance_id", "group_id", "group_name", "rebalance_date", "status", "base_currency",
        "reason", "note", "executed_at", "created_at", "updated_at"
    }
    for col in string_columns:
        df[col] = df[col].astype(object)
    return df[_rebalance_event_columns()]


def _read_rebalance_orders_df() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.rebalance_orders_path, _rebalance_order_columns())
    for col in _rebalance_order_columns():
        if col not in df.columns:
            df[col] = ""
    string_columns = {
        "order_id", "rebalance_id", "asset_code", "asset_name", "side", "trade_uid", "status", "note", "created_at", "updated_at"
    }
    for col in string_columns:
        df[col] = df[col].astype(object)
    return df[_rebalance_order_columns()]


def _write_rebalance_plan(event_row: Dict[str, object], order_rows: List[Dict[str, object]]) -> None:
    events_df = _read_rebalance_events_df()
    orders_df = _read_rebalance_orders_df()
    rebalance_id = str(event_row.get("rebalance_id") or "").strip()
    if not events_df.empty:
        events_df = events_df[events_df["rebalance_id"].astype(str) != rebalance_id]
    if not orders_df.empty:
        orders_df = orders_df[orders_df["rebalance_id"].astype(str) != rebalance_id]
    events_df = pd.concat([events_df, pd.DataFrame([event_row], columns=_rebalance_event_columns())], ignore_index=True)
    orders_append = pd.DataFrame(order_rows, columns=_rebalance_order_columns()) if order_rows else pd.DataFrame(columns=_rebalance_order_columns())
    if not orders_append.empty:
        orders_df = pd.concat([orders_df, orders_append], ignore_index=True)
    events_df.to_csv(storage_mgr.rebalance_events_path, index=False)
    orders_df.to_csv(storage_mgr.rebalance_orders_path, index=False)


def _latest_asset_snapshot_map(include_hidden: bool = True) -> Dict[str, Dict[str, object]]:
    if not storage_mgr.valuations_path.exists():
        return {}
    df = pd.read_csv(storage_mgr.valuations_path)
    if df.empty:
        return {}
    latest = df.sort_values("date", kind="mergesort").drop_duplicates(subset=["asset_code"], keep="last")
    if not include_hidden:
        latest = _filter_hidden_assets_df(latest)
    return {str(row.get("asset_code", "")).upper(): row.to_dict() for _, row in latest.iterrows()}


def _config_asset_map() -> Dict[str, object]:
    return {asset.code.upper(): asset for asset in storage_mgr.load_config().assets}


def _portfolio_group_by_id(group_id: str) -> Dict[str, object]:
    target = str(group_id or "").strip()
    for group in _load_portfolio_groups():
        if str(group.get("id") or "") == target:
            return group
    raise HTTPException(status_code=404, detail="portfolio group not found")


def _target_weight_ratios(members: List[Dict[str, object]]) -> List[float]:
    raw = [_to_float(member.get("target_pct")) for member in members]
    if not raw:
        return []
    if any(value < 0 for value in raw):
        raise HTTPException(status_code=400, detail="group target weights cannot be negative")
    use_percent = max(raw) > 1.0
    ratios = [value / 100.0 if use_percent else value for value in raw]
    if sum(ratios) <= 0:
        raise HTTPException(status_code=400, detail="group target weights must sum to more than 0")
    return ratios


def _rebalance_override_map(payload: RebalancePreviewRequest) -> Dict[str, Dict[str, object]]:
    overrides: Dict[str, Dict[str, object]] = {}
    for item in payload.order_overrides or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("asset_code") or "").strip().upper()
        if not code:
            continue
        overrides[code] = item
    return overrides


def _merge_note_text(existing: object, extra: object) -> str:
    left = str(existing or "").strip()
    right = str(extra or "").strip()
    if not left:
        return right
    if not right:
        return left
    return f"{left}\n{right}"


def _build_rebalance_preview(payload: RebalancePreviewRequest) -> Dict[str, object]:
    print("=" * 80)
    print("[Rebalance] === _build_rebalance_preview START ===")
    group = _portfolio_group_by_id(payload.group_id)
    print(f"[Rebalance] group_id={payload.group_id}, group_name={group.get('name')}, members={len(group.get('members', []))}")
    latest_assets = _latest_asset_snapshot_map(include_hidden=True)
    print(f"[Rebalance] latest_assets keys ({len(latest_assets)}): {list(latest_assets.keys())}")
    for code, asset in latest_assets.items():
        print(f"[Rebalance]   {code}: price={asset.get('price')}, qty={asset.get('quantity')}, market={asset.get('market')}, currency={asset.get('currency')}")
    config_assets = _config_asset_map()
    print(f"[Rebalance] config_assets keys ({len(config_assets)}): {list(config_assets.keys())}")
    trade_summary = {
        str(item.get("asset_code", "")).upper(): item
        for item in _build_trade_position_summary(storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns()))
    }
    print(f"[Rebalance] trade_summary keys ({len(trade_summary)}): {list(trade_summary.keys())}")
    for code, ts in trade_summary.items():
        print(f"[Rebalance]   {code}: position_qty={ts.get('position_qty')}, avg_cost_local={ts.get('avg_cost_local')}")
    override_map = _rebalance_override_map(payload)
    print(f"[Rebalance] override_map: {override_map}")
    members = list(group.get("members", []))
    effective_members: List[Dict[str, object]] = []
    for member in members:
        code = str(member.get("asset_code", "")).strip().upper()
        override = override_map.get(code, {})
        effective_members.append({
            **member,
            "asset_code": code,
            "target_pct": override.get("target_weight", member.get("target_pct", 0.0)),
        })
    ratios = _target_weight_ratios(effective_members)
    rebalance_date = str(payload.rebalance_date or date.today().isoformat())
    cash_delta = _to_float(payload.cash_delta)

    # Batch-fetch prices using the same logic as get_current_prices
    batch_assets: List[Dict[str, object]] = []
    for member in effective_members:
        code = str(member.get("asset_code", "")).strip().upper()
        latest = latest_assets.get(code, {})
        config = config_assets.get(code)
        market = str(latest.get("market", "") or (config.market if config else ""))
        currency = str(latest.get("currency", "") or (config.currency if config else "CNY") or "CNY").upper()
        market_enum = normalize_market(market)
        in_batch = market_enum in {Market.US, Market.CN_A, Market.HK}
        print(f"[Rebalance] batch_asset: code={code}, market={market}, market_enum={market_enum}, currency={currency}, in_batch={in_batch}")
        if in_batch:
            batch_assets.append({
                "asset_code": code,
                "market": market,
                "currency": currency,
            })
    print(f"[Rebalance] batch_assets count={len(batch_assets)}: {[a['asset_code'] for a in batch_assets]}")
    price_map: Dict[str, ProviderResult] = {}
    if batch_assets:
        print(f"[Rebalance] calling _fetch_us_return_prices(use_live=False)...")
        price_map = _fetch_us_return_prices(batch_assets, use_live=False)
        print(f"[Rebalance] _fetch_us_return_prices returned keys: {list(price_map.keys())}")
        for code, r in price_map.items():
            print(f"[Rebalance]   {code}: ok={r.ok}, data={r.data}, source={r.source}, error={r.error}")
        print(f"[Rebalance] calling _fetch_ah_return_prices...")
        ah_results = _fetch_ah_return_prices(batch_assets)
        print(f"[Rebalance] _fetch_ah_return_prices returned keys: {list(ah_results.keys())}")
        for code, r in ah_results.items():
            print(f"[Rebalance]   {code}: ok={r.ok}, data={r.data}, source={r.source}, error={r.error}")
        price_map.update(ah_results)
    print(f"[Rebalance] final price_map keys ({len(price_map)}): {list(price_map.keys())}")

    rows: List[Dict[str, object]] = []
    total_value = 0.0
    for member, target_ratio in zip(effective_members, ratios):
        code = str(member.get("asset_code", "")).strip().upper()
        override = override_map.get(code, {})
        latest = latest_assets.get(code, {})
        config = config_assets.get(code)
        summary = trade_summary.get(code, {})
        market = str(latest.get("market", "") or (config.market if config else ""))
        currency = str(latest.get("currency", "") or (config.currency if config else "CNY") or "CNY").upper()
        default_quantity = _to_float(summary.get("position_qty")) if _is_stock_asset(latest or {"asset_type": "Stock"}) or summary else _to_float(latest.get("quantity"))
        price_fallback = _to_float(latest.get("price")) or _to_float(summary.get("avg_cost_local"))
        print(f"[Rebalance] --- asset: {code} ---")
        print(f"[Rebalance]   market={market}, currency={currency}, market_enum={normalize_market(market)}")
        print(f"[Rebalance]   latest.price={latest.get('price')}, latest.qty={latest.get('quantity')}")
        print(f"[Rebalance]   summary.avg_cost_local={summary.get('avg_cost_local')}, summary.position_qty={summary.get('position_qty')}")
        print(f"[Rebalance]   price_fallback={price_fallback}")
        # Same price logic as get_current_prices: batch-fetched close → _latest_asset_price → fallback
        default_price = price_fallback
        if normalize_market(market) in {Market.US, Market.CN_A, Market.HK}:
            result = price_map.get(code)
            print(f"[Rebalance]   price_map.get('{code}') -> result={result is not None}")
            if result and result.ok:
                fetched_price = _extract_price(result.data)
                print(f"[Rebalance]   batch result: ok=True, data={result.data}, fetched_price={fetched_price}")
                if fetched_price > 0:
                    default_price = fetched_price
                    print(f"[Rebalance]   -> using batch-fetched price: {default_price}")
                else:
                    print(f"[Rebalance]   -> batch price <= 0, keeping fallback")
            elif result:
                print(f"[Rebalance]   batch result: ok=False, error={result.error}")
            else:
                print(f"[Rebalance]   -> not in price_map, trying _latest_asset_price...")
            # If batch fetch didn't give a valid price, try direct call as secondary fallback
            if default_price <= 0:
                direct_price = _latest_asset_price(code, market, currency, price_fallback)
                print(f"[Rebalance]   _latest_asset_price(code={code}, market={market}, currency={currency}, fallback={price_fallback}) -> {direct_price}")
                if direct_price > 0:
                    default_price = direct_price
                    print(f"[Rebalance]   -> using _latest_asset_price: {default_price}")
        else:
            print(f"[Rebalance]   market not in US/CN_A/HK, skipping provider fetch")
        quantity = _to_float(override.get("current_quantity")) if _to_float(override.get("current_quantity")) > 0 else default_quantity
        price = _to_float(override.get("current_price")) if _to_float(override.get("current_price")) > 0 else default_price
        print(f"[Rebalance]   final: default_quantity={default_quantity}, quantity={quantity}, default_price={default_price}, price={price}")
        fx_rate = _latest_asset_fx(currency, _to_float(latest.get("fx_rate")) or 1.0)
        current_value = round(quantity * price, 2)
        total_value += current_value
        rows.append({
            "asset_code": code,
            "asset_name": str(latest.get("asset_name", "") or (config.name if config else code)),
            "market": market,
            "currency": currency,
            "current_quantity": round(quantity, 8),
            "current_price": round(price, 6),
            "fx_rate": round(fx_rate, 6),
            "current_value": current_value,
            "target_ratio": target_ratio,
        })

    target_total_value = max(total_value + cash_delta, 0.0)
    orders: List[Dict[str, object]] = []
    for row in rows:
        target_value = round(target_total_value * _to_float(row["target_ratio"]), 2)
        delta_value = round(target_value - _to_float(row["current_value"]), 2)
        unit_value = _to_float(row["current_price"])
        suggested_quantity = round(abs(delta_value) / unit_value, 8) if unit_value > 0 else 0.0
        # 允许前端覆盖建议数量（仅当 override 中显式提供了该字段时）
        row_code = str(row["asset_code"]).strip().upper()
        row_override = override_map.get(row_code, {})
        if row_override.get("suggested_quantity") is not None:
            suggested_quantity = _to_float(row_override.get("suggested_quantity"))
        side = "HOLD"
        if delta_value > 0.01 and suggested_quantity > 0:
            side = "BUY"
        elif delta_value < -0.01 and suggested_quantity > 0:
            side = "SELL"
        current_weight = (_to_float(row["current_value"]) / total_value) if total_value > 0 else 0.0
        orders.append({
            "asset_code": row["asset_code"],
            "asset_name": row["asset_name"],
            "market": row["market"],
            "currency": row["currency"],
            "current_quantity": row["current_quantity"],
            "current_price": row["current_price"],
            "fx_rate": row["fx_rate"],
            "current_weight": round(current_weight, 6),
            "target_weight": round(_to_float(row["target_ratio"]), 6),
            "target_value": target_value,
            "delta_value": delta_value,
            "side": side,
            "suggested_quantity": suggested_quantity,
            "note": "",
        })

    result = {
        "group_id": str(group.get("id") or payload.group_id),
        "group_name": str(group.get("name") or payload.group_id),
        "rebalance_date": rebalance_date,
        "base_currency": "LOCAL",
        "total_value": round(total_value, 2),
        "cash_delta": round(cash_delta, 2),
        "target_total_value": round(target_total_value, 2),
        "target_weight_total": round(sum(ratios), 6),
        "reason": str(payload.reason or "").strip(),
        "note": str(payload.note or "").strip(),
        "orders": orders,
    }

    print(f"[Rebalance] === summary: total_value={round(total_value, 2)}, cash_delta={cash_delta}, target_total={round(target_total_value, 2)} ===")
    for o in orders:
        print(f"[Rebalance]   order: {o['asset_code']} current_price={o['current_price']} current_weight={o['current_weight']} side={o['side']} suggested_qty={o['suggested_quantity']}")
    print("=" * 80)

    return result


@app.post("/api/rebalances/preview")
def preview_rebalance(payload: RebalancePreviewRequest):
    try:
        return {"status": "success", "data": _build_rebalance_preview(payload)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/rebalances")
def save_rebalance(payload: RebalanceSaveRequest):
    try:
        before_state = _capture_trade_state()
        preview = _build_rebalance_preview(payload)
        now = datetime.now().isoformat(timespec="seconds")
        rebalance_id = str(payload.rebalance_id or uuid.uuid4())
        status = str(payload.status or "PLANNED").strip().upper()
        if status not in {"DRAFT", "PLANNED", "EXECUTED", "CANCELLED"}:
            raise HTTPException(status_code=400, detail="invalid rebalance status")
        existing_events = _read_rebalance_events_df()
        existing_event = existing_events[existing_events["rebalance_id"].astype(str) == rebalance_id]
        created_at = str(existing_event.iloc[-1].get("created_at") if not existing_event.empty else now)
        event_row = {
            "rebalance_id": rebalance_id,
            "group_id": preview["group_id"],
            "group_name": preview["group_name"],
            "rebalance_date": preview["rebalance_date"],
            "status": status,
            "base_currency": preview["base_currency"],
            "total_value": preview["total_value"],
            "cash_delta": preview["cash_delta"],
            "reason": preview["reason"],
            "note": preview["note"],
            "executed_at": "",
            "created_at": created_at,
            "updated_at": now,
        }
        order_rows = []
        for order in preview["orders"]:
            order_rows.append({
                "order_id": str(uuid.uuid4()),
                "rebalance_id": rebalance_id,
                "asset_code": order["asset_code"],
                "asset_name": order["asset_name"],
                "current_quantity": order["current_quantity"],
                "current_price": order["current_price"],
                "fx_rate": order["fx_rate"],
                "current_weight": order["current_weight"],
                "target_weight": order["target_weight"],
                "target_value": order["target_value"],
                "delta_value": order["delta_value"],
                "side": order["side"],
                "suggested_quantity": order["suggested_quantity"],
                "executed_quantity": "",
                "executed_price": "",
                "trade_uid": "",
                "status": "PLANNED" if order["side"] in {"BUY", "SELL"} else "SKIPPED",
                "note": str(order.get("note") or ""),
                "created_at": created_at,
                "updated_at": now,
            })
        _write_rebalance_plan(event_row, order_rows)
        _record_trade_action(f"save rebalance {rebalance_id}", before_state, _capture_trade_state())
        return {"status": "success", "data": {**event_row, "orders": order_rows}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/rebalances")
def get_rebalances():
    df = _read_rebalance_events_df()
    if df.empty:
        return []
    df = df.sort_values(["rebalance_date", "updated_at"], ascending=[False, False], kind="mergesort").fillna("")
    return df.to_dict(orient="records")


@app.get("/api/rebalances/{rebalance_id}")
def get_rebalance_detail(rebalance_id: str):
    events_df = _read_rebalance_events_df()
    orders_df = _read_rebalance_orders_df()
    event = events_df[events_df["rebalance_id"].astype(str) == str(rebalance_id)]
    if event.empty:
        raise HTTPException(status_code=404, detail="rebalance not found")
    orders = orders_df[orders_df["rebalance_id"].astype(str) == str(rebalance_id)].fillna("")
    return {"status": "success", "data": {**event.iloc[-1].fillna("").to_dict(), "orders": orders.to_dict(orient="records")}}


@app.delete("/api/rebalances/{rebalance_id}")
def delete_rebalance(rebalance_id: str):
    try:
        before_state = _capture_trade_state()
        rebalance_key = str(rebalance_id)
        events_df = _read_rebalance_events_df()
        orders_df = _read_rebalance_orders_df()
        event_match = events_df[events_df["rebalance_id"].astype(str) == rebalance_key]
        if event_match.empty:
            raise HTTPException(status_code=404, detail="rebalance not found")

        event_row = event_match.iloc[-1].to_dict()
        status = str(event_row.get("status") or "").upper()
        orders_match = orders_df[orders_df["rebalance_id"].astype(str) == rebalance_key]
        touched_codes: set[str] = set()

        if status == "EXECUTED":
            trades_df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
            if not trades_df.empty:
                rebalance_trade_mask = (
                    trades_df["source_type"].fillna("").astype(str).str.strip().str.lower() == "rebalance_execution"
                ) & (
                    trades_df["source_id"].fillna("").astype(str).str.strip() == rebalance_key
                )
                linked_trades = trades_df[rebalance_trade_mask].copy()
                touched_codes = set(linked_trades.get("asset_code", pd.Series(dtype=str)).fillna("").astype(str).str.upper())
                trades_df = trades_df[~rebalance_trade_mask]
                if trades_df.empty:
                    storage_mgr.trades_path.unlink(missing_ok=True)
                else:
                    trades_df.to_csv(storage_mgr.trades_path, index=False)

        events_df = events_df[events_df["rebalance_id"].astype(str) != rebalance_key]
        orders_df = orders_df[orders_df["rebalance_id"].astype(str) != rebalance_key]

        if events_df.empty:
            storage_mgr.rebalance_events_path.unlink(missing_ok=True)
        else:
            events_df.to_csv(storage_mgr.rebalance_events_path, index=False)

        if orders_df.empty:
            storage_mgr.rebalance_orders_path.unlink(missing_ok=True)
        else:
            orders_df.to_csv(storage_mgr.rebalance_orders_path, index=False)

        if touched_codes:
            _sync_assets_from_trade_positions(touched_codes)
            codes_without_position = {code for code in touched_codes if _asset_current_position_qty(code) <= 0}
            _drop_latest_asset_snapshots(codes_without_position)

        _record_trade_action(f"undo rebalance {rebalance_key}", before_state, _capture_trade_state())
        return {"status": "success", "deleted": rebalance_key}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/rebalances/{rebalance_id}/execute")
def execute_rebalance(rebalance_id: str, payload: RebalanceExecuteRequest):
    try:
        before_state = _capture_trade_state()
        events_df = _read_rebalance_events_df()
        orders_df = _read_rebalance_orders_df()
        event_match = events_df[events_df["rebalance_id"].astype(str) == str(rebalance_id)]
        if event_match.empty:
            raise HTTPException(status_code=404, detail="rebalance not found")
        order_match = orders_df[orders_df["rebalance_id"].astype(str) == str(rebalance_id)].copy()
        if order_match.empty:
            raise HTTPException(status_code=400, detail="rebalance has no orders")

        latest_assets = _latest_asset_snapshot_map(include_hidden=True)
        config_assets = _config_asset_map()
        trade_rows = []
        touched_codes = set()
        trade_date = str(payload.trade_date or date.today().isoformat())
        event_row = event_match.iloc[-1].to_dict()
        event_note = _merge_note_text(event_row.get("note"), payload.note)

        for idx, row in order_match.iterrows():
            side = str(row.get("side") or "").upper()
            quantity = _to_float(row.get("suggested_quantity"))
            if side not in {"BUY", "SELL"} or quantity <= 0:
                orders_df.loc[idx, "status"] = "SKIPPED"
                orders_df.loc[idx, "updated_at"] = datetime.now().isoformat(timespec="seconds")
                continue

            code = str(row.get("asset_code") or "").strip().upper()
            latest = latest_assets.get(code, {})
            config = config_assets.get(code)
            market = str(latest.get("market", "") or (config.market if config else ""))
            currency = str(latest.get("currency", "") or (config.currency if config else "CNY") or "CNY").upper()
            price = _to_float(row.get("current_price")) or _to_float(latest.get("price"))
            fx_rate = _to_float(row.get("fx_rate")) or _to_float(latest.get("fx_rate")) or 1.0
            gross_local = round(quantity * price, 6)
            fee = _estimate_trade_fee(market, currency, gross_local)
            tax = 0.0
            net_local = round(gross_local + fee + tax, 6) if side == "BUY" else round(gross_local - fee - tax, 6)
            net_cny = round(net_local * fx_rate, 6)
            gross_cny = round(gross_local * fx_rate, 6)
            trade_uid = str(uuid.uuid4())
            trade_rows.append({
                "uid": trade_uid,
                "date": trade_date,
                "asset_code": code,
                "asset_name": str(row.get("asset_name") or latest.get("asset_name") or (config.name if config else code)),
                "market": market,
                "currency": currency,
                "side": side,
                "quantity": quantity,
                "price": price,
                "fee": fee,
                "tax": tax,
                "fee_source": "estimated" if fee > 0 else "none",
                "fx_rate": fx_rate,
                "gross_local": gross_local,
                "net_local": net_local,
                "gross_cny": gross_cny,
                "net_cny": net_cny,
                "source_type": "rebalance_execution",
                "source_id": str(rebalance_id),
                "notes": _merge_note_text(row.get("note"), event_note),
            })
            touched_codes.add(code)
            orders_df.loc[idx, "executed_quantity"] = quantity
            orders_df.loc[idx, "executed_price"] = price
            orders_df.loc[idx, "trade_uid"] = trade_uid
            orders_df.loc[idx, "status"] = "EXECUTED"
            orders_df.loc[idx, "updated_at"] = datetime.now().isoformat(timespec="seconds")

        if not trade_rows:
            raise HTTPException(status_code=400, detail="rebalance has no executable BUY/SELL orders")

        storage_mgr._append_csv_safe(storage_mgr.trades_path, pd.DataFrame(trade_rows), unique_cols=["uid"])
        events_df.loc[event_match.index[-1], "status"] = "EXECUTED"
        events_df.loc[event_match.index[-1], "executed_at"] = datetime.now().isoformat(timespec="seconds")
        events_df.loc[event_match.index[-1], "updated_at"] = datetime.now().isoformat(timespec="seconds")
        events_df.loc[event_match.index[-1], "note"] = event_note
        events_df.to_csv(storage_mgr.rebalance_events_path, index=False)
        orders_df.to_csv(storage_mgr.rebalance_orders_path, index=False)
        _sync_assets_from_trade_positions(touched_codes)
        _record_trade_action(f"execute rebalance {rebalance_id}", before_state, _capture_trade_state())
        return {"status": "success", "created": len(trade_rows), "rebalance_id": rebalance_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

configure_agent_api(
    storage_provider=lambda: storage_mgr,
    ensure_runtime=_ensure_runtime_storage_state,
    runtime_payload=_runtime_mode_payload,
    normalize_symbol=lambda symbol: _provider_price_symbol(symbol, Market.US),
    parse_date=_parse_iso_date_param,
    fetch_company_facts=lambda symbol: _fetch_provider_company_facts(symbol),
    fetch_financial_metrics=lambda symbol, end_date, period, limit: _fetch_provider_financial_metrics(symbol, end_date, period, limit),
    fetch_line_items=lambda symbol, end_date, period, limit, requested_items: _fetch_provider_line_items(symbol, end_date, period, limit, requested_items),
    fetch_market_cap=lambda symbol, end_date: _fetch_provider_market_cap(symbol, end_date),
    fetch_price_bars=lambda symbol, start_date, end_date: _fetch_provider_price_bars(symbol, start_date, end_date),
)
app.include_router(agent_router)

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


@app.get("/favicon.ico", include_in_schema=False)
def get_favicon():
    return FileResponse(static_dir / "favicon.svg", media_type="image/svg+xml")

