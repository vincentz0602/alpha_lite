import json
import pandas as pd
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

from storage.models import AssetConfig

class StorageManager:
    def __init__(self, onedrive_dir: str | Path):
        self.base_dir = Path(onedrive_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        
        self.config_path = self.base_dir / "assets_config.json"
        self.snapshots_path = self.base_dir / "snapshots.csv"
        self.valuations_path = self.base_dir / "valuations.csv"
        self.trades_path = self.base_dir / "trades.csv"
        self.fee_policy_path = self.base_dir / "fee_policy.json"
        self.historical_prices_path = self.base_dir / "historical_prices.csv"
        self.historical_fx_path = self.base_dir / "historical_fx.csv"
        self.cashflows_path = self.base_dir / "cashflows.csv"
        self.cached_prices_path = self.base_dir / "cached_prices.csv"
        self.provider_cache_path = self.base_dir / "provider_cache.csv"
        self.provider_prices_us_path = self.base_dir / "provider_prices_us.csv"
        self.provider_financial_metrics_us_path = self.base_dir / "provider_financial_metrics_us.jsonl"
        self.provider_line_items_us_path = self.base_dir / "provider_line_items_us.jsonl"
        self.provider_company_facts_us_path = self.base_dir / "provider_company_facts_us.json"
        self.agent_runs_path = self.base_dir / "agent_runs.jsonl"
        self.agent_actions_path = self.base_dir / "agent_actions.jsonl"
        self.agent_results_path = self.base_dir / "agent_results.jsonl"
        self.portfolio_groups_path = self.base_dir / "portfolio_groups.json"
        self.asset_visibility_path = self.base_dir / "asset_visibility.csv"
        self.rebalance_events_path = self.base_dir / "rebalance_events.csv"
        self.rebalance_orders_path = self.base_dir / "rebalance_orders.csv"
        self.capital_rotations_path = self.base_dir / "capital_rotations.csv"
        self.trade_undo_stack_path = self.base_dir / "trade_undo_stack.json"
        self.trade_redo_stack_path = self.base_dir / "trade_redo_stack.json"
        self.trade_action_log_path = self.base_dir / "trade_action_log.jsonl"
        self.backup_dir = self.base_dir / "backup"

    def _backup(self):
        """Create a backup of current data files before mutation."""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        for p in [
            self.snapshots_path,
            self.valuations_path,
            self.trades_path,
            self.cashflows_path,
            self.config_path,
            self.fee_policy_path,
            self.historical_prices_path,
            self.historical_fx_path,
            self.cached_prices_path,
            self.provider_cache_path,
            self.provider_prices_us_path,
            self.provider_financial_metrics_us_path,
            self.provider_line_items_us_path,
            self.provider_company_facts_us_path,
            self.agent_runs_path,
            self.agent_actions_path,
            self.agent_results_path,
            self.portfolio_groups_path,
            self.asset_visibility_path,
            self.rebalance_events_path,
            self.rebalance_orders_path,
            self.capital_rotations_path,
            self.trade_undo_stack_path,
            self.trade_redo_stack_path,
            self.trade_action_log_path,
        ]:
            if p.exists():
                shutil.copy2(p, self.backup_dir / f"{p.name}.{ts}.bak")

    def init_defaults(self):
        if not self.config_path.exists():
            default_config = {
                "version": "1.0",
                "assets": [
                    {"code": "CASH_CNY", "name": "国内预留现金", "layer": "第一层", "market": "现金", "currency": "CNY"},
                    {"code": "SGOV", "name": "SGOV 美债活期", "layer": "第一层", "market": "美股", "currency": "USD"},
                    {"code": "FUND_006966", "name": "公募底仓 006966", "layer": "第二层", "market": "A股", "currency": "CNY"},
                    {"code": "PDD", "name": "拼多多", "layer": "第三层", "market": "美股", "currency": "USD"},
                    {"code": "BTG", "name": "B2Gold", "layer": "第三层", "market": "美股", "currency": "USD"},
                    {"code": "0700.HK", "name": "腾讯控股", "layer": "第三层", "market": "港股", "currency": "HKD"},
                    {"code": "600519", "name": "贵州茅台", "layer": "第三层", "market": "A股", "currency": "CNY"},
                    {"code": "TME", "name": "腾讯音乐", "layer": "第三层", "market": "美股", "currency": "USD"}
                ]
            }
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(default_config, f, ensure_ascii=False, indent=2)

    def load_config(self) -> AssetConfig:
        if not self.config_path.exists():
            self.init_defaults()
        with open(self.config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return AssetConfig(**data)

    def _read_csv_safe(self, path: Path, default_columns: List[str]) -> pd.DataFrame:
        if path.exists():
            return pd.read_csv(path)
        return pd.DataFrame(columns=default_columns)

    def _append_csv_safe(self, path: Path, df_new: pd.DataFrame, unique_cols: List[str] = None):
        """Append to CSV idola-safely based on unique_cols keys"""
        self._backup()
        if not path.exists():
            df_new.to_csv(path, index=False)
            return

        df_exist = pd.read_csv(path)
        df_combined = pd.concat([df_exist, df_new], ignore_index=True)
        
        # Ensure unique_cols are of the same type (string) so drop_duplicates works accurately 
        # (prevents issue where read_csv makes a code 600519 into int, while new entry is string)
        if unique_cols:
            for col in unique_cols:
                df_combined[col] = df_combined[col].astype(str)
            df_combined.drop_duplicates(subset=unique_cols, keep="last", inplace=True)
        
        df_combined.to_csv(path, index=False)

    def save_valuations(self, valuations_df: pd.DataFrame):
        self._append_csv_safe(
            self.valuations_path, 
            valuations_df, 
            unique_cols=["date", "asset_code"]
        )

    def save_snapshots(self, snapshots_df: pd.DataFrame):
        self._append_csv_safe(
            self.snapshots_path, 
            snapshots_df, 
            unique_cols=["date"]
        )

    def load_provider_prices_us(self, symbol: Optional[str] = None) -> pd.DataFrame:
        df = self._read_csv_safe(
            self.provider_prices_us_path,
            ["symbol", "date", "open", "high", "low", "close", "volume", "provider_id", "market", "period_type", "updated_at"],
        )
        if symbol:
            return df[df["symbol"].astype(str).str.upper() == str(symbol).upper()].copy()
        return df

    def save_provider_prices_us(self, rows: List[Dict[str, Any]]):
        if not rows:
            return
        normalized_rows = []
        now = datetime.now().isoformat(timespec="seconds")
        for row in rows:
            normalized_rows.append({
                "symbol": str(row.get("symbol") or row.get("ticker") or "").upper(),
                "date": row.get("date") or row.get("time") or "",
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
                "provider_id": row.get("provider_id") or row.get("source") or "fmp",
                "market": row.get("market") or "US",
                "period_type": row.get("period_type") or "daily",
                "updated_at": row.get("updated_at") or now,
            })
        df_new = pd.DataFrame(normalized_rows)
        self._append_csv_safe(self.provider_prices_us_path, df_new, unique_cols=["symbol", "date"])

    def load_provider_financial_metrics_us(self, symbol: Optional[str] = None, period: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self._read_jsonl_safe(self.provider_financial_metrics_us_path)
        if symbol:
            rows = [row for row in rows if str(row.get("ticker") or row.get("symbol") or "").upper() == str(symbol).upper()]
        if period:
            rows = [row for row in rows if str(row.get("period") or "").lower() == str(period).lower()]
        return rows

    def save_provider_financial_metrics_us(self, rows: List[Dict[str, Any]]):
        if not rows:
            return
        normalized_rows = []
        now = datetime.now().isoformat(timespec="seconds")
        for row in rows:
            normalized = dict(row)
            normalized["ticker"] = str(row.get("ticker") or row.get("symbol") or "").upper()
            normalized["report_period"] = str(row.get("report_period") or row.get("date") or "")
            normalized["period"] = str(row.get("period") or "annual")
            normalized["updated_at"] = row.get("updated_at") or now
            normalized_rows.append(normalized)
        self._upsert_jsonl_safe(self.provider_financial_metrics_us_path, normalized_rows, unique_cols=["ticker", "report_period", "period"])

    def load_provider_line_items_us(self, symbol: Optional[str] = None, period: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self._read_jsonl_safe(self.provider_line_items_us_path)
        if symbol:
            rows = [row for row in rows if str(row.get("ticker") or row.get("symbol") or "").upper() == str(symbol).upper()]
        if period:
            rows = [row for row in rows if str(row.get("period") or "").lower() == str(period).lower()]
        return rows

    def save_provider_line_items_us(self, rows: List[Dict[str, Any]]):
        if not rows:
            return
        normalized_rows = []
        now = datetime.now().isoformat(timespec="seconds")
        for row in rows:
            normalized = dict(row)
            normalized["ticker"] = str(row.get("ticker") or row.get("symbol") or "").upper()
            normalized["report_period"] = str(row.get("report_period") or row.get("date") or "")
            normalized["period"] = str(row.get("period") or "annual")
            normalized["updated_at"] = row.get("updated_at") or now
            normalized_rows.append(normalized)
        self._upsert_jsonl_safe(self.provider_line_items_us_path, normalized_rows, unique_cols=["ticker", "report_period", "period"])

    def load_provider_company_facts_us(self, symbol: Optional[str] = None):
        data = self._read_json_safe(self.provider_company_facts_us_path, {})
        if not isinstance(data, dict):
            return {} if symbol else {}
        if symbol:
            return data.get(str(symbol).upper(), {})
        return data

    def save_provider_company_facts_us(self, rows: List[Dict[str, Any]] | Dict[str, Any]):
        if isinstance(rows, dict):
            rows = [rows]
        if not rows:
            return
        current = self._read_json_safe(self.provider_company_facts_us_path, {})
        if not isinstance(current, dict):
            current = {}
        now = datetime.now().isoformat(timespec="seconds")
        for row in rows:
            ticker = str(row.get("ticker") or row.get("symbol") or "").upper()
            if not ticker:
                continue
            normalized = dict(current.get(ticker, {}))
            normalized.update(row)
            normalized["ticker"] = ticker
            normalized["updated_at"] = row.get("updated_at") or now
            current[ticker] = normalized
        self._write_json_safe(self.provider_company_facts_us_path, current)

    def load_agent_runs(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        rows = self._read_jsonl_safe(self.agent_runs_path)
        rows.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
        if limit is not None:
            return rows[: max(int(limit), 0)]
        return rows

    def load_agent_run(self, run_id: str) -> Dict[str, Any]:
        for row in self._read_jsonl_safe(self.agent_runs_path):
            if str(row.get("run_id") or "") == str(run_id or ""):
                return row
        return {}

    def save_agent_run(self, row: Dict[str, Any]):
        if not row or not row.get("run_id"):
            return
        normalized = dict(row)
        normalized["run_id"] = str(row.get("run_id"))
        normalized["ticker"] = str(row.get("ticker") or "").upper()
        normalized["updated_at"] = row.get("updated_at") or datetime.now().isoformat(timespec="seconds")
        if not normalized.get("created_at"):
            normalized["created_at"] = normalized["updated_at"]
        self._upsert_jsonl_safe(self.agent_runs_path, [normalized], unique_cols=["run_id"])

    def load_agent_actions(self, request_id: Optional[str] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        rows = self._read_jsonl_safe(self.agent_actions_path)
        if request_id:
            rows = [row for row in rows if str(row.get("request_id") or "") == str(request_id)]
        rows.sort(key=lambda row: str(row.get("created_at") or ""))
        if limit is not None:
            return rows[-max(int(limit), 0):]
        return rows

    def save_agent_action(self, row: Dict[str, Any]):
        if not row or not row.get("action_id"):
            return
        normalized = dict(row)
        normalized["action_id"] = str(row.get("action_id"))
        normalized["request_id"] = str(row.get("request_id") or "")
        normalized["created_at"] = row.get("created_at") or datetime.now().astimezone().isoformat(timespec="seconds")
        self._upsert_jsonl_safe(self.agent_actions_path, [normalized], unique_cols=["action_id"])

    def load_agent_result(self, result_ref: str) -> Dict[str, Any]:
        for row in self._read_jsonl_safe(self.agent_results_path):
            if str(row.get("result_ref") or "") == str(result_ref or ""):
                return row
        return {}

    def save_agent_result(self, row: Dict[str, Any]):
        if not row or not row.get("result_ref"):
            return
        normalized = dict(row)
        normalized["result_ref"] = str(row.get("result_ref"))
        normalized["created_at"] = row.get("created_at") or datetime.now().astimezone().isoformat(timespec="seconds")
        self._upsert_jsonl_safe(self.agent_results_path, [normalized], unique_cols=["result_ref"])

    def _read_jsonl_safe(self, path: Path) -> List[Dict[str, Any]]:
        if not path.exists():
            return []
        rows: List[Dict[str, Any]] = []
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    rows.append(value)
        return rows

    def _upsert_jsonl_safe(self, path: Path, rows_new: List[Dict[str, Any]], unique_cols: List[str]):
        self._backup()
        rows = self._read_jsonl_safe(path)
        index: Dict[tuple[str, ...], Dict[str, Any]] = {}
        for row in rows:
            key = tuple(str(row.get(col) or "") for col in unique_cols)
            index[key] = row
        for row in rows_new:
            key = tuple(str(row.get(col) or "") for col in unique_cols)
            index[key] = row
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            for row in index.values():
                handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    def _read_json_safe(self, path: Path, default: Any):
        if not path.exists():
            return default
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError):
            return default

    def _write_json_safe(self, path: Path, value: Any):
        self._backup()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, default=str)
