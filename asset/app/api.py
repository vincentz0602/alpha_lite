from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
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
import re

from config import ONEDRIVE_DIR, REPORT_PATH, RUNTIME_SETTINGS_PATH, load_runtime_settings, save_runtime_settings
from domain.analyzer import AssetAnalyzer
from domain.intent_parser import (
    INTENT_ASSET_ADJUSTMENT,
    INTENT_ASSET_QUERY,
    INTENT_DISTRIBUTION_ANALYSIS,
    recognize_intent,
    recognize_intent_from_model_result,
    build_command_generator_prompt,
    build_action_generator_prompt,
    recognize_actions,
    DEEPSEEK_COMMAND_MAX_TOKENS,
)
from domain.flow_registry import public_flow_registry
from domain.slot_resolvers import resolve_typed_slots
from domain.security_lookup import resolve_security_clarification
from domain.action_engine import ActionEngine
from domain.tool_registry import public_tool_registry
from storage.historical_prices import HistoricalPriceStore
from storage.market_data import MarketDataRepository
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
PORTFOLIO_TRACKING_START = date(2026, 5, 1)
_provider_cache: Dict[tuple, tuple] = {}

# Setup references (injected later)
storage_mgr: StorageManager = None
asset_analyzer: AssetAnalyzer = None
_live_storage_mgr: Optional[StorageManager] = None
_debug_storage_mgr: Optional[StorageManager] = None
_active_data_mode = "live"
_historical_price_store: Optional[HistoricalPriceStore] = None
_market_data_repo: Optional[MarketDataRepository] = None
_historical_build_thread: Optional[threading.Thread] = None
_historical_build_lock = threading.Lock()
_pending_commands: Dict[str, Dict[str, Any]] = {}
_command_lock = threading.Lock()
COMMAND_TTL_MINUTES = 30
BROKER_CASH_ACCOUNTS = {
    "CNY": {"asset_code": "BROKER_CASH_CNY", "asset_name": "人民币股票账户现金"},
    "HKD": {"asset_code": "BROKER_CASH_HKD", "asset_name": "港币股票账户现金"},
    "USD": {"asset_code": "BROKER_CASH_USD", "asset_name": "美元股票账户现金"},
}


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
    settlement_account: Optional[str] = ""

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


class NaturalLanguageCommandRequest(BaseModel):
    text: str


class ActionExecuteRequest(BaseModel):
    actions: List[Dict[str, Any]]
    user_text: str = ""
    flow: str = ""
    flow_risk: Optional[str] = None
    current_date: Optional[str] = None


class CommandTradeDraft(BaseModel):
    trade_date: str
    asset_code: str
    asset_name: Optional[str] = ""
    market: str
    currency: str
    side: str
    quantity: Optional[float] = None
    price: Optional[float] = None
    fee: float = 0.0
    tax: float = 0.0
    notes: Optional[str] = ""


class CommandUpdateRequest(BaseModel):
    draft: Dict[str, Any]


class DividendEntry(BaseModel):
    uid: Optional[str] = None
    payment_date: str
    asset_code: str
    asset_name: Optional[str] = ""
    asset_type: Optional[str] = ""
    market: Optional[str] = ""
    currency: str
    amount_basis: str
    per_share_amount: Optional[float] = None
    quantity: Optional[float] = None
    gross_amount: float
    tax: float = 0.0
    net_amount: float
    fx_rate: float = 1.0
    notes: Optional[str] = ""
    source_type: Optional[str] = "manual"
    source_id: Optional[str] = ""


class CommandConfirmRequest(BaseModel):
    expected_version: int = 1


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
    global _historical_price_store, _market_data_repo
    if storage_mgr is not None:
        _market_data_repo = MarketDataRepository(storage_mgr.historical_prices_path, storage_mgr.historical_fx_path)
        _historical_price_store = _market_data_repo.prices
        registry.use_historical_price_store(_historical_price_store)


def _ensure_market_data_repository() -> MarketDataRepository:
    global _historical_price_store, _market_data_repo
    _ensure_runtime_storage_state()
    expected_prices = Path(storage_mgr.historical_prices_path)
    expected_fx = Path(storage_mgr.historical_fx_path)
    if (
        _market_data_repo is None
        or Path(_market_data_repo.prices.path) != expected_prices
        or Path(_market_data_repo.fx.path) != expected_fx
    ):
        _market_data_repo = MarketDataRepository(expected_prices, expected_fx)
        _historical_price_store = _market_data_repo.prices
        registry.use_historical_price_store(_historical_price_store)
    return _market_data_repo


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
    for path in [storage_mgr.cached_prices_path, storage_mgr.provider_cache_path]:
        if path.exists():
            path.unlink()
            deleted.append(path.name)
    return {
        "status": "success",
        "deleted": deleted,
        "memory_cache_cleared": True,
        "historical_prices_preserved": True,
        "historical_fx_preserved": True,
    }


def _infer_security_defaults(code: str) -> tuple[str, str]:
    normalized = str(code or "").strip().upper()
    if re.fullmatch(r"\d{6}", normalized):
        return "A股", "CNY"
    if re.fullmatch(r"\d{4,5}(?:\.HK)?", normalized):
        return "港股", "HKD"
    return "美股", "USD"


def _command_asset_catalog() -> Dict[str, Dict[str, str]]:
    catalog: Dict[str, Dict[str, str]] = {}
    for path, columns in [
        (storage_mgr.valuations_path, ["asset_code", "asset_name", "market", "currency"]),
        (storage_mgr.trades_path, ["asset_code", "asset_name", "market", "currency"]),
    ]:
        df = storage_mgr._read_csv_safe(path, columns)
        for row in df.fillna("").to_dict(orient="records"):
            code = str(row.get("asset_code") or "").strip().upper()
            if not code:
                continue
            item = {
                "asset_code": code,
                "asset_name": str(row.get("asset_name") or "").strip(),
                "market": str(row.get("market") or "").strip(),
                "currency": str(row.get("currency") or "").strip().upper(),
            }
            catalog[code] = item
            if item["asset_name"]:
                catalog[item["asset_name"].lower()] = item
    return catalog


def _resolve_command_asset(token: str) -> Dict[str, str]:
    query = str(token or "").strip().strip("，,。.!！?？").upper()
    catalog = _command_asset_catalog()
    exact = catalog.get(query) or catalog.get(query.lower())
    if exact:
        return exact
    for key, item in catalog.items():
        if not key or key == item.get("asset_code"):
            continue
        if key in query.lower() or query.lower() in key:
            return item
    market, currency = _infer_security_defaults(query)
    return {"asset_code": query, "asset_name": "", "market": market, "currency": currency}


def _asset_code_matches(value: Any, expected: str) -> bool:
    actual = str(value or "").strip().upper()
    target = str(expected or "").strip().upper()
    if actual == target:
        return True
    return actual.isdigit() and target.isdigit() and actual.zfill(len(target)) == target


