import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "asset"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ASSET_DIR) not in sys.path:
    sys.path.insert(0, str(ASSET_DIR))

from storage.manager import StorageManager


class StorageManagerProviderDataTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = StorageManager(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_provider_prices_us_upserts_by_symbol_and_date(self):
        self.storage.save_provider_prices_us([
            {"ticker": "NVDA", "time": "2026-05-29", "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100},
            {"ticker": "NVDA", "time": "2026-05-30", "open": 11, "high": 13, "low": 10, "close": 12, "volume": 120},
        ])
        self.storage.save_provider_prices_us([
            {"ticker": "NVDA", "time": "2026-05-30", "open": 11, "high": 14, "low": 10, "close": 12.5, "volume": 125},
        ])

        df = self.storage.load_provider_prices_us("NVDA")
        self.assertEqual(len(df), 2)
        latest = df[df["date"] == "2026-05-30"].iloc[0]
        self.assertEqual(float(latest["close"]), 12.5)
        self.assertTrue(self.storage.provider_prices_us_path.exists())

    def test_save_provider_financial_metrics_us_upserts_by_ticker_period_and_report_period(self):
        self.storage.save_provider_financial_metrics_us([
            {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "market_cap": 1000},
            {"ticker": "NVDA", "report_period": "2026-05-31", "period": "ttm", "market_cap": 1200},
        ])
        self.storage.save_provider_financial_metrics_us([
            {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "market_cap": 1100},
        ])

        rows = self.storage.load_provider_financial_metrics_us(symbol="NVDA")
        annual_rows = [row for row in rows if row["period"] == "annual"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(annual_rows), 1)
        self.assertEqual(annual_rows[0]["market_cap"], 1100)
        self.assertTrue(self.storage.provider_financial_metrics_us_path.exists())

    def test_save_provider_line_items_us_upserts_by_ticker_period_and_report_period(self):
        self.storage.save_provider_line_items_us([
            {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "revenue": 1000},
        ])
        self.storage.save_provider_line_items_us([
            {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "revenue": 1100},
        ])

        rows = self.storage.load_provider_line_items_us(symbol="NVDA", period="annual")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["revenue"], 1100)

    def test_save_provider_company_facts_us_merges_by_ticker(self):
        self.storage.save_provider_company_facts_us({"ticker": "NVDA", "name": "NVIDIA", "market_cap": 1000})
        self.storage.save_provider_company_facts_us({"ticker": "NVDA", "website_url": "https://nvidia.com"})

        row = self.storage.load_provider_company_facts_us("NVDA")
        self.assertEqual(row["name"], "NVIDIA")
        self.assertEqual(row["market_cap"], 1000)
        self.assertEqual(row["website_url"], "https://nvidia.com")


if __name__ == "__main__":
    unittest.main()