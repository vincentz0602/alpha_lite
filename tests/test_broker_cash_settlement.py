import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "asset"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ASSET_DIR))

import app.api as api
from storage.manager import StorageManager


class BrokerCashSettlementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.storage = StorageManager(self.temp.name)
        self.storage.init_defaults()
        api.storage_mgr = self.storage
        self.original_price = api._latest_asset_price
        self.original_fx = api._latest_asset_fx
        api._latest_asset_price = lambda _code, _market, _currency, fallback: fallback or 1.0
        api._latest_asset_fx = lambda currency, _fallback: 1.0 if currency == "CNY" else 7.0

    def tearDown(self):
        api._latest_asset_price = self.original_price
        api._latest_asset_fx = self.original_fx
        self.temp.cleanup()

    def test_sell_credits_matching_currency_broker_cash_account(self):
        self.storage.save_valuations(pd.DataFrame([{
            "uid": "broker-cash-cny", "date": "2026-08-13",
            "asset_code": "BROKER_CASH_CNY", "asset_name": "人民币股票账户现金",
            "asset_type": "现金 (Cash)", "layer": "第一层", "market": "股票账户现金",
            "currency": "CNY", "quantity": 0, "price": 1, "fx_rate": 1, "value_cny": 0,
        }]))
        api.add_trade(api.TradeEntry(
            trade_date="2026-06-10", asset_code="600162", asset_name="香江控股",
            market="A股", currency="CNY", side="BUY", quantity=100, price=3.61,
        ))
        api.add_trade(api.TradeEntry(
            trade_date="2026-08-13", asset_code="600162", asset_name="香江控股",
            market="A股", currency="CNY", side="SELL", quantity=100, price=4.69,
            settlement_account="BROKER_CASH_CNY",
        ))

        valuations = self.storage._read_csv_safe(self.storage.valuations_path, [])
        cash = valuations[
            valuations["asset_code"].astype(str).eq("BROKER_CASH_CNY")
        ].sort_values("date").iloc[-1]
        self.assertEqual(float(cash["quantity"]), 469.0)
        summary = api.get_trade_position_summary()
        self.assertFalse(any(row["asset_code"] == "600162" for row in summary))


if __name__ == "__main__":
    unittest.main()