def _parse_trade_command(text: str) -> Dict[str, Any]:
    original = str(text or "").strip()
    if not original:
        raise HTTPException(status_code=400, detail="请输入一条资产操作指令")
    side_match = re.search(r"(买入|买进|购入|卖出|减持|清仓|BUY|SELL)", original, re.IGNORECASE)
    if not side_match:
        raise HTTPException(status_code=422, detail="当前版本先支持买入和卖出指令")
    side_word = side_match.group(1).upper()
    side = "SELL" if side_word in {"卖出", "减持", "清仓", "SELL"} else "BUY"

    quantity_match = re.search(r"(?:买入|买进|购入|卖出|减持)\s*(\d+(?:\.\d+)?)\s*(?:股|份)?", original, re.IGNORECASE)
    if not quantity_match:
        quantity_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:股|份)", original, re.IGNORECASE)
    price_match = re.search(r"(?:以|按|@)?\s*(\d+(?:\.\d+)?)\s*(?:美元|美金|港元|港币|人民币|元)\s*(?:的?价格)?\s*(?:买入|买进|购入|卖出|减持)", original, re.IGNORECASE)
    if not price_match:
        price_match = re.search(r"(?:成交价|价格|价|@)\s*[:：]?\s*(\d+(?:\.\d+)?)", original, re.IGNORECASE)
    if not price_match:
        price_candidates = list(re.finditer(r"(\d+(?:\.\d+)?)\s*(?:美元|美金|港元|港币|人民币|元)", original, re.IGNORECASE))
        price_match = price_candidates[-1] if price_candidates else None

    quantity_end = quantity_match.end() if quantity_match else side_match.end()
    quantity_start = quantity_match.start() if quantity_match else len(original)
    after_quantity = original[quantity_end:]
    code_match = re.match(r"\s*([A-Za-z]{1,10}|\d{4,6}(?:\.HK)?)", after_quantity, re.IGNORECASE)
    if not code_match:
        before_quantity = original[side_match.end():quantity_start]
        code_match = re.search(r"([A-Za-z]{1,10}|\d{4,6}(?:\.HK)?|[\u4e00-\u9fff]{2,12})\s*$", before_quantity, re.IGNORECASE)
    if not code_match:
        tail_match = re.search(r"([A-Za-z]{1,10}|\d{4,6}(?:\.HK)?)\b", original[side_match.end():], re.IGNORECASE)
        code_match = tail_match
    if not code_match:
        raise HTTPException(status_code=422, detail="还需要明确证券代码或已存在的资产名称")

    asset = _resolve_command_asset(code_match.group(1))
    currency = asset["currency"]
    if re.search(r"美元|美金", original):
        currency = "USD"
    elif re.search(r"港元|港币", original):
        currency = "HKD"
    elif re.search(r"人民币|元", original):
        currency = "CNY"
    fee_match = re.search(r"(?:佣金|手续费|费用)\s*[:：]?\s*(\d+(?:\.\d+)?)", original)
    tax_match = re.search(r"(?:印花税|税费|税)\s*[:：]?\s*(\d+(?:\.\d+)?)", original)
    reason_match = re.search(r"(?:理由|原因|备注)\s*[:：]?\s*(.+)$", original)
    trade_date = date.today()
    if "昨天" in original:
        trade_date -= timedelta(days=1)
    date_match = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", original)
    if date_match:
        trade_date = date(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
    return {
        "trade_date": trade_date.isoformat(),
        **asset,
        "currency": currency,
        "side": side,
        "quantity": float(quantity_match.group(1)) if quantity_match else None,
        "price": float(price_match.group(1)) if price_match else None,
        "fee": float(fee_match.group(1)) if fee_match else 0.0,
        "tax": float(tax_match.group(1)) if tax_match else 0.0,
        "notes": reason_match.group(1).strip() if reason_match else "",
    }


def _trade_position_quantity(asset_code: str) -> float:
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    if df.empty:
        return 0.0
    code = str(asset_code or "").strip().upper()
    rows = df[df["asset_code"].astype(str).str.upper() == code]
    if rows.empty:
        return 0.0
    buy_qty = pd.to_numeric(rows.loc[rows["side"].astype(str).str.upper() == "BUY", "quantity"], errors="coerce").fillna(0).sum()
    sell_qty = pd.to_numeric(rows.loc[rows["side"].astype(str).str.upper() == "SELL", "quantity"], errors="coerce").fillna(0).sum()
    return round(float(buy_qty - sell_qty), 6)


def _command_preview(draft: Dict[str, Any]) -> Dict[str, Any]:
    quantity = _to_float(draft.get("quantity"))
    price = _to_float(draft.get("price"))
    fee = _to_float(draft.get("fee"))
    tax = _to_float(draft.get("tax"))
    side = str(draft.get("side") or "").upper()
    warnings = []
    missing_fields = []
    if side not in {"BUY", "SELL"}:
        missing_fields.append("交易方向")
    if draft.get("quantity") is None or quantity <= 0:
        missing_fields.append("数量")
    if draft.get("price") is None or price < 0:
        missing_fields.append("成交价")
    if not str(draft.get("asset_code") or "").strip():
        missing_fields.append("证券代码")
    before_qty = _trade_position_quantity(str(draft.get("asset_code") or ""))
    after_qty = before_qty + quantity if side == "BUY" else before_qty - quantity
    if side == "SELL" and quantity > 0 and after_qty < -1e-8:
        warnings.append(f"卖出数量超过当前持仓 {before_qty:g} 股")
    gross = round(quantity * price, 6)
    cash_change = -(gross + fee + tax) if side == "BUY" else gross - fee - tax
    return {
        "position_before": before_qty,
        "position_after": round(after_qty, 6),
        "gross_local": gross,
        "cash_change_local": round(cash_change, 6),
        "currency": str(draft.get("currency") or "CNY").upper(),
        "settlement_account": str(draft.get("settlement_account") or ""),
        "warnings": warnings,
        "missing_fields": missing_fields,
        "can_execute": not warnings and not missing_fields,
    }


def _public_command(command: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in command.items() if not key.startswith("_")}


def _trade_draft_from_intent(text: str, recognition: Dict[str, Any]) -> Dict[str, Any]:
    entities = recognition.get("entities") if isinstance(recognition.get("entities"), dict) else {}
    try:
        draft = _parse_trade_command(text)
    except HTTPException:
        draft = {
            "trade_date": date.today().isoformat(),
            "asset_code": "",
            "asset_name": "",
            "market": "美股",
            "currency": "USD",
            "side": "BUY",
            "quantity": None,
            "price": None,
            "fee": 0.0,
            "tax": 0.0,
            "notes": "",
        }
    asset_token = entities.get("asset_code") or entities.get("asset_name") or draft.get("asset_code")
    if asset_token:
        asset = _resolve_command_asset(str(asset_token))
        draft.update(asset)
    operation = str(recognition.get("operation") or "").lower()
    if operation in {"buy", "sell"}:
        draft["side"] = "BUY" if operation == "buy" else "SELL"
    for source, target in [
        ("quantity", "quantity"), ("price", "price"), ("fee", "fee"), ("tax", "tax"),
        ("trade_date", "trade_date"),
    ]:
        if entities.get(source) is not None:
            draft[target] = entities[source]
    if entities.get("currency"):
        draft["currency"] = str(entities["currency"]).upper()
    return draft


DIVIDEND_COLUMNS = [
    "uid", "date", "type", "asset_code", "asset_name", "asset_type", "market", "currency",
    "amount_basis", "per_share_amount", "quantity", "gross_local", "tax_local", "net_local",
    "fx_rate", "gross_cny", "tax_cny", "net_cny", "amount_cny", "status", "source_type", "source_id", "notes",
]


def _scaled_amount(value: Any, unit: str = "") -> Optional[float]:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if str(unit or "").strip() == "万":
        amount *= 10000
    return amount


def _currency_from_text(text: str, fallback: str = "") -> str:
    if re.search(r"美元|美金|USD", text, re.IGNORECASE):
        return "USD"
    if re.search(r"港元|港币|HKD", text, re.IGNORECASE):
        return "HKD"
    if re.search(r"人民币|元|块|CNY", text, re.IGNORECASE):
        return "CNY"
    return str(fallback or "CNY").upper()


def _command_payment_date(text: str, value: Any = None) -> str:
    explicit = str(value or "").strip()
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", explicit):
        return explicit
    matched = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", text)
    if matched:
        return date(int(matched.group(1)), int(matched.group(2)), int(matched.group(3))).isoformat()
    if "昨天" in text:
        return (date.today() - timedelta(days=1)).isoformat()
    return date.today().isoformat()


def _dividend_draft_from_intent(text: str, recognition: Dict[str, Any]) -> Dict[str, Any]:
    slots = dict(recognition.get("slots") or {})
    resolution = dict(recognition.get("asset_resolution") or {})
    selected = dict(resolution.get("selected") or {})
    entities = dict(recognition.get("entities") or {})
    currency = _currency_from_text(
        text,
        slots.get("currency") or selected.get("currency") or entities.get("currency") or "CNY",
    )

    per_share = _to_float(slots.get("per_share_amount")) if slots.get("per_share_amount") is not None else None
    gross = _to_float(slots.get("gross_amount")) if slots.get("gross_amount") is not None else None
    per_share_match = re.search(
        r"每(?:股|份|单位)(?:现金)?(?:分红|派息|股息)?\s*([0-9]+(?:\.[0-9]+)?)\s*(万)?\s*(?:美元|美金|港元|港币|人民币|元|块|USD|HKD|CNY)?",
        text,
        re.IGNORECASE,
    )
    if per_share_match:
        per_share = _scaled_amount(per_share_match.group(1), per_share_match.group(2))
    total_match = re.search(
        r"(?:分红|股息|派息|红利)(?:到账|收到|了|为|共计|合计|总计|是|:|：|\s)*([0-9]+(?:\.[0-9]+)?)\s*(万)?\s*(?:美元|美金|港元|港币|人民币|元|块|USD|HKD|CNY)",
        text,
        re.IGNORECASE,
    )
    if total_match and not per_share_match:
        gross = _scaled_amount(total_match.group(1), total_match.group(2))

    amount_basis = "per_share" if per_share is not None else "total"
    quantity = _to_float(selected.get("quantity") if selected else slots.get("quantity"))
    if amount_basis == "per_share" and per_share is not None and quantity > 0:
        gross = per_share * quantity
    tax = _to_float(slots.get("tax"))
    tax_match = re.search(r"(?:税费|预扣税|扣税|税)\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)\s*(万)?", text)
    if tax_match:
        tax = _scaled_amount(tax_match.group(1), tax_match.group(2)) or 0.0
    net_amount = _to_float(slots.get("net_amount")) if slots.get("net_amount") is not None else None
    if net_amount is None and gross is not None:
        net_amount = gross - tax
    fx_rate = _to_float(slots.get("fx_rate") or selected.get("fx_rate"))
    if fx_rate <= 0:
        fx_rate = _latest_asset_fx(currency, 1.0) if currency != "CNY" else 1.0
    return {
        "payment_date": _command_payment_date(text, slots.get("payment_date")),
        "asset_code": str(selected.get("asset_code") or slots.get("asset_code") or entities.get("asset_code") or "").upper(),
        "asset_name": str(selected.get("asset_name") or slots.get("asset_name") or entities.get("asset_name") or ""),
        "asset_type": str(selected.get("asset_type") or slots.get("asset_type") or ""),
        "market": str(selected.get("market") or slots.get("market") or ""),
        "currency": currency,
        "amount_basis": amount_basis,
        "per_share_amount": per_share,
        "quantity": quantity if quantity > 0 else None,
        "gross_amount": gross,
        "tax": tax,
        "net_amount": net_amount,
        "fx_rate": fx_rate,
        "notes": str(slots.get("notes") or ""),
    }


def _dividend_preview(draft: Dict[str, Any]) -> Dict[str, Any]:
    amount_basis = str(draft.get("amount_basis") or "total")
    per_share = _to_float(draft.get("per_share_amount"))
    quantity = _to_float(draft.get("quantity"))
    gross = _to_float(draft.get("gross_amount"))
    tax = _to_float(draft.get("tax"))
    fx_rate = _to_float(draft.get("fx_rate")) or 1.0
    if amount_basis == "per_share" and per_share > 0 and quantity > 0:
        gross = per_share * quantity
        draft["gross_amount"] = round(gross, 8)
    net = gross - tax
    draft["net_amount"] = round(net, 8)
    missing_fields = []
    warnings = []
    if not str(draft.get("asset_code") or "").strip():
        missing_fields.append("资产")
    if not str(draft.get("payment_date") or "").strip():
        missing_fields.append("到账日期")
    if amount_basis == "per_share":
        if per_share <= 0:
            missing_fields.append("每股/每份分红")
        if quantity <= 0:
            missing_fields.append("分红对应持有数量")
    elif gross <= 0:
        missing_fields.append("分红总额")
    if tax < 0 or net < 0:
        warnings.append("税费不能为负数且不能超过分红总额")
    if fx_rate <= 0:
        missing_fields.append("到账日汇率")
    return {
        "amount_basis": amount_basis,
        "per_share_amount": round(per_share, 8) if per_share else None,
        "quantity": round(quantity, 8) if quantity else None,
        "gross_local": round(gross, 8),
        "tax_local": round(tax, 8),
        "net_local": round(net, 8),
        "currency": str(draft.get("currency") or "CNY").upper(),
        "fx_rate": round(fx_rate, 8),
        "gross_cny": round(gross * fx_rate, 2),
        "tax_cny": round(tax * fx_rate, 2),
        "net_cny": round(net * fx_rate, 2),
        "warnings": warnings,
        "missing_fields": missing_fields,
        "can_execute": not warnings and not missing_fields,
    }


def _command_preview_for(command: Dict[str, Any]) -> Dict[str, Any]:
    if command.get("intent") == "holding.fund_redemption.create":
        return _fund_redemption_preview(command["draft"])
    if command.get("intent") == "holding.position.reconcile":
        return _position_reconciliation_preview(command["draft"])
    if command.get("intent") == "portfolio.adjustment.batch":
        return _portfolio_adjustment_preview(command["draft"])
    if command.get("intent") == "cashflow.dividend.create":
        return _dividend_preview(command["draft"])
    if command.get("intent") in {"cashflow.interest.create", "cashflow.external.create"}:
        return _generic_cashflow_preview(command["draft"])
    return _command_preview(command["draft"])


def _generic_cashflow_preview(draft: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(draft.get("type") or "").lower()
    amount = _to_float(draft.get("amount"))
    tax = _to_float(draft.get("tax"))
    fx_rate = _to_float(draft.get("fx_rate")) or (1.0 if str(draft.get("currency") or "CNY").upper() == "CNY" else 0.0)
    missing_fields = []
    if kind not in {"interest", "deposit", "withdrawal"}:
        missing_fields.append("现金流类型")
    if not str(draft.get("date") or ""):
        missing_fields.append("到账日期")
    if amount <= 0:
        missing_fields.append("金额")
    if fx_rate <= 0:
        missing_fields.append("到账日汇率")
    warnings = []
    if tax < 0 or tax > amount:
        warnings.append("税费不能为负数且不能超过金额")
    net = amount - tax
    return {
        "type": kind, "gross_local": round(amount, 8), "tax_local": round(tax, 8),
        "net_local": round(net, 8), "currency": str(draft.get("currency") or "CNY").upper(),
        "fx_rate": round(fx_rate, 8), "gross_cny": round(amount * fx_rate, 2),
        "tax_cny": round(tax * fx_rate, 2), "net_cny": round(net * fx_rate, 2),
        "missing_fields": missing_fields, "warnings": warnings, "can_execute": not missing_fields and not warnings,
    }


def _persist_generic_cashflow(draft: Dict[str, Any], source_id: str = "") -> Dict[str, Any]:
    preview = _generic_cashflow_preview(draft)
    if not preview["can_execute"]:
        raise HTTPException(status_code=400, detail="；".join(preview["missing_fields"] + preview["warnings"]))
    uid = str(draft.get("uid") or uuid.uuid4())
    row = {
        "uid": uid, "date": str(draft["date"]), "type": str(draft["type"]).lower(),
        "asset_code": str(draft.get("asset_code") or draft.get("account_code") or "").upper(),
        "asset_name": str(draft.get("asset_name") or ""), "asset_type": "", "market": "",
        "currency": preview["currency"], "amount_basis": "total", "per_share_amount": None, "quantity": None,
        "gross_local": preview["gross_local"], "tax_local": preview["tax_local"], "net_local": preview["net_local"],
        "fx_rate": preview["fx_rate"], "gross_cny": preview["gross_cny"], "tax_cny": preview["tax_cny"],
        "net_cny": preview["net_cny"], "amount_cny": preview["net_cny"], "status": "received",
        "source_type": "natural_language", "source_id": source_id, "notes": str(draft.get("notes") or ""),
    }
    storage_mgr._append_csv_safe(storage_mgr.cashflows_path, pd.DataFrame([row]), unique_cols=["uid"])
    return {"status": "success", "data": row}


def _portfolio_adjustment_preview(draft: Dict[str, Any]) -> Dict[str, Any]:
    as_of = str(draft.get("as_of") or "")
    source_code = str(draft.get("source_asset_code") or "").strip().upper()
    positions = draft.get("positions") if isinstance(draft.get("positions"), list) else []
    cash_balances = draft.get("cash_balances") if isinstance(draft.get("cash_balances"), list) else []
    dividends = draft.get("dividends") if isinstance(draft.get("dividends"), list) else []
    missing_fields: List[str] = []
    warnings: List[str] = []
    try:
        date.fromisoformat(as_of)
    except ValueError:
        missing_fields.append("有效的调整日期")
    source_asset = next(
        (item for item in get_assets(include_hidden=True) if str(item.get("asset_code") or "").upper() == source_code),
        None,
    )
    if not source_code or source_asset is None:
        missing_fields.append("可唯一识别的源资产")
    if not positions:
        missing_fields.append("至少一个目标持仓")
    if not cash_balances:
        missing_fields.append("至少一个最终现金余额")

    position_rows = []
    for index, item in enumerate(positions):
        row = dict(item) if isinstance(item, dict) else {}
        quantity = _to_float(row.get("quantity"))
        cost_price = _to_float(row.get("cost_price"))
        valuation_price = _to_float(row.get("valuation_price"))
        required = ["asset_code", "asset_name", "asset_type", "layer", "market", "currency"]
        absent = [key for key in required if not str(row.get(key) or "").strip()]
        if absent or quantity <= 0 or cost_price <= 0 or valuation_price <= 0:
            missing_fields.append(f"positions[{index}]完整资产、数量、成本价和估值价")
        position_rows.append({
            "asset_code": str(row.get("asset_code") or "").upper(),
            "asset_name": str(row.get("asset_name") or ""),
            "layer": str(row.get("layer") or ""),
            "currency": str(row.get("currency") or "").upper(),
            "quantity": quantity,
            "cost_price": cost_price,
            "valuation_price": valuation_price,
            "cost_local": round(quantity * cost_price, 6),
            "value_local": round(quantity * valuation_price, 6),
            "unrealized_local": round(quantity * (valuation_price - cost_price), 6),
        })

    cash_rows = []
    seen_accounts = set()
    for index, item in enumerate(cash_balances):
        row = dict(item) if isinstance(item, dict) else {}
        account_code = str(row.get("account_code") or "").strip().upper()
        currency = str(row.get("currency") or "").strip().upper()
        amount = _to_float(row.get("amount"))
        mode = str(row.get("mode") or "set").lower()
        if not account_code or not str(row.get("account_name") or "").strip() or not str(row.get("layer") or "").strip() or not currency or amount < 0 or mode != "set":
            missing_fields.append(f"cash_balances[{index}]完整账户、层级、币种、非负最终余额和mode=set")
        if account_code in seen_accounts:
            warnings.append(f"现金账户代码重复：{account_code}")
        seen_accounts.add(account_code)
        cash_rows.append({
            "account_code": account_code,
            "account_name": str(row.get("account_name") or ""),
            "layer": str(row.get("layer") or ""),
            "currency": currency,
            "amount": amount,
            "mode": mode,
        })

    dividend_rows = []
    for index, item in enumerate(dividends):
        row = dict(item) if isinstance(item, dict) else {}
        gross = _to_float(row.get("gross_amount"))
        tax = _to_float(row.get("tax"))
        try:
            date.fromisoformat(str(row.get("date") or ""))
        except ValueError:
            missing_fields.append(f"dividends[{index}]有效日期")
        if not str(row.get("asset_code") or "").strip() or not str(row.get("currency") or "").strip() or gross <= 0:
            missing_fields.append(f"dividends[{index}]资产、币种和税前总额")
        if tax < 0 or tax > gross:
            warnings.append(f"dividends[{index}]税额必须在0和税前总额之间")
        dividend_rows.append({
            "date": str(row.get("date") or ""),
            "asset_code": str(row.get("asset_code") or "").upper(),
            "currency": str(row.get("currency") or "").upper(),
            "gross_amount": gross,
            "tax": tax,
            "net_amount": round(gross - tax, 8),
        })
    return {
        "type": "portfolio_adjustment_batch",
        "as_of": as_of,
        "source_asset": source_asset or {},
        "archive_source": bool(draft.get("archive_source", True)),
        "positions": position_rows,
        "cash_balances": cash_rows,
        "dividends": dividend_rows,
        "missing_fields": list(dict.fromkeys(missing_fields)),
        "warnings": warnings,
        "can_execute": not missing_fields and not warnings,
    }


def _persist_portfolio_adjustment_batch(draft: Dict[str, Any], source_id: str) -> Dict[str, Any]:
    preview = _portfolio_adjustment_preview(draft)
    if not preview["can_execute"]:
        raise HTTPException(status_code=400, detail="；".join(preview["missing_fields"] + preview["warnings"]))
    before_state = _capture_portfolio_adjustment_state()
    storage_mgr._backup()
    try:
        as_of = str(draft["as_of"])
        valuation_rows = []
        trades = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
        for item in draft["positions"]:
            code = str(item["asset_code"]).strip().upper()
            currency = str(item["currency"]).upper()
            quantity = _to_float(item["quantity"])
            cost_price = _to_float(item["cost_price"])
            valuation_price = _to_float(item["valuation_price"])
            fx_rate = _latest_asset_fx(currency, 1.0 if currency == "CNY" else 0.0)
            if fx_rate <= 0:
                raise HTTPException(status_code=400, detail=f"无法取得 {currency}/CNY 汇率")
            reset_uid = f"asset-reset-{code}"
            if not trades.empty and "uid" in trades.columns:
                trades = trades[trades["uid"].astype(str) != reset_uid]
            gross_local = round(quantity * cost_price, 6)
            trades = pd.concat([trades, pd.DataFrame([{
                "uid": reset_uid, "date": as_of, "asset_code": code,
                "asset_name": str(item["asset_name"]), "market": str(item["market"]),
                "currency": currency, "side": "RESET", "quantity": quantity,
                "price": cost_price, "fee": 0.0, "tax": 0.0, "fee_source": "none",
                "fx_rate": fx_rate, "gross_local": gross_local, "net_local": gross_local,
                "gross_cny": round(gross_local * fx_rate, 2), "net_cny": round(gross_local * fx_rate, 2),
                "source_type": "portfolio_adjustment", "source_id": source_id,
                "notes": str(draft.get("notes") or "asset split position reset"),
            }])], ignore_index=True)
            valuation_rows.append({
                "uid": f"portfolio-adjustment-{code}", "date": as_of, "asset_code": code,
                "asset_name": str(item["asset_name"]), "asset_type": str(item["asset_type"]),
                "layer": str(item["layer"]), "market": str(item["market"]), "currency": currency,
                "quantity": quantity, "price": valuation_price, "fx_rate": fx_rate,
                "value_cny": round(quantity * valuation_price * fx_rate, 2),
            })

        for item in draft["cash_balances"]:
            code = str(item["account_code"]).strip().upper()
            currency = str(item["currency"]).upper()
            amount = _to_float(item["amount"])
            fx_rate = _latest_asset_fx(currency, 1.0 if currency == "CNY" else 0.0)
            if fx_rate <= 0:
                raise HTTPException(status_code=400, detail=f"无法取得 {currency}/CNY 汇率")
            valuation_rows.append({
                "uid": f"portfolio-adjustment-{code}", "date": as_of, "asset_code": code,
                "asset_name": str(item["account_name"]), "asset_type": "现金 (Cash)",
                "layer": str(item["layer"]), "market": "现金", "currency": currency,
                "quantity": amount, "price": 1.0, "fx_rate": fx_rate,
                "value_cny": round(amount * fx_rate, 2),
            })

        trades.to_csv(storage_mgr.trades_path, index=False)
        storage_mgr.save_valuations(pd.DataFrame(valuation_rows))
        dividend_results = []
        for index, item in enumerate(draft.get("dividends") or []):
            gross = _to_float(item["gross_amount"])
            tax = _to_float(item.get("tax"))
            currency = str(item["currency"]).upper()
            fx_rate = _to_float(item.get("fx_rate"))
            if fx_rate <= 0 and currency == "CNY":
                fx_rate = 1.0
            if fx_rate <= 0:
                historical_fx = _fetch_fx_rate(
                    currency, "CNY", as_of=date.fromisoformat(str(item["date"])), refresh=False
                )
                fx_rate = _to_float(historical_fx.get("rate")) if historical_fx.get("ok") else 0.0
            if fx_rate <= 0:
                fx_rate = _latest_asset_fx(currency, 0.0)
            if fx_rate <= 0:
                raise HTTPException(status_code=400, detail=f"无法取得 {item['date']} 的 {currency}/CNY 汇率")
            dividend_results.append(add_dividend(DividendEntry(
                uid=f"portfolio-adjustment-dividend-{source_id}-{index}",
                payment_date=str(item["date"]), asset_code=str(item["asset_code"]).upper(),
                asset_name=str(item.get("asset_name") or ""), asset_type="基金", market="场外基金",
                currency=currency, amount_basis="total", gross_amount=gross,
                tax=tax, net_amount=gross - tax, fx_rate=fx_rate,
                notes=str(item.get("notes") or draft.get("notes") or "DBS资产拆分补记分红"),
                source_type="natural_language_batch", source_id=source_id,
            ))["data"])
        if bool(draft.get("archive_source", True)):
            _set_asset_visibility(str(draft["source_asset_code"]).upper(), "ARCHIVED", f"split by command {source_id}")
        after_state = _capture_portfolio_adjustment_state()
        _record_trade_action(f"portfolio adjustment split {draft['source_asset_code']}", before_state, after_state)
        return {
            "status": "success", "source_asset_code": str(draft["source_asset_code"]).upper(),
            "valuation_rows": valuation_rows, "dividends": dividend_results,
            "source_archived": bool(draft.get("archive_source", True)),
        }
    except Exception:
        _restore_trade_state(before_state)
        raise


def _position_reconciliation_preview(draft: Dict[str, Any]) -> Dict[str, Any]:
    as_of = str(draft.get("as_of") or "")
    code = str(draft.get("asset_code") or "").strip().upper()
    asset = next(
        (item for item in get_assets(include_hidden=True) if _asset_code_matches(item.get("asset_code"), code)),
        None,
    )
    missing_fields: List[str] = []
    warnings: List[str] = []
    try:
        date.fromisoformat(as_of)
    except ValueError:
        missing_fields.append("有效的归属或调整日期")
    if asset is None:
        missing_fields.append("现有持仓资产")
        asset = {}
    current_quantity = _to_float(asset.get("quantity"))
    target_quantity = _to_float(draft.get("target_quantity"))
    delta_quantity = round(target_quantity - current_quantity, 8)
    event_type = str(draft.get("event_type") or "").lower()
    if target_quantity <= 0:
        missing_fields.append("大于0的最终总股数")
    if event_type not in {"vesting", "transfer_in", "position_correction"}:
        missing_fields.append("有效的持仓变动类型")
    if event_type in {"vesting", "transfer_in"} and delta_quantity <= 0:
        warnings.append("归属或转入后的总股数必须大于当前持仓")
    price_spec = draft.get("cost_price_spec") if isinstance(draft.get("cost_price_spec"), dict) else {}
    price_type = str(price_spec.get("type") or "latest_valuation")
    if price_type == "explicit":
        cost_price = _to_float(price_spec.get("price"))
    else:
        cost_price = _to_float(asset.get("price"))
    valuation_price = _to_float(asset.get("price"))
    if cost_price <= 0:
        missing_fields.append("当天成本价")
    if valuation_price <= 0:
        missing_fields.append("当前估值价")
    currency = str(asset.get("currency") or "").upper()
    trade_position_quantity = _trade_position_quantity(code)
    return {
        "type": "position_reconciliation",
        "as_of": as_of,
        "asset_code": code,
        "asset_name": str(asset.get("asset_name") or ""),
        "asset_type": str(asset.get("asset_type") or ""),
        "layer": str(asset.get("layer") or ""),
        "market": str(asset.get("market") or ""),
        "currency": currency,
        "event_type": event_type,
        "current_quantity": current_quantity,
        "current_as_of": str(asset.get("date") or as_of),
        "target_quantity": target_quantity,
        "delta_quantity": delta_quantity,
        "trade_position_quantity": trade_position_quantity,
        "baseline_required": abs(trade_position_quantity - current_quantity) > 1e-8,
        "cost_price": cost_price,
        "valuation_price": valuation_price,
        "incremental_cost_local": round(max(delta_quantity, 0.0) * cost_price, 6),
        "target_value_local": round(target_quantity * valuation_price, 6),
        "fx_rate": _to_float(asset.get("fx_rate")),
        "missing_fields": list(dict.fromkeys(missing_fields)),
        "warnings": warnings,
        "can_execute": not missing_fields and not warnings,
    }


def _persist_position_reconciliation(draft: Dict[str, Any], source_id: str) -> Dict[str, Any]:
    preview = _position_reconciliation_preview(draft)
    if not preview["can_execute"]:
        raise HTTPException(status_code=400, detail="；".join(preview["missing_fields"] + preview["warnings"]))
    before_state = _capture_trade_state()
    storage_mgr._backup()
    try:
        code = preview["asset_code"]
        delta = _to_float(preview["delta_quantity"])
        cost_price = _to_float(preview["cost_price"])
        fx_rate = _to_float(preview["fx_rate"]) or _latest_asset_fx(preview["currency"], 1.0 if preview["currency"] == "CNY" else 0.0)
        if fx_rate <= 0:
            raise HTTPException(status_code=400, detail=f"无法取得 {preview['currency']}/CNY 汇率")
        trades = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
        if preview["baseline_required"]:
            reset_uid = f"asset-reset-{code}"
            if not trades.empty:
                trades = trades[trades["uid"].astype(str) != reset_uid]
            baseline_quantity = _to_float(preview["current_quantity"])
            baseline_price = _to_float(preview["valuation_price"])
            baseline_gross = round(baseline_quantity * baseline_price, 6)
            reset_row = {
                "uid": reset_uid, "date": preview["current_as_of"], "asset_code": code,
                "asset_name": preview["asset_name"], "market": preview["market"],
                "currency": preview["currency"], "side": "RESET", "quantity": baseline_quantity,
                "price": baseline_price, "fee": 0.0, "tax": 0.0, "fee_source": "none",
                "fx_rate": fx_rate, "gross_local": baseline_gross, "net_local": baseline_gross,
                "gross_cny": round(baseline_gross * fx_rate, 2),
                "net_cny": round(baseline_gross * fx_rate, 2),
                "source_type": "asset_reset", "source_id": code,
                "notes": "position baseline created before balance reconciliation",
            }
            trades = pd.concat([trades, pd.DataFrame([reset_row])], ignore_index=True)
        event_uid = f"position-reconcile-{source_id}"
        gross_local = round(abs(delta) * cost_price, 6)
        side = "BUY" if delta > 0 else "SELL"
        note = str(draft.get("notes") or f"position reconciled to {preview['target_quantity']}").strip()
        marker = f"[自然语言指令:{source_id}]"
        if marker not in note:
            note = f"{note} {marker}".strip()
        trade_row = {
            "uid": event_uid, "date": preview["as_of"], "asset_code": code,
            "asset_name": preview["asset_name"], "market": preview["market"],
            "currency": preview["currency"], "side": side, "quantity": abs(delta),
            "price": cost_price, "fee": 0.0, "tax": 0.0, "fee_source": "none",
            "fx_rate": fx_rate, "gross_local": gross_local, "net_local": gross_local,
            "gross_cny": round(gross_local * fx_rate, 2), "net_cny": round(gross_local * fx_rate, 2),
            "source_type": "stock_vesting" if preview["event_type"] == "vesting" else preview["event_type"],
            "source_id": source_id,
            "notes": note,
        }
        trades = pd.concat([trades, pd.DataFrame([trade_row])], ignore_index=True)
        trades.to_csv(storage_mgr.trades_path, index=False)
        existing = next(
            item for item in get_assets(include_hidden=True)
            if _asset_code_matches(item.get("asset_code"), code)
        )
        valuation_row = {
            "uid": existing.get("uid") or f"position-reconcile-{code}",
            "date": preview["as_of"], "asset_code": code, "asset_name": preview["asset_name"],
            "asset_type": preview["asset_type"], "layer": preview["layer"], "market": preview["market"],
            "currency": preview["currency"], "quantity": preview["target_quantity"],
            "price": preview["valuation_price"], "fx_rate": fx_rate,
            "value_cny": round(preview["target_quantity"] * preview["valuation_price"] * fx_rate, 2),
        }
        storage_mgr.save_valuations(pd.DataFrame([valuation_row]))
        after_state = _capture_trade_state()
        _record_trade_action(f"position reconcile {code} to {preview['target_quantity']}", before_state, after_state)
        return {"status": "success", "trade": trade_row, "valuation": valuation_row, "preview": preview}
    except Exception:
        _restore_trade_state(before_state)
        raise


def _fund_redemption_preview(draft: Dict[str, Any]) -> Dict[str, Any]:
    trade_date = str(draft.get("date") or "")
    code = str(draft.get("asset_code") or "").strip().upper()
    asset = next(
        (item for item in get_assets(include_hidden=True) if _asset_code_matches(item.get("asset_code"), code)),
        None,
    )
    missing_fields: List[str] = []
    warnings: List[str] = []
    try:
        date.fromisoformat(trade_date)
    except ValueError:
        missing_fields.append("有效的操作日期")
    if asset is None:
        missing_fields.append("现有基金持仓")
        asset = {}
    current_quantity = _to_float(asset.get("quantity"))
    quantity = _to_float(draft.get("quantity"))
    nav = _to_float(draft.get("nav"))
    fee = _to_float(draft.get("fee"))
    tax = _to_float(draft.get("tax"))
    if quantity <= 0:
        missing_fields.append("大于0的卖出份额")
    if nav <= 0:
        missing_fields.append("大于0的成交净值")
    if quantity > current_quantity + 1e-8:
        warnings.append(f"卖出份额超过当前持仓 {current_quantity:g} 份")
    if fee < 0 or tax < 0:
        warnings.append("费用和税费不能为负数")
    trades = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    duplicate = False
    if not trades.empty:
        for row in trades.fillna("").to_dict(orient="records"):
            if (
                _asset_code_matches(row.get("asset_code"), code)
                and str(row.get("date") or "") == trade_date
                and str(row.get("side") or "").upper() == "SELL"
                and abs(_to_float(row.get("quantity")) - quantity) < 1e-8
                and abs(_to_float(row.get("price")) - nav) < 1e-8
            ):
                duplicate = True
                break
    if duplicate:
        warnings.append("相同日期、份额和净值的基金卖出记录已存在")
    gross = round(quantity * nav, 6)
    return {
        "type": "fund_redemption", "date": trade_date,
        "asset_code": code, "asset_name": str(asset.get("asset_name") or ""),
        "asset_type": str(asset.get("asset_type") or ""), "layer": str(asset.get("layer") or ""),
        "market": str(asset.get("market") or ""), "currency": str(asset.get("currency") or "CNY").upper(),
        "current_quantity": current_quantity, "quantity": quantity,
        "remaining_quantity": round(current_quantity - quantity, 8),
        "nav": nav, "gross_local": gross, "fee": fee, "tax": tax,
        "net_local": round(gross - fee - tax, 6),
        "baseline_required": _trade_position_quantity(code) <= 0,
        "missing_fields": list(dict.fromkeys(missing_fields)), "warnings": warnings,
        "can_execute": not missing_fields and not warnings,
    }


def _persist_fund_redemption(draft: Dict[str, Any], source_id: str) -> Dict[str, Any]:
    preview = _fund_redemption_preview(draft)
    if not preview["can_execute"]:
        raise HTTPException(status_code=400, detail="；".join(preview["missing_fields"] + preview["warnings"]))
    before_state = _capture_trade_state()
    storage_mgr._backup()
    try:
        code = preview["asset_code"]
        trade_day = date.fromisoformat(preview["date"])
        valuations = storage_mgr._read_csv_safe(storage_mgr.valuations_path, [
            "uid", "date", "asset_code", "asset_name", "asset_type", "layer", "market", "currency",
            "quantity", "price", "fx_rate", "value_cny",
        ])
        code_mask = valuations["asset_code"].map(lambda value: _asset_code_matches(value, code))
        asset_history = valuations[code_mask].copy()
        asset_history["_date"] = pd.to_datetime(asset_history["date"], errors="coerce").dt.date
        pre_rows = asset_history[asset_history["_date"] < trade_day].sort_values("_date")
        baseline = (pre_rows.iloc[-1] if not pre_rows.empty else asset_history.sort_values("_date").iloc[0]).to_dict()
        fx_rate = _to_float(baseline.get("fx_rate")) or 1.0

        trades = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
        if preview["baseline_required"]:
            reset_uid = f"asset-reset-{code}"
            if not trades.empty:
                trades = trades[trades["uid"].astype(str) != reset_uid]
            baseline_quantity = preview["current_quantity"]
            baseline_price = _to_float(baseline.get("price"))
            baseline_gross = round(baseline_quantity * baseline_price, 6)
            reset_row = {
                "uid": reset_uid, "date": str(baseline.get("date") or preview["date"]),
                "asset_code": code, "asset_name": preview["asset_name"], "market": preview["market"],
                "currency": preview["currency"], "side": "RESET", "quantity": baseline_quantity,
                "price": baseline_price, "fee": 0.0, "tax": 0.0, "fee_source": "none",
                "fx_rate": fx_rate, "gross_local": baseline_gross, "net_local": baseline_gross,
                "gross_cny": round(baseline_gross * fx_rate, 2), "net_cny": round(baseline_gross * fx_rate, 2),
                "source_type": "asset_reset", "source_id": code,
                "notes": "position baseline created for historical fund redemption",
            }
            trades = pd.concat([trades, pd.DataFrame([reset_row])], ignore_index=True)

        sell_uid = f"fund-redemption-{source_id}"
        note = str(draft.get("notes") or "基金赎回").strip()
        marker = f"[自然语言指令:{source_id}]"
        if marker not in note:
            note = f"{note} {marker}".strip()
        sell_row = {
            "uid": sell_uid, "date": preview["date"], "asset_code": code,
            "asset_name": preview["asset_name"], "market": preview["market"], "currency": preview["currency"],
            "side": "SELL", "quantity": preview["quantity"], "price": preview["nav"],
            "fee": preview["fee"], "tax": preview["tax"],
            "fee_source": "manual" if preview["fee"] or preview["tax"] else "none", "fx_rate": fx_rate,
            "gross_local": preview["gross_local"], "net_local": preview["net_local"],
            "gross_cny": round(preview["gross_local"] * fx_rate, 2),
            "net_cny": round(preview["net_local"] * fx_rate, 2),
            "source_type": "fund_redemption", "source_id": source_id,
            "notes": note,
        }
        trades = pd.concat([trades, pd.DataFrame([sell_row])], ignore_index=True)
        trades.to_csv(storage_mgr.trades_path, index=False)

        valuation_dates = pd.to_datetime(valuations["date"], errors="coerce").dt.date
        affected = code_mask & valuation_dates.map(lambda value: pd.notna(value) and value >= trade_day)
        valuations.loc[affected, "quantity"] = preview["remaining_quantity"]
        valuations.loc[affected, "value_cny"] = (
            pd.to_numeric(valuations.loc[affected, "price"], errors="coerce").fillna(0.0)
            * pd.to_numeric(valuations.loc[affected, "fx_rate"], errors="coerce").fillna(1.0)
            * preview["remaining_quantity"]
        ).round(2)
        if not ((code_mask) & (valuations["date"].astype(str) == preview["date"])).any():
            sale_valuation = {
                "uid": baseline.get("uid") or f"fund-redemption-{code}", "date": preview["date"],
                "asset_code": code, "asset_name": preview["asset_name"], "asset_type": preview["asset_type"],
                "layer": preview["layer"], "market": preview["market"], "currency": preview["currency"],
                "quantity": preview["remaining_quantity"], "price": preview["nav"], "fx_rate": fx_rate,
                "value_cny": round(preview["remaining_quantity"] * preview["nav"] * fx_rate, 2),
            }
            valuations = pd.concat([valuations, pd.DataFrame([sale_valuation])], ignore_index=True)
        valuations = valuations.sort_values("date", kind="mergesort")
        valuations.to_csv(storage_mgr.valuations_path, index=False)
        if preview["remaining_quantity"] <= 1e-8:
            _set_asset_visibility(code, "ARCHIVED", "auto archived after position closed")
        after_state = _capture_trade_state()
        _record_trade_action(f"fund redemption {code} {preview['quantity']}", before_state, after_state)
        return {"status": "success", "trade": sell_row, "preview": preview}
    except Exception:
        _restore_trade_state(before_state)
        raise


def _create_copilot_pending_draft(kind: str, incoming: Dict[str, Any], source_ref: str = "") -> Dict[str, Any]:
    draft = dict(incoming or {})
    intent = ""
    if kind == "fund_redemption":
        asset_token = str(draft.get("asset_code") or "").strip()
        alias = {"中银天添": "ZY030203", "中银天添-FOF": "ZY030203"}
        draft = {
            "date": str(draft.get("date") or date.today().isoformat()),
            "asset_code": alias.get(asset_token, asset_token).upper(),
            "quantity": draft.get("quantity"), "nav": draft.get("nav"),
            "fee": _to_float(draft.get("fee")), "tax": _to_float(draft.get("tax")),
            "notes": str(draft.get("notes") or ""),
        }
        intent = "holding.fund_redemption.create"
    elif kind == "position_reconciliation":
        asset_token = str(draft.get("asset_code") or "").strip()
        alias = {"腾讯": "0700", "腾讯股票": "0700", "腾讯控股": "0700"}
        resolved_code = alias.get(asset_token, asset_token).upper()
        draft = {
            "as_of": str(draft.get("as_of") or date.today().isoformat()),
            "asset_code": resolved_code,
            "target_quantity": draft.get("target_quantity"),
            "event_type": str(draft.get("event_type") or "position_correction").lower(),
            "cost_price_spec": dict(draft.get("cost_price_spec") or {"type": "latest_valuation"}),
            "notes": str(draft.get("notes") or ""),
        }
        intent = "holding.position.reconcile"
    elif kind == "portfolio_adjustment":
        draft = {
            "as_of": str(draft.get("as_of") or date.today().isoformat()),
            "source_asset_code": str(draft.get("source_asset_code") or "").strip().upper(),
            "positions": [dict(item) for item in (draft.get("positions") or []) if isinstance(item, dict)],
            "cash_balances": [dict(item) for item in (draft.get("cash_balances") or []) if isinstance(item, dict)],
            "dividends": [dict(item) for item in (draft.get("dividends") or []) if isinstance(item, dict)],
            "archive_source": bool(draft.get("archive_source", True)),
            "notes": str(draft.get("notes") or ""),
        }
        intent = "portfolio.adjustment.batch"
    elif kind == "trade":
        asset = _resolve_command_asset(str(draft.get("asset_code") or ""))
        for key in ("asset_name", "market", "currency"):
            if str(draft.get(key) or "").strip():
                asset[key] = str(draft[key]).strip()
        quantity = draft.get("quantity")
        if str(quantity or "").strip().upper() in {"ALL", "全部", "所有", "清仓"}:
            quantity = _trade_position_quantity(asset["asset_code"])
        side = str(draft.get("side") or "").upper()
        settlement_account = str(draft.get("settlement_account") or "").strip().upper()
        if not settlement_account and side == "SELL":
            settlement_account = BROKER_CASH_ACCOUNTS.get(
                str(asset.get("currency") or "CNY").upper(), {}
            ).get("asset_code", "")
        normalized = {
            "trade_date": str(draft.get("trade_date") or draft.get("date") or date.today().isoformat()),
            **asset,
            "side": side,
            "quantity": quantity, "price": draft.get("price"),
            "fee": _to_float(draft.get("fee")), "tax": _to_float(draft.get("tax")),
            "settlement_account": settlement_account,
            "notes": str(draft.get("notes") or ""),
        }
        if draft.get("currency"):
            normalized["currency"] = str(draft["currency"]).upper()
        draft, intent = normalized, "trade.create"
    elif kind == "dividend":
        asset = _resolve_command_asset(str(draft.get("asset_code") or ""))
        currency = str(draft.get("currency") or asset.get("currency") or "CNY").upper()
        quantity = draft.get("quantity")
        if quantity is None and draft.get("per_share_amount") is not None:
            quantity = _trade_position_quantity(asset["asset_code"])
            if quantity <= 0:
                current_asset = next((item for item in get_assets() if str(item.get("asset_code") or "").upper() == asset["asset_code"]), {})
                quantity = current_asset.get("quantity")
        gross = draft.get("gross_amount")
        if gross is None and draft.get("per_share_amount") is not None and quantity is not None:
            gross = _to_float(draft.get("per_share_amount")) * _to_float(quantity)
        fx_rate = _to_float(draft.get("fx_rate")) or _latest_asset_fx(currency, 1.0 if currency == "CNY" else 0.0)
        tax = _to_float(draft.get("tax"))
        draft = {
            "payment_date": str(draft.get("date") or date.today().isoformat()), **asset,
            "asset_type": str(draft.get("asset_type") or ""), "amount_basis": str(draft.get("amount_basis") or ("per_share" if draft.get("per_share_amount") is not None else "total")),
            "per_share_amount": draft.get("per_share_amount"), "quantity": quantity,
            "gross_amount": _to_float(gross), "tax": tax, "net_amount": max(_to_float(gross) - tax, 0.0),
            "currency": currency, "fx_rate": fx_rate, "notes": str(draft.get("notes") or ""),
        }
        intent = "cashflow.dividend.create"
    else:
        draft["type"] = "interest" if kind == "interest" else str(draft.get("cashflow_type") or draft.get("type") or "").lower()
        draft["date"] = str(draft.get("date") or date.today().isoformat())
        draft["currency"] = str(draft.get("currency") or "CNY").upper()
        if not draft.get("fx_rate"):
            draft["fx_rate"] = _latest_asset_fx(draft["currency"], 1.0 if draft["currency"] == "CNY" else 0.0)
        intent = "cashflow.interest.create" if kind == "interest" else "cashflow.external.create"
    now = datetime.now()
    command_id = str(uuid.uuid4())
    command = {
        "command_id": command_id, "intent": intent, "recognized_intent": intent,
        "recognition": {"source": "strict_action", "scenario_result_ref": source_ref},
        "original_text": "", "status": "PENDING_CONFIRMATION", "version": 1, "draft": draft,
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": (now + timedelta(minutes=COMMAND_TTL_MINUTES)).isoformat(timespec="seconds"),
        "data_mode": _active_data_mode,
    }
    command["preview"] = _command_preview_for(command)
    with _command_lock:
        _pending_commands[command_id] = command
    return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "command": _public_command(command), "command_id": command_id}


def _copilot_action_context() -> Dict[str, Any]:
    return {
        "draft_creator": _create_copilot_pending_draft,
        "command_confirmer": lambda command_id, expected_version: confirm_natural_language_command(
            command_id, CommandConfirmRequest(expected_version=expected_version)
        ),
    }


def _matches_asset_query(asset: Dict[str, Any], query: Dict[str, Any]) -> bool:
    risk_level = str(query.get("risk_level") or "").lower()
    layer = str(asset.get("layer") or "")
    if risk_level == "low" and not ("第一" in layer or "第二" in layer):
        return False
    if risk_level == "high" and "第三" not in layer:
        return False
    if query.get("layer") and str(query["layer"]) not in layer:
        return False
    if query.get("market") and str(query["market"]).lower() not in str(asset.get("market") or "").lower():
        return False
    if query.get("currency") and str(query["currency"]).upper() != str(asset.get("currency") or "").upper():
        return False
    code = query.get("asset_code")
    if code and str(code).upper() != str(asset.get("asset_code") or "").upper():
        return False
    return True


def _answer_asset_intent(recognition: Dict[str, Any]) -> Dict[str, Any]:
    query = recognition.get("query") if isinstance(recognition.get("query"), dict) else {}
    assets = get_assets()
    if recognition.get("flow") == "query_asset_price":
        resolution = recognition.get("asset_resolution") or {}
        selected_asset = resolution.get("selected") or {}
        code = str(selected_asset.get("asset_code") or query.get("asset_code") or "").upper()
        portfolio_asset = next((item for item in assets if str(item.get("asset_code") or "").upper() == code), {})
        market = str(selected_asset.get("market") or portfolio_asset.get("market") or "")
        currency = str(selected_asset.get("currency") or portfolio_asset.get("currency") or "CNY").upper()
        fallback_price = _to_float(portfolio_asset.get("price"))
        price = _latest_asset_price(code, market, currency, fallback_price)
        asset_name = str(selected_asset.get("asset_name") or portfolio_asset.get("asset_name") or code)
        in_portfolio = bool(selected_asset.get("in_portfolio"))
        return {
            "answer": f"{asset_name}（{code}）当前可用价格为 {price:,.4f} {currency}。" + ("该证券在当前组合中。" if in_portfolio else "该证券不在当前组合中。"),
            "summary": {
                "asset_count": 1,
                "selected_value_cny": 0.0,
                "total_value_cny": sum(_to_float(asset.get("value_cny")) for asset in assets),
                "allocation_pct": 0.0,
                "total_pnl_cny": 0.0,
                "return_pct": None,
                "asset_code": code,
                "price": price,
                "currency": currency,
                "market": market,
                "in_portfolio": in_portfolio,
            },
            "definition": "证券先经过持仓优先的资产解析，再查询对应市场价格；不会回退为全组合。",
            "assets": [{"asset_code": code, "asset_name": asset_name, "market": market, "currency": currency, "price": price, "in_portfolio": in_portfolio}],
        }
    selected = [asset for asset in assets if _matches_asset_query(asset, query)]
    total_value = sum(_to_float(asset.get("value_cny")) for asset in assets)
    selected_value = sum(_to_float(asset.get("value_cny")) for asset in selected)
    performance = get_asset_performance()
    performance_map = {
        str(item.get("asset_code") or "").upper(): item
        for item in (performance.get("assets") or [])
    }
    selected_pnl = sum(
        _to_float(performance_map.get(str(asset.get("asset_code") or "").upper(), {}).get("total_pnl_cny"))
        for asset in selected
    )
    selected_cost = selected_value - selected_pnl
    return_pct = (selected_pnl / selected_cost * 100) if selected_cost > 0 else None
    allocation_pct = (selected_value / total_value * 100) if total_value > 0 else 0.0
    risk_label = "低风险资产（第一层和第二层）" if query.get("risk_level") == "low" else "筛选资产"
    metrics = set(query.get("metrics") or [])
    parts = [f"{risk_label}当前市值为 {selected_value:,.2f} 元，占组合 {allocation_pct:.2f}%"]
    if "return" in metrics or recognition.get("intent") == INTENT_ASSET_QUERY:
        return_text = f"，累计盈亏 {selected_pnl:,.2f} 元"
        if return_pct is not None:
            return_text += f"，按当前成本估算收益率 {return_pct:.2f}%"
        parts.append(return_text)
    return {
        "answer": "".join(parts) + "。",
        "summary": {
            "asset_count": len(selected),
            "selected_value_cny": round(selected_value, 2),
            "total_value_cny": round(total_value, 2),
            "allocation_pct": round(allocation_pct, 4),
            "total_pnl_cny": round(selected_pnl, 2),
            "return_pct": round(return_pct, 4) if return_pct is not None else None,
        },
        "definition": "低风险资产按 Alpha Lite 第一层与第二层统计。" if query.get("risk_level") == "low" else "按识别出的筛选条件统计。",
        "assets": [
            {
                "asset_code": asset.get("asset_code"),
                "asset_name": asset.get("asset_name"),
                "layer": asset.get("layer"),
                "value_cny": round(_to_float(asset.get("value_cny")), 2),
            }
            for asset in selected
        ],
    }


@app.post("/api/commands/legacy-parse", include_in_schema=False)
def parse_natural_language_command(payload: NaturalLanguageCommandRequest):
    recognition = recognize_intent(payload.text)
    return _route_command_recognition(payload.text, recognition)


def _action_engine() -> ActionEngine:
    return ActionEngine(storage_mgr, data_mode=_active_data_mode, model="deepseek-v4-pro")


@app.post("/api/copilot/actions/parse")
def parse_and_execute_copilot_actions(payload: NaturalLanguageCommandRequest):
    """Strict NL surface: DeepSeek selects tools; deterministic code executes them."""
    recognition = recognize_actions(payload.text)
    result = _action_engine().execute(
        recognition.get("actions") or [],
        user_text=payload.text.strip(),
        flow=str(recognition.get("flow") or ""),
        flow_risk=str(recognition.get("flow_risk") or "") or None,
        extra_context=_copilot_action_context(),
    )
    result["recognition"] = recognition
    return {"status": "success", "data": result}


@app.post("/api/commands/parse")
def parse_strict_natural_language_command(payload: NaturalLanguageCommandRequest):
    return parse_and_execute_copilot_actions(payload)


@app.post("/api/copilot/actions/execute")
def execute_copilot_actions(payload: ActionExecuteRequest):
    """Debug/test surface for already generated candidate actions."""
    try:
        current = date.fromisoformat(payload.current_date) if payload.current_date else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="current_date must use YYYY-MM-DD")
    result = _action_engine().execute(
        payload.actions,
        user_text=payload.user_text,
        flow=payload.flow,
        flow_risk=payload.flow_risk,
        current_date=current,
        extra_context=_copilot_action_context(),
    )
    return {"status": "success", "data": result}


