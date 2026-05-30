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
        self.portfolio_groups_path = self.base_dir / "portfolio_groups.json"
        self.asset_visibility_path = self.base_dir / "asset_visibility.csv"
        self.rebalance_events_path = self.base_dir / "rebalance_events.csv"
        self.rebalance_orders_path = self.base_dir / "rebalance_orders.csv"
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
            self.portfolio_groups_path,
            self.asset_visibility_path,
            self.rebalance_events_path,
            self.rebalance_orders_path,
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
