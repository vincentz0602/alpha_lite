import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers.fmp.client import FMPClient


class StubFMPClient(FMPClient):
    def __init__(self):
        self.api_key = "test-key"
        self.timeout = 1
        self.calls = []

    def get(self, path: str, **params):
        self.calls.append((path, params))
        if path == "historical-price-eod/full":
            return [
                {"date": "2026-05-30", "open": 11.0, "high": 12.0, "low": 10.5, "close": 11.8, "volume": 100},
                {"date": "2026-05-29", "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.8, "volume": 90},
                {"date": "2026-05-28", "open": None, "high": 10.0, "low": 9.0, "close": 9.8, "volume": 80},
            ]
        if path == "ratios":
            return [{"symbol": params["symbol"], "period": params["period"], "limit_seen": params["limit"]}]
        if path == "ratios-ttm":
            return [{"symbol": params["symbol"], "limit_seen": params["limit"]}]
        if path == "financial-growth":
            return [{"symbol": params["symbol"], "period": params["period"], "limit_seen": params["limit"]}]
        return []


class FMPClientHelperTests(unittest.TestCase):
    def setUp(self):
        self.client = StubFMPClient()

    def test_historical_price_bars_normalizes_dates_filters_incomplete_rows_and_sorts_ascending(self):
        rows = self.client.historical_price_bars("NVDA", date(2026, 5, 29), "2026-05-30")

        self.assertEqual(self.client.calls[0][0], "historical-price-eod/full")
        self.assertEqual(
            self.client.calls[0][1],
            {"symbol": "NVDA", "from": "2026-05-29", "to": "2026-05-30"},
        )
        self.assertEqual([row["date"] for row in rows], ["2026-05-29", "2026-05-30"])
        self.assertTrue(all(row["open"] is not None for row in rows))

    def test_ratios_helper_uses_ratios_endpoint(self):
        rows = self.client.ratios("NVDA", period="quarter", limit=2)

        self.assertEqual(self.client.calls[0], ("ratios", {"symbol": "NVDA", "period": "quarter", "limit": 2}))
        self.assertEqual(rows[0]["period"], "quarter")

    def test_ratios_ttm_helper_uses_ttm_endpoint(self):
        rows = self.client.ratios_ttm("NVDA", limit=3)

        self.assertEqual(self.client.calls[0], ("ratios-ttm", {"symbol": "NVDA", "limit": 3}))
        self.assertEqual(rows[0]["limit_seen"], 3)

    def test_financial_growth_helper_uses_growth_endpoint(self):
        rows = self.client.financial_growth("NVDA", period="annual", limit=4)

        self.assertEqual(self.client.calls[0], ("financial-growth", {"symbol": "NVDA", "period": "annual", "limit": 4}))
        self.assertEqual(rows[0]["limit_seen"], 4)


if __name__ == "__main__":
    unittest.main()