@app.get("/api/copilot/actions/{request_id}")
def get_copilot_actions(request_id: str):
    return {"request_id": request_id, "actions": storage_mgr.load_agent_actions(request_id=request_id)}


@app.get("/api/copilot/results/{result_ref}")
def get_copilot_result(result_ref: str):
    result = storage_mgr.load_agent_result(result_ref)
    if not result:
        raise HTTPException(status_code=404, detail="工具结果不存在")
    return result


def _route_command_recognition(text: str, recognition: Dict[str, Any]):
    recognition = resolve_typed_slots(
        recognition,
        get_assets(),
        original_text=text,
        current_date=date.today(),
    )
    capability_status = (recognition.get("capability") or {}).get("status")
    if capability_status == "ambiguous":
        return {
            "status": "success",
            "data": {
                "intent": "unknown",
                "status": "NEEDS_CLARIFICATION",
                "original_text": text.strip(),
                "recognition": recognition,
                "clarification": recognition.get("clarification"),
                "debug": {"routed": False, "executed": False, "persisted": False},
            },
        }
    if capability_status == "incomplete" and recognition.get("flow") == "query_asset_price":
        return {
            "status": "success",
            "data": {
                "intent": "unknown",
                "status": "NEEDS_CLARIFICATION",
                "original_text": text.strip(),
                "recognition": recognition,
                "clarification": {
                    "question": "我理解你要查询证券价格，但还不能唯一确定资产标的。请补充证券代码或市场。",
                    "options": [],
                },
                "debug": {"routed": False, "executed": False, "persisted": False},
            },
        }
    if recognition.get("flow") == "record_dividend":
        draft = _dividend_draft_from_intent(text, recognition)
        preview = _dividend_preview(draft)
        now = datetime.now()
        command_id = str(uuid.uuid4())
        command = {
            "command_id": command_id,
            "intent": "cashflow.dividend.create",
            "recognized_intent": "record_dividend",
            "recognition": recognition,
            "original_text": text.strip(),
            "status": "PENDING_CONFIRMATION",
            "version": 1,
            "draft": draft,
            "preview": preview,
            "created_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(minutes=COMMAND_TTL_MINUTES)).isoformat(timespec="seconds"),
            "data_mode": _active_data_mode,
        }
        with _command_lock:
            _pending_commands[command_id] = command
        return {"status": "success", "data": _public_command(command)}
    intent = recognition.get("intent")
    if intent in {INTENT_ASSET_QUERY, INTENT_DISTRIBUTION_ANALYSIS}:
        return {
            "status": "success",
            "data": {
                "intent": intent,
                "status": "COMPLETED",
                "original_text": text.strip(),
                "recognition": recognition,
                "analysis": _answer_asset_intent(recognition),
            },
        }
    if intent != INTENT_ASSET_ADJUSTMENT:
        return {
            "status": "success",
            "data": {
                "intent": "unknown",
                "status": "NEEDS_REVIEW",
                "original_text": text.strip(),
                "recognition": recognition,
                "debug": {
                    "routed": False,
                    "executed": False,
                    "persisted": False,
                    "message": "DeepSeek 已给出当前理解，但该意图尚未接入执行器。",
                },
            },
        }
    draft = _trade_draft_from_intent(text, recognition)
    preview = _command_preview(draft)
    now = datetime.now()
    command_id = str(uuid.uuid4())
    command = {
        "command_id": command_id,
        "intent": "trade.create",
        "recognized_intent": intent,
        "recognition": recognition,
        "original_text": text.strip(),
        "status": "PENDING_CONFIRMATION",
        "version": 1,
        "draft": draft,
        "preview": preview,
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": (now + timedelta(minutes=COMMAND_TTL_MINUTES)).isoformat(timespec="seconds"),
        "data_mode": _active_data_mode,
    }
    with _command_lock:
        _pending_commands[command_id] = command
    return {"status": "success", "data": _public_command(command)}


@app.post("/api/commands/stream")
def stream_natural_language_command(payload: NaturalLanguageCommandRequest):
    def generate():
        from alpha_lite.llm import get_llm

        prompt = build_action_generator_prompt()
        reasoning_parts: List[str] = []
        content_parts: List[str] = []
        finish_reason = None
        usage = None
        try:
            yield json.dumps({"type": "status", "stage": "thinking", "message": "DeepSeek 正在理解请求"}, ensure_ascii=False) + "\n"
            for event in get_llm().stream_chat_with_reasoning(
                system_prompt=prompt,
                user_message=(
                    f"current_date: {date.today().isoformat()}\n"
                    f"recent_start: {(date.today() - timedelta(days=30)).isoformat()}\n"
                    f"recent_end: {date.today().isoformat()}\n"
                    f"user_text: {payload.text.strip()}"
                ),
                model="deepseek-v4-pro",
                max_tokens=DEEPSEEK_COMMAND_MAX_TOKENS,
                reasoning_effort="high",
                json_output=True,
            ):
                if event["type"] == "reasoning":
                    reasoning_parts.append(event["delta"])
                elif event["type"] == "content":
                    content_parts.append(event["delta"])
                elif event["type"] == "finish":
                    finish_reason = event.get("finish_reason")
                elif event["type"] == "usage":
                    usage = event.get("usage")
                yield json.dumps(event, ensure_ascii=False) + "\n"
            if finish_reason == "length":
                raise ValueError("DeepSeek输出达到max_tokens上限，最终JSON可能被截断，请缩短Prompt或提高输出预算")
            raw_content = "".join(content_parts).strip()
            if not raw_content:
                raise ValueError(f"DeepSeek没有返回最终JSON（finish_reason={finish_reason or 'unknown'}）")
            try:
                model_result = json.loads(raw_content)
            except json.JSONDecodeError as error:
                tail = raw_content[-240:].replace("\n", " ")
                raise ValueError(
                    f"DeepSeek最终JSON解析失败：{error.msg} at {error.pos}; "
                    f"finish_reason={finish_reason or 'unknown'}; tail={tail}"
                ) from error
            model_result = resolve_security_clarification(payload.text.strip(), model_result, current_date=date.today())
            recognition = {
                "flow": str(model_result.get("flow") or ""),
                "flow_risk": str(model_result.get("flow_risk") or ""),
                "actions": [item for item in (model_result.get("actions") or []) if isinstance(item, dict)],
                "decision_trace": model_result.get("decision_trace") if isinstance(model_result.get("decision_trace"), dict) else {},
                "parser": "deepseek_stream_action_generator",
                "debug": {
                    "resolved_prompt": prompt,
                    "model_output": model_result,
                    "reasoning_content": "".join(reasoning_parts),
                    "finish_reason": finish_reason,
                    "usage": usage,
                    "stream_lengths": {
                        "reasoning_chars": sum(len(item) for item in reasoning_parts),
                        "content_chars": len(raw_content),
                    },
                },
            }
            if isinstance(model_result.get("security_lookup"), dict):
                recognition["security_lookup"] = model_result["security_lookup"]
            execution = _action_engine().execute(
                recognition["actions"],
                user_text=payload.text.strip(),
                flow=recognition["flow"],
                flow_risk=recognition["flow_risk"] or None,
                extra_context=_copilot_action_context(),
            )
            execution["recognition"] = recognition
            routed = {"status": "success", "data": execution}
            yield json.dumps({"type": "result", "payload": routed}, ensure_ascii=False, default=str) + "\n"
            yield json.dumps({"type": "done"}, ensure_ascii=False) + "\n"
        except Exception as error:
            yield json.dumps({"type": "error", "message": str(error)}, ensure_ascii=False) + "\n"

    return StreamingResponse(generate(), media_type="application/x-ndjson")


@app.get("/api/commands/parser-info")
def get_command_parser_info():
    return {
        "model": "deepseek-v4-pro",
        "provider": "DeepSeek OpenAI-compatible API",
        "temperature": 0.0,
        "max_tokens": DEEPSEEK_COMMAND_MAX_TOKENS,
        "response_format": "json_object",
        "reasoning_mode": "thinking/high",
        "chain_of_thought_enabled": True,
        "chain_of_thought_exposed": True,
        "prompt": build_command_generator_prompt(),
        "action_prompt": build_action_generator_prompt(),
        "flow_registry": public_flow_registry(),
        "tool_registry": public_tool_registry(),
        "note": "模型只返回结构化分类、字段和简短 reason；计算、校验与执行由本地代码完成。",
    }


@app.put("/api/commands/{command_id}")
def update_natural_language_command(command_id: str, payload: CommandUpdateRequest):
    with _command_lock:
        command = _pending_commands.get(command_id)
        if not command:
            raise HTTPException(status_code=404, detail="指令不存在或服务已重启，请重新解析")
        if command["status"] != "PENDING_CONFIRMATION":
            raise HTTPException(status_code=409, detail="只有待确认指令可以修改")
        draft = dict(payload.draft)
        command["draft"] = draft
        command["preview"] = _command_preview_for(command)
        command["version"] += 1
        command["updated_at"] = datetime.now().isoformat(timespec="seconds")
        return {"status": "success", "data": _public_command(command)}


@app.post("/api/commands/{command_id}/confirm")
def confirm_natural_language_command(command_id: str, payload: CommandConfirmRequest):
    with _command_lock:
        command = _pending_commands.get(command_id)
        if not command:
            raise HTTPException(status_code=404, detail="指令不存在或服务已重启，请重新解析")
        if command["status"] == "EXECUTED":
            return {"status": "success", "data": _public_command(command), "idempotent": True}
        if command["status"] != "PENDING_CONFIRMATION":
            raise HTTPException(status_code=409, detail="指令当前不可执行")
        if int(payload.expected_version) != int(command["version"]):
            raise HTTPException(status_code=409, detail="指令内容已变化，请检查最新预览后再确认")
        if command["data_mode"] != _active_data_mode:
            raise HTTPException(status_code=409, detail="数据模式已切换，请重新生成指令")
        if datetime.now() >= datetime.fromisoformat(command["expires_at"]):
            command["status"] = "EXPIRED"
            raise HTTPException(status_code=410, detail="指令已过期，请重新生成")
        preview = _command_preview_for(command)
        command["preview"] = preview
        if not preview["can_execute"]:
            raise HTTPException(status_code=409, detail="指令未通过持仓校验")
        command["status"] = "EXECUTING"
        draft = dict(command["draft"])
        note = str(draft.get("notes") or "").strip()
        draft["notes"] = f"{note} [自然语言指令:{command_id}]".strip()
        try:
            if command.get("intent") == "holding.fund_redemption.create":
                result = {"status": "success", "data": _persist_fund_redemption(draft, command_id)}
            elif command.get("intent") == "holding.position.reconcile":
                result = {"status": "success", "data": _persist_position_reconciliation(draft, command_id)}
            elif command.get("intent") == "portfolio.adjustment.batch":
                result = {"status": "success", "data": _persist_portfolio_adjustment_batch(draft, command_id)}
            elif command.get("intent") == "cashflow.dividend.create":
                draft["source_type"] = "natural_language"
                draft["source_id"] = command_id
                result = add_dividend(DividendEntry(**draft))
            elif command.get("intent") in {"cashflow.interest.create", "cashflow.external.create"}:
                result = _persist_generic_cashflow(draft, source_id=command_id)
            else:
                result = add_trade(TradeEntry(**draft))
        except Exception:
            command["status"] = "PENDING_CONFIRMATION"
            raise
        command["status"] = "EXECUTED"
        command["executed_at"] = datetime.now().isoformat(timespec="seconds")
        command["result"] = result.get("data")
        return {"status": "success", "data": _public_command(command), "idempotent": False}


def _cashflow_frame() -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.cashflows_path, DIVIDEND_COLUMNS)
    for column in DIVIDEND_COLUMNS:
        if column not in df.columns:
            df[column] = ""
    return df


@app.get("/api/dividends")
def get_dividends(year: Optional[int] = None, asset_code: Optional[str] = None):
    df = _cashflow_frame()
    if df.empty:
        return []
    dividend_mask = df["type"].fillna("").astype(str).str.lower().isin({"dividend", "distribution"})
    df = df[dividend_mask].copy()
    if year is not None:
        df = df[df["date"].fillna("").astype(str).str[:4] == str(year)]
    if asset_code:
        df = df[df["asset_code"].fillna("").astype(str).str.upper() == asset_code.strip().upper()]
    if df.empty:
        return []
    return df.sort_values(["date", "uid"], ascending=[False, False]).fillna("").to_dict(orient="records")


@app.post("/api/dividends")
def add_dividend(entry: DividendEntry):
    payload = entry.model_dump() if hasattr(entry, "model_dump") else entry.dict()
    preview = _dividend_preview(payload)
    if not preview["can_execute"]:
        raise HTTPException(status_code=400, detail="；".join(preview["missing_fields"] + preview["warnings"]))
    uid = str(payload.get("uid") or uuid.uuid4())
    row = {
        "uid": uid,
        "date": str(payload["payment_date"]),
        "type": "dividend",
        "asset_code": str(payload["asset_code"]).upper(),
        "asset_name": str(payload.get("asset_name") or ""),
        "asset_type": str(payload.get("asset_type") or ""),
        "market": str(payload.get("market") or ""),
        "currency": str(payload.get("currency") or "CNY").upper(),
        "amount_basis": str(payload.get("amount_basis") or "total"),
        "per_share_amount": payload.get("per_share_amount"),
        "quantity": payload.get("quantity"),
        "gross_local": preview["gross_local"],
        "tax_local": preview["tax_local"],
        "net_local": preview["net_local"],
        "fx_rate": preview["fx_rate"],
        "gross_cny": preview["gross_cny"],
        "tax_cny": preview["tax_cny"],
        "net_cny": preview["net_cny"],
        "amount_cny": preview["net_cny"],
        "source_type": str(payload.get("source_type") or "manual"),
        "source_id": str(payload.get("source_id") or ""),
        "notes": str(payload.get("notes") or ""),
    }
    storage_mgr._append_csv_safe(storage_mgr.cashflows_path, pd.DataFrame([row]), unique_cols=["uid"])
    return {"status": "success", "data": row}


@app.delete("/api/dividends/{uid}")
def delete_dividend(uid: str):
    df = _cashflow_frame()
    if df.empty or not (df["uid"].fillna("").astype(str) == str(uid)).any():
        raise HTTPException(status_code=404, detail="分红记录不存在")
    storage_mgr._backup()
    df = df[df["uid"].fillna("").astype(str) != str(uid)]
    if df.empty:
        storage_mgr.cashflows_path.unlink(missing_ok=True)
    else:
        df.to_csv(storage_mgr.cashflows_path, index=False)
    return {"status": "success", "deleted": uid}


def _income_events() -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    latest_assets = _latest_asset_snapshot_map(include_hidden=True)
    cashflows = _cashflow_frame()
    cashflow_rows = cashflows.fillna("").to_dict(orient="records") if not cashflows.empty else []
    for row in cashflow_rows:
        cashflow_type = str(row.get("type") or "").lower()
        if cashflow_type not in {"dividend", "distribution", "interest", "coupon"}:
            continue
        income_type = "dividend" if cashflow_type in {"dividend", "distribution"} else "interest"
        net_cny = _to_float(row.get("net_cny") or row.get("amount_cny"))
        events.append({
            "event_id": str(row.get("uid") or ""),
            "date": str(row.get("date") or ""),
            "year": str(row.get("date") or "")[:4],
            "income_type": income_type,
            "income_type_label": "分红收益" if income_type == "dividend" else "利息收益",
            "asset_code": str(row.get("asset_code") or ""),
            "asset_name": str(row.get("asset_name") or ""),
            "currency": str(row.get("currency") or "CNY"),
            "amount_local": _to_float(row.get("net_local")),
            "amount_cny": round(net_cny, 2),
            "gross_cny": round(_to_float(row.get("gross_cny") or row.get("amount_cny")), 2),
            "tax_cny": round(_to_float(row.get("tax_cny")), 2),
            "source": "cashflows",
            "notes": str(row.get("notes") or ""),
        })

    trades = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    realized = _realized_pnl_by_trade_uid(trades)
    if not trades.empty:
        for _, row in trades.iterrows():
            uid = str(row.get("uid") or "")
            pnl = realized.get(uid)
            if not pnl:
                continue
            trade_date = str(row.get("date") or "")
            asset_code = str(row.get("asset_code") or "").upper()
            asset_name = str(row.get("asset_name") or "").strip()
            if asset_name.lower() == "nan":
                asset_name = ""
            asset_name = asset_name or str(latest_assets.get(asset_code, {}).get("asset_name") or "")
            events.append({
                "event_id": uid,
                "date": trade_date,
                "year": trade_date[:4],
                "income_type": "sale_realized",
                "income_type_label": "卖出已实现收益",
                "asset_code": asset_code,
                "asset_name": asset_name,
                "currency": str(row.get("currency") or "CNY").upper(),
                "amount_local": _to_float(pnl.get("realized_pnl_local")),
                "amount_cny": _to_float(pnl.get("realized_pnl_cny")),
                "gross_cny": _to_float(pnl.get("proceeds_cny")),
                "tax_cny": round(_to_float(row.get("tax")) * _trade_fx_to_cny(row.to_dict()), 2),
                "source": "trades",
                "notes": str(row.get("notes") or ""),
            })
    return sorted(events, key=lambda item: (str(item.get("date") or ""), str(item.get("event_id") or "")), reverse=True)


@app.get("/api/income/events")
def get_income_events(year: Optional[int] = None):
    rows = _income_events()
    return [row for row in rows if year is None or row["year"] == str(year)]


@app.get("/api/income/annual")
def get_annual_income():
    annual: Dict[str, Dict[str, Any]] = {}
    by_asset: Dict[tuple, Dict[str, Any]] = {}
    for event in _income_events():
        year = str(event.get("year") or "")
        if not year:
            continue
        bucket = annual.setdefault(year, {
            "year": int(year),
            "dividend_income_cny": 0.0,
            "interest_income_cny": 0.0,
            "sale_realized_pnl_cny": 0.0,
            "total_realized_income_cny": 0.0,
            "dividend_count": 0,
            "interest_count": 0,
            "sale_count": 0,
        })
        amount = _to_float(event.get("amount_cny"))
        if event["income_type"] == "dividend":
            bucket["dividend_income_cny"] += amount
            bucket["dividend_count"] += 1
        elif event["income_type"] == "interest":
            bucket["interest_income_cny"] += amount
            bucket["interest_count"] += 1
        else:
            bucket["sale_realized_pnl_cny"] += amount
            bucket["sale_count"] += 1
        bucket["total_realized_income_cny"] += amount
        key = (year, event.get("asset_code"), event.get("asset_name"))
        asset_bucket = by_asset.setdefault(key, {
            "year": int(year),
            "asset_code": event.get("asset_code"),
            "asset_name": event.get("asset_name"),
            "dividend_income_cny": 0.0,
            "interest_income_cny": 0.0,
            "sale_realized_pnl_cny": 0.0,
            "total_realized_income_cny": 0.0,
        })
        field = {
            "dividend": "dividend_income_cny",
            "interest": "interest_income_cny",
        }.get(event["income_type"], "sale_realized_pnl_cny")
        asset_bucket[field] += amount
        asset_bucket["total_realized_income_cny"] += amount
    for row in list(annual.values()) + list(by_asset.values()):
        for field in ["dividend_income_cny", "interest_income_cny", "sale_realized_pnl_cny", "total_realized_income_cny"]:
            row[field] = round(_to_float(row.get(field)), 2)
    return {
        "years": sorted(annual.values(), key=lambda row: row["year"], reverse=True),
        "by_asset": sorted(by_asset.values(), key=lambda row: (row["year"], row["total_realized_income_cny"]), reverse=True),
        "definition": "卖出收益按平均成本法计算已实现盈亏；分红和利息按税后净额计入。卖出本金不计入收益；外部入金和外部出金不计入投资收益。",
    }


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
        if str(entry.settlement_account or "").strip():
            cash_delta = net_local if side == "SELL" else -net_local
            _adjust_broker_cash_balance(
                str(entry.settlement_account), currency, cash_delta, str(entry.trade_date)
            )
        _apply_trade_to_canonical_position(row)
        _record_trade_action(f"trade {side} {row['asset_code']}", before_state, _capture_trade_state())
        return {"status": "success", "message": f"saved {row['asset_code']} {side}", "data": row}
    except HTTPException:
        _restore_trade_state(before_state)
        raise
    except Exception as e:
        _restore_trade_state(before_state)
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/trades/id/{uid}")
def delete_trade(uid: str):
    try:
        before_state = _capture_trade_state()
        default_columns = ["uid"]
        df = storage_mgr._read_csv_safe(storage_mgr.trades_path, default_columns)
        if df.empty:
            return {"status": "success", "message": "empty"}
        deleted_rows = df[df["uid"].astype(str) == uid].copy()
        df = df[df["uid"].astype(str) != uid]
        df.to_csv(storage_mgr.trades_path, index=False)
        for row in deleted_rows.fillna("").to_dict(orient="records"):
            if str(row.get("side") or "").upper() in {"BUY", "SELL"}:
                _apply_trade_to_canonical_position(row, reverse=True)
        _record_trade_action(f"delete trade {uid}", before_state, _capture_trade_state())
        return {"status": "success", "message": "deleted"}
    except Exception as e:
        _restore_trade_state(before_state)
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
    visibility = _asset_visibility_map()
    return [
        item for item in _build_trade_position_summary(df)
        if _to_float(item.get("position_qty")) > 1e-8
        and visibility.get(str(item.get("asset_code") or "").upper(), {}).get("visibility", "VISIBLE")
        not in {"HIDDEN", "ARCHIVED"}
    ]


def _apply_canonical_stock_quantity(item: Dict[str, object], canonical: Dict[str, object]) -> bool:
    canonical_quantity = _to_float(canonical.get("quantity"))
    avg_cost_local = _to_float(item.get("avg_cost_local"))
    if canonical_quantity <= 1e-8 or avg_cost_local <= 0:
        return False

    current_price = _to_float(canonical.get("price"))
    market_value_cny = _to_float(canonical.get("value_cny"))
    fx_rate = _to_float(canonical.get("fx_rate")) or 1.0
    if current_price > 0 and canonical_quantity > 0 and market_value_cny > 0:
        fx_rate = market_value_cny / (canonical_quantity * current_price)

    position_cost_local = canonical_quantity * avg_cost_local
    position_cost_cny = position_cost_local * fx_rate
    market_value_local = canonical_quantity * current_price
    unrealized_local = market_value_local - position_cost_local
    unrealized_cny = market_value_cny - position_cost_cny
    realized_local = _to_float(item.get("realized_pnl_local"))
    realized_cny = _to_float(item.get("realized_pnl_cny"))
    total_pnl_local = realized_local + unrealized_local
    total_pnl_cny = realized_cny + unrealized_cny
    current_return = unrealized_local / position_cost_local if position_cost_local > 0 else 0.0
    current_annualized = _annualized_return(current_return, int(_to_float(item.get("current_holding_days"))))
    lifecycle_base_cny = _to_float(item.get("total_buy_local")) * fx_rate
    lifecycle_return = total_pnl_cny / lifecycle_base_cny if lifecycle_base_cny > 0 else current_return
    lifecycle_annualized = _annualized_return(lifecycle_return, int(_to_float(item.get("lifecycle_days"))))

    item.update({
        "avg_cost_local": round(avg_cost_local, 6),
        "position_cost_local": round(position_cost_local, 6),
        "position_cost_cny": round(position_cost_cny, 2),
        "market_value_local": round(market_value_local, 6),
        "market_value_cny": round(market_value_cny, 2),
        "unrealized_pnl_local": round(unrealized_local, 6),
        "unrealized_pnl_cny": round(unrealized_cny, 2),
        "total_pnl_local": round(total_pnl_local, 6),
        "total_pnl_cny": round(total_pnl_cny, 2),
        "current_return_pct": round(current_return * 100, 2),
        "current_annualized_return_pct": round(current_annualized, 2) if current_annualized is not None else None,
        "lifecycle_return_pct": round(lifecycle_return * 100, 2),
        "lifecycle_annualized_return_pct": round(lifecycle_annualized, 2) if lifecycle_annualized is not None else None,
        "quantity_reconciled_to_canonical": True,
        "quantity_source": "CANONICAL_VALUATION",
        "cost_source": str(item.get("cost_source") or "TRADE_AVERAGE_COST"),
    })
    return True


@app.get("/api/assets/performance")
def get_asset_performance():
    df = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    result = _build_asset_performance(df) if not df.empty else {"summary": {}, "assets": [], "sell_events": []}
    performance_map = {
        str(item.get("asset_code") or "").upper(): item
        for item in (result.get("assets") or [])
    }
    canonical_assets = get_assets(include_hidden=False)
    assets: List[Dict[str, object]] = []
    for canonical in canonical_assets:
        code = str(canonical.get("asset_code") or "").upper()
        item = dict(performance_map.get(code) or {})
        canonical_quantity = _to_float(canonical.get("quantity"))
        replay_quantity = _to_float(item.get("position_qty"))
        has_cost_history = bool(item)
        quantity_matches = has_cost_history and abs(canonical_quantity - replay_quantity) <= 1e-8
        fixed_stock_basis = (
            has_cost_history
            and item.get("cost_source") == "BROKER_FIXED_BASELINE"
            and _is_stock_asset(canonical)
            and _apply_canonical_stock_quantity(item, canonical)
        )
        if fixed_stock_basis and quantity_matches:
            item["quantity_reconciled_to_canonical"] = False
        canonical_stock_quantity = (
            has_cost_history
            and not quantity_matches
            and _is_stock_asset(canonical)
            and (fixed_stock_basis or _apply_canonical_stock_quantity(item, canonical))
        )
        item.update({
            "asset_code": code,
            "asset_name": str(canonical.get("asset_name") or item.get("asset_name") or code),
            "market": str(canonical.get("market") or item.get("market") or ""),
            "currency": str(canonical.get("currency") or item.get("currency") or "CNY").upper(),
            "position_qty": round(canonical_quantity, 8),
            "current_price": round(_to_float(canonical.get("price")), 6),
            "market_value_cny": round(_to_float(canonical.get("value_cny")), 2),
            "status": "OPEN" if canonical_quantity > 1e-8 else "CLOSED",
            "data_status": "OK" if quantity_matches or canonical_stock_quantity else ("POSITION_MISMATCH" if has_cost_history else "NO_COST_HISTORY"),
            "trade_replay_quantity": round(replay_quantity, 8),
        })
        if not quantity_matches and not canonical_stock_quantity:
            for field in [
                "avg_cost_local", "position_cost_local", "position_cost_cny", "realized_pnl_local",
                "realized_pnl_cny", "unrealized_pnl_local", "unrealized_pnl_cny", "total_pnl_local",
                "total_pnl_cny", "current_return_pct", "current_annualized_return_pct",
                "lifecycle_return_pct", "lifecycle_annualized_return_pct",
            ]:
                item[field] = None
        assets.append(item)

    open_assets = [item for item in assets if item.get("status") == "OPEN"]
    covered = [item for item in open_assets if item.get("data_status") == "OK"]
    missing_cost = [item for item in open_assets if item.get("data_status") == "NO_COST_HISTORY"]
    position_mismatches = [item for item in open_assets if item.get("data_status") == "POSITION_MISMATCH"]
    canonical_quantity_assets = [item for item in covered if item.get("quantity_reconciled_to_canonical")]
    broker_cost_assets = [item for item in covered if item.get("cost_source") == "BROKER_FIXED_BASELINE"]
    market_value_cny = round(sum(_to_float(item.get("market_value_cny")) for item in open_assets), 2)
    covered_market_value_cny = round(sum(_to_float(item.get("market_value_cny")) for item in covered), 2)
    result["assets"] = assets
    result["summary"] = {
        "asset_count": len(assets),
        "covered_asset_count": len(covered),
        "open_asset_count": len(open_assets),
        "missing_cost_asset_count": len(missing_cost),
        "position_mismatch_asset_count": len(position_mismatches),
        "canonical_quantity_asset_count": len(canonical_quantity_assets),
        "broker_cost_asset_count": len(broker_cost_assets),
        "uncalibrated_realized_asset_count": len([
            item for item in covered if item.get("realized_pnl_status") == "UNCALIBRATED_BEFORE_BASELINE"
        ]),
        "uncalibrated_sell_count": sum(int(_to_float(item.get("uncalibrated_sell_count"))) for item in covered),
        "realized_pnl_cny": round(sum(_to_float(item.get("realized_pnl_cny")) for item in covered), 2),
        "unrealized_pnl_cny": round(sum(_to_float(item.get("unrealized_pnl_cny")) for item in covered), 2),
        "total_pnl_cny": round(sum(_to_float(item.get("total_pnl_cny")) for item in covered), 2),
        "market_value_cny": market_value_cny,
        "covered_market_value_cny": covered_market_value_cny,
        "market_value_coverage_pct": round(
            covered_market_value_cny / market_value_cny * 100, 2
        ) if market_value_cny > 0 else 0.0,
        "sell_event_count": len(result.get("sell_events") or []),
        "cost_method": "FIXED_BROKER_BASELINE_WITH_AVERAGE_COST_FALLBACK",
        "canonical_source": "valuations.csv latest visible snapshot",
    }
    return result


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
        _record_trade_action("bootstrap current assets", before_state, _capture_trade_state())
    return {"status": "success", "created": len(rows), "skipped": skipped}


@app.get("/api/portfolio/timeseries")
def get_portfolio_timeseries(start: Optional[str] = None, end: Optional[str] = None, freq: str = "monthly"):
    try:
        return _build_valuation_portfolio_timeseries(start, end, freq)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/portfolio/reconciliation")
def get_portfolio_reconciliation():
    return _build_portfolio_reconciliation()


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
    return {f"{base}_{quote}": _fetch_fx_rate(base, quote, refresh=True) for base, quote in pairs}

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


@app.get("/api/assets/summary")
def get_asset_snapshot_summary():
    assets = get_assets(include_hidden=False)
    layer_order = ["第一层", "第二层", "第三层", "未分层"]
    layer_totals = {name: 0.0 for name in layer_order}
    latest_date = ""
    for asset in assets:
        layer_text = str(asset.get("layer") or "")
        if "第一" in layer_text or layer_text.strip() == "一":
            layer = "第一层"
        elif "第二" in layer_text or layer_text.strip() == "二":
            layer = "第二层"
        elif "第三" in layer_text or layer_text.strip() == "三":
            layer = "第三层"
        else:
            layer = "未分层"
        layer_totals[layer] += _to_float(asset.get("value_cny"))
        latest_date = max(latest_date, str(asset.get("date") or ""))
    total = sum(layer_totals.values())
    colors = {"第一层": "#16a34a", "第二层": "#f59e0b", "第三层": "#dc2626", "未分层": "#94a3b8"}
    distribution = [
        {
            "layer": layer,
            "value_cny": round(layer_totals[layer], 2),
            "allocation_pct": round(layer_totals[layer] / total * 100, 4) if total > 0 else 0.0,
            "color": colors[layer],
        }
        for layer in layer_order
        if layer_totals[layer] > 0
    ]
    return {
        "as_of": latest_date,
        "asset_count": len(assets),
        "total_asset_cny": round(total, 2),
        "layer_distribution": distribution,
        "definition": "总资产取当前可见资产的最新估值快照 value_cny 之和；每项资产只计入其最新一条估值。",
        "source": "valuations_latest_visible",
    }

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
    fx_results = _fetch_fx_rates_for_assets(assets, refresh=True)
    trade_costs = _load_trade_cost_basis()
    price_results = _fetch_us_return_prices(assets, use_live=live, refresh_close=not live)
    price_results.update(_fetch_ah_return_prices(assets, refresh_close=True))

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

def _fetch_fx_rates_for_assets(assets: List[Dict[str, object]], refresh: bool = False) -> Dict[str, Dict[str, object]]:
    currencies = sorted({str(asset.get("currency", "CNY") or "CNY").upper() for asset in assets})
    results: Dict[str, Dict[str, object]] = {}
    for currency in currencies:
        if currency == "CNY":
            continue
        results[currency] = _fetch_fx_rate(currency, "CNY", refresh=refresh)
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

def _fetch_us_return_prices(assets: List[Dict[str, object]], use_live: bool, refresh_close: bool = False):
    if not use_live:
        return _fetch_us_price_requests(assets, "previous_close", PROVIDER_CACHE_TTL_SECONDS, refresh_close=refresh_close)

    live_results = _fetch_us_price_requests(assets, "live", LIVE_PRICE_CACHE_TTL_SECONDS)
    failed_assets = [asset for asset in assets if normalize_market(str(asset.get("market", ""))) == Market.US and not live_results.get(str(asset.get("asset_code", "")).strip().upper(), ProviderResult.failure("registry", "missing live result")).ok]
    if failed_assets:
        fallback_results = _fetch_us_price_requests(failed_assets, "previous_close", PROVIDER_CACHE_TTL_SECONDS)
        live_results.update(fallback_results)
    return live_results

def _fetch_ah_return_prices(assets: List[Dict[str, object]], refresh_close: bool = False):
    results = _fetch_market_price_requests(assets, {Market.CN_A}, CN_A_CLOSE_PRICE_SOURCES, PROVIDER_CACHE_TTL_SECONDS, refresh_close=refresh_close)
    results.update(_fetch_market_price_requests(assets, {Market.HK}, HK_CLOSE_PRICE_SOURCES, PROVIDER_CACHE_TTL_SECONDS, refresh_close=refresh_close))
    return results


def _historical_price_progress_payload() -> Dict[str, object]:
    _ensure_runtime_storage_state()
    store = _ensure_market_data_repository().prices
    path = storage_mgr.historical_prices_path
    rows = store.row_count()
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

    store = _ensure_market_data_repository().prices if storage_mgr is manager else HistoricalPriceStore(manager.historical_prices_path)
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
            try:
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
                store.advance_progress(
                    symbol=symbol,
                    market=market.value,
                    failed=not result.ok,
                    error=str(result.error or "") if not result.ok else "",
                )
            except Exception as exc:
                store.advance_progress(symbol=symbol, market=market.value, failed=True, error=str(exc))
    finally:
        storage_mgr = previous_storage
        if storage_mgr is manager:
            _historical_price_store = store


@app.get("/api/provider/historical-progress")
def get_provider_historical_progress():
    return {"status": "success", "data": _historical_price_progress_payload()}


@app.get("/api/market-data/status")
def get_market_data_status():
    repo = _ensure_market_data_repository()
    provider_cache_bytes = storage_mgr.provider_cache_path.stat().st_size if storage_mgr.provider_cache_path.exists() else 0
    return {
        "status": "success",
        "data": {
            **repo.status(),
            "provider_cache_path": str(storage_mgr.provider_cache_path),
            "provider_cache_bytes": provider_cache_bytes,
            "close_and_fx_persist_to_provider_cache": False,
            "live_cache_ttl_seconds": LIVE_PRICE_CACHE_TTL_SECONDS,
        },
    }


@app.post("/api/market-data/migrate-provider-cache")
def migrate_provider_market_data():
    storage_mgr._backup()
    stats = _ensure_market_data_repository().migrate_provider_price_cache(storage_mgr.provider_cache_path)
    return {"status": "success", "data": stats}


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

def _fetch_market_price_requests(
    assets: List[Dict[str, object]],
    markets: set,
    allowed_provider_ids: set,
    cache_ttl_seconds: int,
    refresh_close: bool = False,
):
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
    price_store = _ensure_market_data_repository().prices
    for symbol, request in requests.items():
        local = price_store.latest_close(
            symbol,
            request.market,
            request.as_of,
            allow_stale_days=0 if refresh_close else -1,
        )
        if local is not None:
            results[symbol] = _tag_price_result(local, "previous_close")
            continue
        cache_key = _provider_cache_key(request, allowed_provider_ids)
        cached = _get_provider_cache(cache_key, cache_ttl_seconds)
        if cached is not None:
            results[symbol] = cached
        else:
            pending[symbol] = (request, cache_key)

    if not pending:
        return results

    max_workers = min(8, len(pending))
    store_entries = []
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
                if result.ok:
                    request = pending[symbol][0]
                    store_entries.append({
                        "symbol": symbol,
                        "market": request.market,
                        "trade_date": request.as_of,
                        "price_kind": "close",
                        "result": result,
                    })
            except Exception as error:
                results[symbol] = ProviderResult.failure("registry", str(error))
    price_store.upsert_results(store_entries)
    return results

def _fetch_us_price_requests(
    assets: List[Dict[str, object]],
    price_kind: str,
    cache_ttl_seconds: int,
    refresh_close: bool = False,
):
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
    price_store = _ensure_market_data_repository().prices
    for symbol, request in requests.items():
        if price_kind == "previous_close":
            local = price_store.latest_close(
                symbol,
                Market.US,
                request.as_of,
                allow_stale_days=0 if refresh_close else -1,
            )
            if local is not None:
                results[symbol] = _tag_provider_symbol_result(_tag_price_result(local, price_kind), request_symbols.get(symbol, symbol))
                continue
        cache_key = _provider_cache_key(request, US_CLOSE_PRICE_SOURCES)
        cached = _get_provider_cache(cache_key, cache_ttl_seconds)
        if cached is not None:
            results[symbol] = cached
        else:
            pending[symbol] = (request, cache_key)

    if not pending:
        return results

    max_workers = min(8, len(pending))
    store_entries = []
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
                if result.ok and price_kind == "previous_close":
                    request = pending[symbol][0]
                    store_entries.append({
                        "symbol": symbol,
                        "market": Market.US,
                        "trade_date": request.as_of,
                        "price_kind": "close",
                        "result": result,
                    })
            except Exception as error:
                results[symbol] = ProviderResult.failure("registry", str(error))
    price_store.upsert_results(store_entries)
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
    df = pd.DataFrame(_ensure_market_data_repository().fx.rows(), columns=_historical_fx_columns())
    for col in _historical_fx_columns():
        if col not in df.columns:
            df[col] = ""
    if not df.empty:
        df["currency"] = df["currency"].astype(str).str.upper()
        df["target_currency"] = df["target_currency"].astype(str).str.upper()
        df["date"] = df["date"].astype(str)
    return df[_historical_fx_columns()]


def _latest_saved_fx_row(currency: str, target_currency: str, as_of: date) -> Optional[Dict[str, object]]:
    return _ensure_market_data_repository().fx.latest(currency, target_currency, as_of)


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
    _ensure_market_data_repository().fx.upsert(currency, target_currency, as_of, rate, source, error)


def _fetch_fx_rate(currency: str, target_currency: str, as_of: Optional[date] = None, refresh: bool = False):
    requested_date = as_of or date.today()
    source_currency = str(currency or "").strip().upper()
    dest_currency = str(target_currency or "").strip().upper()
    if not source_currency or not dest_currency:
        return {"ok": False, "rate": None, "source": "registry", "date": "", "error": "currency and target_currency are required"}
    if source_currency == dest_currency:
        return {"ok": True, "rate": 1.0, "source": "identity", "date": requested_date.isoformat(), "raw": {"date": requested_date.isoformat()}}

    saved_result = _saved_fx_result(source_currency, dest_currency, requested_date)
    if saved_result is not None and (not refresh or str(saved_result.get("date") or "") == requested_date.isoformat()):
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
            result_date = requested_date
            raw_date = str((result.raw or {}).get("date") or "") if isinstance(result.raw, dict) else ""
            if raw_date:
                try:
                    result_date = date.fromisoformat(raw_date[:10])
                except ValueError:
                    result_date = requested_date
            _save_historical_fx(source_currency, dest_currency, result_date, rate_value, result.source)
            return {
                "ok": True,
                "rate": rate_value,
                "source": result.source,
                "date": result_date.isoformat(),
                "raw": result.raw,
                "stale": result_date != requested_date,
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
    data_type = _provider_cache_data_type(cache_key)
    category = str(cache_key[0] if cache_key else "").upper()
    if data_type == "live":
        return False
    if data_type == "previous_close" and category in {"PRICE", "FX"}:
        return False
    return True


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
    cached = _provider_cache.get(cache_key)
    if cached:
        fetched_at, result = cached
        if time.time() - fetched_at <= ttl_seconds:
            return result
        _provider_cache.pop(cache_key, None)
    if not _should_cache_provider_result(cache_key):
        return None
    if not cached:
        disk_cached = _read_provider_cache_file(cache_key, ttl_seconds)
        if disk_cached is not None:
            _provider_cache[cache_key] = (time.time(), disk_cached)
        return disk_cached
    return _read_provider_cache_file(cache_key, ttl_seconds)

def _set_provider_cache(cache_key: tuple, result) -> None:
    if not getattr(result, "ok", False):
        return
    _provider_cache[cache_key] = (time.time(), result)
    if _should_cache_provider_result(cache_key):
        _append_provider_cache_file(cache_key, result)


def _fetch_asset_close(asset_code: str, market: str, currency: str, as_of: date):
    market_enum = normalize_market(market)
    if market_enum not in {Market.US, Market.CN_A, Market.HK}:
        return {"ok": False, "price": None, "source": "local_market_data", "date": "", "error": "unsupported market"}
    price_store = _ensure_market_data_repository().prices
    local = price_store.latest_close(asset_code, market_enum, as_of, allow_stale_days=7)
    if local is not None:
        return {
            "ok": True,
            "price": _extract_price(local.data),
            "source": local.source,
            "date": str((local.raw or {}).get("date") or (local.as_of.isoformat() if local.as_of else "")),
            "error": "",
            "from_historical": True,
        }
    return {
        "ok": False,
        "price": None,
        "source": "local_market_data",
        "date": "",
        "error": "local close unavailable; run market-data sync to backfill",
    }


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
    if saved_row and str(saved_row.get("description") or "").strip():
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
        if saved_row:
            return {"row": saved_row, "source": "local-stale", "saved": True, "warning": result.error or "provider company facts unavailable"}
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


def _valuation_columns() -> List[str]:
    return [
        "uid", "date", "asset_code", "asset_name", "asset_type", "layer", "market",
        "currency", "quantity", "price", "fx_rate", "value_cny",
    ]


def _portfolio_history_columns() -> List[str]:
    return ["date", "total_value_cny", "asset_count", "coverage_pct", "source", "notes"]


def _read_portfolio_history_rows(start_date: date, end_date: date) -> List[Dict[str, object]]:
    path = Path(storage_mgr.base_dir) / "portfolio_history.csv"
    history = storage_mgr._read_csv_safe(path, _portfolio_history_columns())
    if history.empty:
        return []
    work = history.copy()
    work["_snapshot_date"] = pd.to_datetime(work["date"], errors="coerce").dt.date
    work = work.dropna(subset=["_snapshot_date"])
    work = work[(work["_snapshot_date"] >= start_date) & (work["_snapshot_date"] <= end_date)]
    work = work.sort_values("_snapshot_date", kind="mergesort").drop_duplicates("_snapshot_date", keep="last")
    return [
        {
            "date": row["_snapshot_date"].isoformat(),
            "total_value_cny": round(_to_float(row.get("total_value_cny")), 2),
            "holdings": [],
            "asset_count": int(_to_float(row.get("asset_count"))),
            "coverage_pct": round(_to_float(row.get("coverage_pct")) or 100.0, 2),
            "source": str(row.get("source") or "restored_valuation_backup"),
            "notes": str(row.get("notes") or ""),
        }
        for _, row in work.iterrows()
    ]


def _latest_valuation_frame(as_of: Optional[date] = None, include_hidden: bool = False) -> pd.DataFrame:
    df = storage_mgr._read_csv_safe(storage_mgr.valuations_path, _valuation_columns())
    if df.empty:
        return df
    work = df.copy()
    work["_snapshot_date"] = pd.to_datetime(work["date"], errors="coerce").dt.date
    work = work.dropna(subset=["_snapshot_date"])
    if as_of is not None:
        work = work[work["_snapshot_date"] <= as_of]
    if work.empty:
        return work
    work["asset_code"] = work["asset_code"].fillna("").astype(str).str.upper()
    work["_row_order"] = range(len(work))
    work = work.sort_values(["_snapshot_date", "_row_order"], kind="mergesort")
    work = work.drop_duplicates(subset=["asset_code"], keep="last")
    if not include_hidden:
        work = _filter_hidden_assets_df(work)
    return work


def _portfolio_snapshot_from_frame(snapshot_date: date, frame: pd.DataFrame, coverage_pct: float) -> Dict[str, object]:
    holdings: List[Dict[str, object]] = []
    for _, row in frame.iterrows():
        quantity = _to_float(row.get("quantity"))
        price = _to_float(row.get("price"))
        fx_rate = _to_float(row.get("fx_rate")) or 1.0
        value_cny = _to_float(row.get("value_cny"))
        if not math.isfinite(value_cny):
            value_cny = quantity * price * fx_rate
        holdings.append({
            "asset_code": str(row.get("asset_code") or "").upper(),
            "asset_name": str(row.get("asset_name") or ""),
            "asset_type": str(row.get("asset_type") or ""),
            "layer": str(row.get("layer") or ""),
            "market": str(row.get("market") or ""),
            "currency": str(row.get("currency") or "CNY").upper(),
            "quantity": round(quantity, 8),
            "close_price": round(price, 6),
            "price_source": "valuation_snapshot",
            "fx_rate": round(fx_rate, 6),
            "fx_source": "valuation_snapshot",
            "market_value_cny": round(value_cny, 2),
        })
    holdings.sort(key=lambda item: _to_float(item.get("market_value_cny")), reverse=True)
    return {
        "date": snapshot_date.isoformat(),
        "total_value_cny": round(sum(_to_float(item.get("market_value_cny")) for item in holdings), 2),
        "holdings": holdings,
        "asset_count": len(holdings),
        "coverage_pct": round(coverage_pct, 2),
        "source": "valuations_canonical",
    }


def _resample_snapshot_rows(rows: List[Dict[str, object]], freq: str) -> List[Dict[str, object]]:
    normalized = str(freq or "monthly").strip().lower()
    if normalized not in {"weekly", "week", "w", "monthly", "month", "m"}:
        raise HTTPException(status_code=400, detail="freq must be weekly or monthly")
    selected: Dict[str, Dict[str, object]] = {}
    for row in rows:
        row_date = date.fromisoformat(str(row.get("date")))
        if normalized in {"weekly", "week", "w"}:
            iso = row_date.isocalendar()
            key = f"{iso.year}-W{iso.week:02d}"
        else:
            key = row_date.strftime("%Y-%m")
        selected[key] = row
    return list(selected.values())


def _build_valuation_portfolio_timeseries(start: Optional[str], end: Optional[str], freq: str) -> List[Dict[str, object]]:
    normalized_freq = str(freq or "monthly").strip().lower()
    if normalized_freq not in {"weekly", "week", "w", "monthly", "month", "m"}:
        raise HTTPException(status_code=400, detail="freq must be weekly or monthly")
    requested_start = date.fromisoformat(start) if start else PORTFOLIO_TRACKING_START
    start_date = max(requested_start, PORTFOLIO_TRACKING_START)
    end_date = date.fromisoformat(end) if end else date.today()
    if start_date > end_date:
        raise HTTPException(status_code=400, detail="start must be <= end")
    valuations = storage_mgr._read_csv_safe(storage_mgr.valuations_path, _valuation_columns())
    if valuations.empty:
        return _resample_snapshot_rows(_read_portfolio_history_rows(start_date, end_date), normalized_freq)
    work = valuations.copy()
    work["_snapshot_date"] = pd.to_datetime(work["date"], errors="coerce").dt.date
    work = work.dropna(subset=["_snapshot_date"])
    work["asset_code"] = work["asset_code"].fillna("").astype(str).str.upper()
    work["_row_order"] = range(len(work))
    work = work.sort_values(["_snapshot_date", "_row_order"], kind="mergesort")

    latest = _latest_valuation_frame(include_hidden=False)
    current_codes = {
        str(row.get("asset_code") or "").upper()
        for _, row in latest.iterrows()
    }
    if not current_codes:
        return []
    work = work[work["asset_code"].isin(current_codes)]

    state: Dict[str, Dict[str, object]] = {}
    rows: List[Dict[str, object]] = []
    for snapshot_date, group in work.groupby("_snapshot_date", sort=True):
        if snapshot_date > end_date:
            break
        for _, item in group.iterrows():
            state[str(item.get("asset_code") or "").upper()] = item.to_dict()
        covered = len(current_codes.intersection(state.keys()))
        coverage_pct = covered / len(current_codes) * 100.0
        if coverage_pct < 99.999:
            continue
        frame = pd.DataFrame([state[code] for code in current_codes])
        frame = _filter_hidden_assets_df(frame)
        snapshot = _portfolio_snapshot_from_frame(snapshot_date, frame, coverage_pct)
        if snapshot_date >= start_date:
            rows.append(snapshot)

    if not rows:
        current_date = max(latest["_snapshot_date"])
        if current_date <= end_date and current_date >= start_date:
            rows = [_portfolio_snapshot_from_frame(current_date, latest, 100.0)]

    rows_by_date = {row["date"]: row for row in _read_portfolio_history_rows(start_date, end_date)}
    rows_by_date.update({row["date"]: row for row in rows})
    rows = [rows_by_date[key] for key in sorted(rows_by_date)]

    sampled_rows = _resample_snapshot_rows(rows, normalized_freq)
    previous_total: Optional[float] = None
    previous_holdings: Dict[str, float] = {}
    for row in sampled_rows:
        total = _to_float(row.get("total_value_cny"))
        holdings_map = {
            str(item.get("asset_code") or "").upper(): _to_float(item.get("market_value_cny"))
            for item in (row.get("holdings") or [])
        }
        row["change_cny"] = round(total - previous_total, 2) if previous_total is not None else 0.0
        row["asset_changes"] = sorted([
            {
                "asset_code": code,
                "change_cny": round(value - previous_holdings.get(code, 0.0), 2),
            }
            for code, value in holdings_map.items()
        ], key=lambda item: abs(_to_float(item.get("change_cny"))), reverse=True)
        previous_total = total
        previous_holdings = holdings_map
    return sampled_rows


def _build_portfolio_reconciliation() -> Dict[str, object]:
    canonical = _latest_valuation_frame(include_hidden=False)
    canonical_map = {
        str(row.get("asset_code") or "").upper(): row.to_dict()
        for _, row in canonical.iterrows()
    } if not canonical.empty else {}
    trades = storage_mgr._read_csv_safe(storage_mgr.trades_path, _trade_columns())
    replay_rows = _build_trade_position_summary(trades, chronological=True) if not trades.empty else []
    replay_map = {str(item.get("asset_code") or "").upper(): item for item in replay_rows}
    differences = []
    canonical_overrides = []
    for code in sorted(set(canonical_map) | set(replay_map)):
        canonical_qty = _to_float(canonical_map.get(code, {}).get("quantity"))
        replay_qty = _to_float(replay_map.get(code, {}).get("position_qty"))
        delta = replay_qty - canonical_qty
        if abs(delta) <= 1e-8:
            continue
        row = {
            "asset_code": code,
            "asset_name": str(canonical_map.get(code, {}).get("asset_name") or replay_map.get(code, {}).get("asset_name") or ""),
            "canonical_quantity": round(canonical_qty, 8),
            "trade_replay_quantity": round(replay_qty, 8),
            "difference": round(delta, 8),
        }
        if code in canonical_map and _is_stock_asset(canonical_map[code]):
            canonical_overrides.append({**row, "status": "CANONICAL_AUTHORITATIVE"})
        else:
            differences.append({**row, "status": "MISMATCH"})
    return {
        "status": "OK" if not differences else "NEEDS_REVIEW",
        "canonical_source": "valuations.csv latest visible snapshot",
        "comparison_source": "trades.csv chronological replay",
        "canonical_asset_count": len(canonical_map),
        "mismatch_count": len(differences),
        "differences": differences,
        "canonical_override_count": len(canonical_overrides),
        "canonical_overrides": canonical_overrides,
        "protect_canonical_positions": True,
    }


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
        broker_reset = _broker_cost_reset_row(grp)
        fixed_cost_local = _broker_fixed_cost_from_group(grp)
        quantity = 0.0
        cost_local = 0.0
        for _, row in grp.iterrows():
            side = str(row.get("side") or "").upper()
            q = _to_float(row.get("quantity"))
            net_local = _to_float(row.get("net_local"))
            uses_fixed_cost = fixed_cost_local > 0 and _trade_is_after_reset(row, broker_reset)
            if side == "BUY":
                quantity += q
                cost_local = quantity * fixed_cost_local if uses_fixed_cost else cost_local + net_local
                continue
            if side == "RESET":
                quantity = q
                is_broker_reset = broker_reset is not None and int(row["_row_order"]) == int(broker_reset["_row_order"])
                cost_local = quantity * fixed_cost_local if is_broker_reset else net_local
                continue
            if side != "SELL" or quantity <= 0:
                continue
            sell_qty = min(q, quantity)
            avg_local = fixed_cost_local if uses_fixed_cost else (cost_local / quantity if quantity else 0.0)
            pnl_local = net_local - avg_local * sell_qty
            fx_rate = _trade_fx_to_cny(row.to_dict())
            if fixed_cost_local <= 0 or uses_fixed_cost:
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


def _capture_portfolio_adjustment_state() -> Dict[str, Optional[str]]:
    state = _capture_trade_state()
    state["cashflows_csv"] = storage_mgr.cashflows_path.read_text(encoding="utf-8") if storage_mgr.cashflows_path.exists() else None
    return state


def _restore_trade_state(state: Dict[str, Optional[str]]) -> None:
    for key, path in [
        ("trades_csv", storage_mgr.trades_path),
        ("valuations_csv", storage_mgr.valuations_path),
        ("cashflows_csv", storage_mgr.cashflows_path),
        ("asset_visibility_csv", storage_mgr.asset_visibility_path),
        ("rebalance_events_csv", storage_mgr.rebalance_events_path),
        ("rebalance_orders_csv", storage_mgr.rebalance_orders_path),
        ("capital_rotations_csv", storage_mgr.capital_rotations_path),
    ]:
        if key not in state:
            continue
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
    work = df.copy()
    work["asset_code"] = work["asset_code"].astype(str).str.upper()
    keep_mask = pd.Series(True, index=work.index)
    if "quantity" in work.columns:
        positive = pd.to_numeric(work["quantity"], errors="coerce").fillna(0.0) > 1e-8
        broker_cash = work["asset_code"].isin({item["asset_code"] for item in BROKER_CASH_ACCOUNTS.values()})
        keep_mask &= positive | broker_cash
    if visibility:
        keep_mask &= work["asset_code"].map(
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


def _apply_trade_to_canonical_position(trade_row: Dict[str, object], reverse: bool = False) -> Dict[str, object]:
    code = str(trade_row.get("asset_code") or "").strip().upper()
    side = str(trade_row.get("side") or "").strip().upper()
    if not code or side not in {"BUY", "SELL"}:
        raise ValueError("canonical position update requires BUY or SELL with an asset code")

    latest_frame = _latest_valuation_frame(include_hidden=True)
    latest_map = {
        str(row.get("asset_code") or "").upper(): row.to_dict()
        for _, row in latest_frame.iterrows()
    } if not latest_frame.empty else {}
    existing = latest_map.get(code, {})
    current_quantity = _to_float(existing.get("quantity"))
    quantity_delta = _to_float(trade_row.get("quantity")) * (1.0 if side == "BUY" else -1.0)
    if reverse:
        quantity_delta *= -1.0
    updated_quantity = current_quantity + quantity_delta
    if updated_quantity < -1e-8:
        raise ValueError(
            f"{code}持仓不足：正式持仓 {current_quantity:g}，本次变动 {quantity_delta:g}"
        )
    updated_quantity = max(updated_quantity, 0.0)

    currency = str(existing.get("currency") or trade_row.get("currency") or "CNY").upper()
    market = str(existing.get("market") or trade_row.get("market") or "")
    price = _to_float(existing.get("price")) or _to_float(trade_row.get("price"))
    fx_rate = _to_float(existing.get("fx_rate")) or _trade_fx_to_cny(trade_row)
    if existing:
        snapshot_date = max(date.today().isoformat(), str(existing.get("date") or "")[:10])
    else:
        snapshot_date = str(trade_row.get("date") or date.today().isoformat())[:10]
    row = {
        "uid": str(existing.get("uid") or f"canonical-{code}"),
        "date": snapshot_date,
        "asset_code": code,
        "asset_name": str(existing.get("asset_name") or trade_row.get("asset_name") or code),
        "asset_type": str(existing.get("asset_type") or "单只股票 (Stock)"),
        "layer": str(existing.get("layer") or "第三层"),
        "market": market,
        "currency": currency,
        "quantity": round(updated_quantity, 8),
        "price": price,
        "fx_rate": fx_rate,
        "value_cny": round(updated_quantity * price * fx_rate, 2),
    }
    storage_mgr._append_csv_safe(
        storage_mgr.valuations_path, pd.DataFrame([row]), unique_cols=["date", "asset_code"]
    )
    if updated_quantity > 1e-8:
        _set_asset_visibility(code, "VISIBLE", "canonical position updated from trade")
    else:
        _set_asset_visibility(code, "ARCHIVED", "canonical position closed by trade")
    return row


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
        if quantity <= 1e-8:
            if current_visibility not in {"HIDDEN", "ARCHIVED"}:
                _set_asset_visibility(summary["asset_code"], "ARCHIVED", "auto archived after position closed")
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


def _adjust_broker_cash_balance(account_code: str, currency: str, amount_delta: float, as_of: str) -> Dict[str, Any]:
    normalized_currency = str(currency or "CNY").upper()
    account = BROKER_CASH_ACCOUNTS.get(normalized_currency)
    if not account or str(account_code or "").strip().upper() != account["asset_code"]:
        raise ValueError(f"unsupported broker cash settlement account: {account_code}")
    valuations = storage_mgr._read_csv_safe(storage_mgr.valuations_path, [
        "uid", "date", "asset_code", "asset_name", "asset_type", "layer", "market",
        "currency", "quantity", "price", "fx_rate", "value_cny",
    ])
    rows = valuations[
        valuations["asset_code"].astype(str).str.upper().eq(account["asset_code"])
    ] if not valuations.empty else pd.DataFrame()
    current = _to_float(rows.sort_values("date").iloc[-1].get("quantity")) if not rows.empty else 0.0
    updated = round(current + _to_float(amount_delta), 6)
    if updated < -1e-8:
        raise ValueError(f"{account['asset_name']}余额不足：当前 {current:g}，本次变动 {amount_delta:g}")
    fx_rate = _latest_asset_fx(normalized_currency, 1.0 if normalized_currency == "CNY" else 0.0)
    row = {
        "uid": f"broker-cash-{normalized_currency.lower()}",
        "date": str(as_of),
        "asset_code": account["asset_code"],
        "asset_name": account["asset_name"],
        "asset_type": "现金 (Cash)",
        "layer": "第一层",
        "market": "股票账户现金",
        "currency": normalized_currency,
        "quantity": max(updated, 0.0),
        "price": 1.0,
        "fx_rate": fx_rate,
        "value_cny": round(max(updated, 0.0) * fx_rate, 2),
    }
    storage_mgr._append_csv_safe(
        storage_mgr.valuations_path, pd.DataFrame([row]), unique_cols=["date", "asset_code"]
    )
    _set_asset_visibility(account["asset_code"], "VISIBLE", "broker cash settlement account")
    return row


def _broker_cost_reset_row(grp: pd.DataFrame):
    if "source_type" not in grp.columns:
        return None
    resets = grp[
        grp["source_type"].fillna("").astype(str).str.lower().eq("broker_cost_reconciliation")
        & grp["side"].fillna("").astype(str).str.upper().eq("RESET")
    ]
    if resets.empty:
        return None
    return resets.iloc[-1]


def _broker_fixed_cost_from_group(grp: pd.DataFrame) -> float:
    row = _broker_cost_reset_row(grp)
    if row is None:
        return 0.0
    price = _to_float(row.get("price"))
    quantity = _to_float(row.get("quantity"))
    return price if price > 0 else (_to_float(row.get("net_local")) / quantity if quantity > 0 else 0.0)


def _trade_is_after_reset(row, reset_row) -> bool:
    if reset_row is None:
        return False
    return (
        str(row.get("date") or ""), int(_to_float(row.get("_row_order")))
    ) > (
        str(reset_row.get("date") or ""), int(_to_float(reset_row.get("_row_order")))
    )


def _build_trade_position_summary(df: pd.DataFrame, chronological: bool = True) -> List[Dict[str, object]]:
    if df.empty:
        return []

    work = df.copy()
    for col in ["quantity", "price", "fee", "tax", "fx_rate", "net_local", "net_cny"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0.0)
    work["asset_code"] = work["asset_code"].astype(str).str.upper()
    work["side"] = work["side"].astype(str).str.upper()
    if "source_type" not in work.columns:
        work["source_type"] = ""
    work["_row_order"] = range(len(work))
    work["_trade_date"] = pd.to_datetime(work.get("date"), errors="coerce")
    sort_columns = ["asset_code", "_trade_date", "_row_order"] if chronological else ["asset_code", "_row_order"]
    work = work.sort_values(sort_columns, kind="mergesort")

    summaries: List[Dict[str, object]] = []
    for asset_code, grp in work.groupby("asset_code"):
        broker_reset = _broker_cost_reset_row(grp)
        fixed_cost_local = _broker_fixed_cost_from_group(grp)
        quantity = 0.0
        cost_local = 0.0
        realized_local = 0.0
        uncalibrated_sell_count = 0
        warnings: List[str] = []

        last_row = grp.iloc[-1]
        for _, row in grp.iterrows():
            side = row["side"]
            q = float(row["quantity"])
            net_local = float(row.get("net_local", 0.0))
            uses_fixed_cost = fixed_cost_local > 0 and _trade_is_after_reset(row, broker_reset)

            if side == "BUY":
                quantity += q
                cost_local = quantity * fixed_cost_local if uses_fixed_cost else cost_local + net_local
                continue

            if side == "RESET":
                quantity = q
                is_broker_reset = broker_reset is not None and int(row["_row_order"]) == int(broker_reset["_row_order"])
                cost_local = quantity * fixed_cost_local if is_broker_reset else net_local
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

            avg_local_before_sell = fixed_cost_local if uses_fixed_cost else (cost_local / quantity if quantity else 0.0)
            if fixed_cost_local > 0 and not uses_fixed_cost:
                uncalibrated_sell_count += 1
            else:
                realized_local += net_local - avg_local_before_sell * sell_qty

            cost_local -= avg_local_before_sell * sell_qty
            quantity -= sell_qty

            if abs(quantity) < 1e-10:
                quantity = 0.0
                cost_local = 0.0

        if fixed_cost_local > 0 and quantity > 0:
            cost_local = quantity * fixed_cost_local
        avg_cost_local = fixed_cost_local if fixed_cost_local > 0 and quantity > 0 else (cost_local / quantity if quantity > 0 else 0.0)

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
            "cost_source": "BROKER_FIXED_BASELINE" if fixed_cost_local > 0 else "TRADE_AVERAGE_COST",
            "realized_pnl_status": "UNCALIBRATED_BEFORE_BASELINE" if uncalibrated_sell_count > 0 else "OK",
            "uncalibrated_sell_count": uncalibrated_sell_count,
            "warnings": warnings,
        })

    summaries.sort(key=lambda item: (item["market"], item["asset_code"]))
    return summaries


def _annualized_return(return_pct_decimal: float, holding_days: int) -> Optional[float]:
    if holding_days <= 0:
        return None
    base = 1.0 + return_pct_decimal
    if base <= 0:
        return None
    try:
        return (math.pow(base, 365.0 / holding_days) - 1.0) * 100.0
    except (OverflowError, ValueError):
        return None


def _date_ordinal(value: object) -> Optional[int]:
    try:
        return date.fromisoformat(str(value or "")[:10]).toordinal()
    except ValueError:
        return None


def _ordinal_date(value: Optional[float]) -> str:
    if value is None or value <= 0:
        return ""
    try:
        return date.fromordinal(int(round(value))).isoformat()
    except (OverflowError, ValueError):
        return ""


def _build_asset_performance(df: pd.DataFrame) -> Dict[str, object]:
    work = df.copy()
    for col in ["quantity", "price", "fee", "tax", "fx_rate", "net_local"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0.0)
    for col in ["uid", "date", "asset_code", "asset_name", "market", "currency", "side", "source_type", "notes"]:
        if col not in work.columns:
            work[col] = ""
        work[col] = work[col].fillna("").astype(str)
    work["asset_code"] = work["asset_code"].str.upper()
    work["side"] = work["side"].str.upper()
    work["_row_order"] = range(len(work))
    work = work.sort_values(["asset_code", "date", "_row_order"], kind="mergesort")

    latest_assets = _latest_asset_snapshot_map(include_hidden=True)
    assets: List[Dict[str, object]] = []
    sell_events: List[Dict[str, object]] = []

    for asset_code, grp in work.groupby("asset_code"):
        broker_reset = _broker_cost_reset_row(grp)
        fixed_cost_local = _broker_fixed_cost_from_group(grp)
        quantity = 0.0
        cost_local = 0.0
        weighted_entry_ordinal = 0.0
        realized_local = 0.0
        realized_cny = 0.0
        uncalibrated_sell_count = 0
        total_buy_local = 0.0
        total_sell_local = 0.0
        total_fees_local = 0.0
        buy_count = 0
        sell_count = 0
        cost_source = "BROKER_FIXED_BASELINE" if fixed_cost_local > 0 else "TRADE_AVERAGE_COST"
        first_trade_date = ""
        last_trade_date = ""
        last_row = grp.iloc[-1]

        for _, row in grp.iterrows():
            side = str(row.get("side") or "").upper()
            trade_date = str(row.get("date") or "")
            trade_ordinal = _date_ordinal(trade_date)
            if trade_date and not first_trade_date:
                first_trade_date = trade_date
            if trade_date:
                last_trade_date = trade_date

            q = _to_float(row.get("quantity"))
            net_local = _to_float(row.get("net_local"))
            fee_local = _to_float(row.get("fee")) + _to_float(row.get("tax"))
            total_fees_local += fee_local
            uses_fixed_cost = fixed_cost_local > 0 and _trade_is_after_reset(row, broker_reset)

            if side == "BUY":
                previous_cost = cost_local
                quantity += q
                cost_local = quantity * fixed_cost_local if uses_fixed_cost else cost_local + net_local
                total_buy_local += q * fixed_cost_local if uses_fixed_cost else net_local
                buy_count += 1
                if cost_local > 0 and trade_ordinal:
                    weighted_entry_ordinal = (
                        (weighted_entry_ordinal * previous_cost) + (trade_ordinal * net_local)
                    ) / cost_local if previous_cost > 0 else float(trade_ordinal)
                continue

            if side == "RESET":
                quantity = q
                is_broker_reset = broker_reset is not None and int(row["_row_order"]) == int(broker_reset["_row_order"])
                cost_local = quantity * fixed_cost_local if is_broker_reset else net_local
                weighted_entry_ordinal = float(trade_ordinal or 0)
                if fixed_cost_local <= 0:
                    cost_source = "POSITION_RESET"
                continue

            if side != "SELL" or quantity <= 0:
                continue

            sell_count += 1
            sell_qty = min(q, quantity)
            avg_local_before_sell = fixed_cost_local if uses_fixed_cost else (cost_local / quantity if quantity else 0.0)
            sold_cost_local = avg_local_before_sell * sell_qty
            pnl_local = net_local - sold_cost_local
            total_sell_local += net_local

            entry_date = _ordinal_date(weighted_entry_ordinal)
            holding_days = 0
            if trade_ordinal and weighted_entry_ordinal:
                holding_days = max(int(trade_ordinal - weighted_entry_ordinal), 0)
            return_pct = (pnl_local / sold_cost_local) if sold_cost_local > 0 else 0.0
            annualized = _annualized_return(return_pct, holding_days)
            fx_rate = _trade_fx_to_cny(row.to_dict())
            pnl_cny = round(pnl_local * fx_rate, 2)
            if fixed_cost_local > 0 and not uses_fixed_cost:
                uncalibrated_sell_count += 1
            else:
                realized_local += pnl_local
                realized_cny += pnl_cny
                sell_events.append({
                    "uid": str(row.get("uid") or ""),
                    "date": trade_date,
                    "asset_code": asset_code,
                    "asset_name": str(row.get("asset_name") or ""),
                    "market": str(row.get("market") or ""),
                    "currency": str(row.get("currency") or ""),
                    "quantity": round(sell_qty, 8),
                    "avg_cost_local": round(avg_local_before_sell, 6),
                    "sold_cost_local": round(sold_cost_local, 6),
                    "proceeds_local": round(net_local, 6),
                    "realized_pnl_local": round(pnl_local, 6),
                    "realized_pnl_cny": pnl_cny,
                    "return_pct": round(return_pct * 100, 2),
                    "annualized_return_pct": round(annualized, 2) if annualized is not None else None,
                    "holding_days": holding_days,
                    "avg_entry_date": entry_date,
                    "notes": str(row.get("notes") or ""),
                    "cost_source": "BROKER_FIXED_BASELINE" if fixed_cost_local > 0 else "TRADE_AVERAGE_COST",
                })

            cost_local -= sold_cost_local
            quantity -= sell_qty
            if abs(quantity) < 1e-10:
                quantity = 0.0
                cost_local = 0.0
                weighted_entry_ordinal = 0.0

        latest = latest_assets.get(asset_code, {})
        market = str(last_row.get("market") or latest.get("market") or "")
        currency = str(last_row.get("currency") or latest.get("currency") or "CNY").upper()
        fallback_price = _to_float(latest.get("price")) or (cost_local / quantity if quantity > 0 else _to_float(last_row.get("price")))
        current_price = _latest_asset_price(asset_code, market, currency, fallback_price) if quantity > 0 else fallback_price
        fx_rate = _latest_asset_fx(currency, _to_float(latest.get("fx_rate")) or 1.0)
        if fixed_cost_local > 0 and quantity > 0:
            cost_local = quantity * fixed_cost_local
        market_value_local = quantity * current_price
        unrealized_local = market_value_local - cost_local if quantity > 0 else 0.0
        total_pnl_local = realized_local + unrealized_local
        unrealized_cny = round(unrealized_local * fx_rate, 2)
        total_pnl_cny = round(realized_cny + unrealized_cny, 2)
        avg_cost_local = fixed_cost_local if fixed_cost_local > 0 and quantity > 0 else (cost_local / quantity if quantity > 0 else 0.0)
        current_return_pct = (unrealized_local / cost_local) if cost_local > 0 else 0.0
        current_holding_days = 0
        today_ord = date.today().toordinal()
        if weighted_entry_ordinal and quantity > 0:
            current_holding_days = max(int(today_ord - weighted_entry_ordinal), 0)
        current_annualized = _annualized_return(current_return_pct, current_holding_days)
        lifecycle_base = total_buy_local if total_buy_local > 0 else cost_local
        lifecycle_return_pct = (total_pnl_local / lifecycle_base) if lifecycle_base > 0 else 0.0
        lifecycle_start_ord = _date_ordinal(first_trade_date)
        lifecycle_days = max(today_ord - lifecycle_start_ord, 0) if lifecycle_start_ord else 0
        lifecycle_annualized = _annualized_return(lifecycle_return_pct, lifecycle_days)

        assets.append({
            "asset_code": asset_code,
            "asset_name": str(last_row.get("asset_name") or latest.get("asset_name") or ""),
            "market": market,
            "currency": currency,
            "position_qty": round(quantity, 8),
            "avg_cost_local": round(avg_cost_local, 6),
            "position_cost_local": round(cost_local, 6),
            "position_cost_cny": round(cost_local * fx_rate, 2),
            "current_price": round(current_price, 6),
            "market_value_local": round(market_value_local, 6),
            "market_value_cny": round(market_value_local * fx_rate, 2),
            "realized_pnl_local": round(realized_local, 6),
            "realized_pnl_cny": round(realized_cny, 2),
            "unrealized_pnl_local": round(unrealized_local, 6),
            "unrealized_pnl_cny": unrealized_cny,
            "total_pnl_local": round(total_pnl_local, 6),
            "total_pnl_cny": total_pnl_cny,
            "current_return_pct": round(current_return_pct * 100, 2),
            "current_annualized_return_pct": round(current_annualized, 2) if current_annualized is not None else None,
            "lifecycle_return_pct": round(lifecycle_return_pct * 100, 2),
            "lifecycle_annualized_return_pct": round(lifecycle_annualized, 2) if lifecycle_annualized is not None else None,
            "current_holding_days": current_holding_days,
            "lifecycle_days": lifecycle_days,
            "avg_entry_date": _ordinal_date(weighted_entry_ordinal),
            "first_trade_date": first_trade_date,
            "last_trade_date": last_trade_date,
            "buy_count": buy_count,
            "sell_count": sell_count,
            "trade_count": int(len(grp)),
            "total_buy_local": round(total_buy_local, 6),
            "total_sell_local": round(total_sell_local, 6),
            "total_fees_local": round(total_fees_local, 6),
            "status": "OPEN" if quantity > 0 else "CLOSED",
            "cost_method": "FIXED_BROKER_BASELINE" if fixed_cost_local > 0 else "AVERAGE_COST",
            "cost_source": cost_source,
            "realized_pnl_status": "UNCALIBRATED_BEFORE_BASELINE" if uncalibrated_sell_count > 0 else "OK",
            "uncalibrated_sell_count": uncalibrated_sell_count,
        })

    assets.sort(key=lambda item: _to_float(item.get("total_pnl_cny")), reverse=True)
    sell_events.sort(key=lambda item: str(item.get("date") or ""), reverse=True)
    summary = {
        "asset_count": len(assets),
        "open_asset_count": len([item for item in assets if item["status"] == "OPEN"]),
        "closed_asset_count": len([item for item in assets if item["status"] == "CLOSED"]),
        "realized_pnl_cny": round(sum(_to_float(item.get("realized_pnl_cny")) for item in assets), 2),
        "unrealized_pnl_cny": round(sum(_to_float(item.get("unrealized_pnl_cny")) for item in assets), 2),
        "total_pnl_cny": round(sum(_to_float(item.get("total_pnl_cny")) for item in assets), 2),
        "market_value_cny": round(sum(_to_float(item.get("market_value_cny")) for item in assets), 2),
        "sell_event_count": len(sell_events),
        "cost_method": "AVERAGE_COST",
    }
    return {"summary": summary, "assets": assets, "sell_events": sell_events}


def _latest_asset_price(asset_code: str, market: str, currency: str, fallback_price: float) -> float:
    market_enum = normalize_market(market)
    if market_enum in {Market.US, Market.CN_A, Market.HK}:
        local = _ensure_market_data_repository().prices.latest_close(asset_code, market_enum, date.today(), allow_stale_days=-1)
        if local is not None:
            return _extract_price(local.data)
        result = registry.get_latest_price(
            asset_code,
            market=market_enum,
            asset_type=AssetType.EQUITY,
            as_of=date.today(),
            mode="close",
            allow_stale_days=7,
            currency_hint=currency,
        )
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
        linked_trades = pd.DataFrame()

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

        if status == "EXECUTED" and not linked_trades.empty:
            for trade in linked_trades.fillna("").to_dict(orient="records"):
                _apply_trade_to_canonical_position(trade, reverse=True)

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
        for trade in trade_rows:
            _apply_trade_to_canonical_position(trade)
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

