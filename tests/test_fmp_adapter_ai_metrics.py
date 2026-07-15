import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from providers.adapters.fmp_adapter import FMPAdapter
from providers.contracts import AssetType, DataCategory, DataRequest, Market


class StubFMPClient:
    def historical_price_bars(self, symbol, start_date, end_date):
        return [
            {"date": "2026-05-29", "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.8, "volume": 90},
            {"date": "2026-05-30", "open": 11.0, "high": 12.0, "low": 10.5, "close": 11.8, "volume": 100},
        ]

    def quote(self, symbol):
        return {"symbol": symbol, "marketCap": 1000.0, "price": 50.0}

    def get(self, path, **params):
        if path == "profile":
            return [{"symbol": params["symbol"], "currency": "USD", "marketCap": 990.0, "companyName": "NVIDIA", "description": "Designs accelerated computing platforms.", "ceo": "Jensen Huang", "cik": "0001045810", "industry": "Semiconductors", "sector": "Technology", "exchangeFullName": "NASDAQ", "exchange": "NASDAQ", "isActivelyTrading": True, "ipoDate": "1999-01-22", "city": "Santa Clara", "state": "CA", "country": "US", "fullTimeEmployees": 30000, "website": "https://nvidia.com", "isEtf": False, "isFund": False, "isAdr": False}]
        if path == "balance-sheet-statement":
            return [{"date": "2025-12-31", "reportedCurrency": "USD", "cashAndCashEquivalents": 200.0, "totalDebt": 50.0, "totalStockholdersEquity": 500.0, "totalEquity": 500.0, "totalAssets": 900.0, "totalLiabilities": 400.0, "totalCurrentAssets": 300.0, "totalCurrentLiabilities": 120.0, "goodwillAndIntangibleAssets": 40.0}]
        return []

    @staticmethod
    def _first_dict(data):
        return data[0] if isinstance(data, list) and data else data

    def key_metrics(self, symbol, period="annual", limit=5):
        return [{
            "date": "2025-12-31",
            "reportedCurrency": "USD",
            "marketCap": 1200.0,
            "enterpriseValue": 1500.0,
            "evToEBITDA": 18.0,
            "evToSales": 8.0,
            "freeCashFlowYield": 0.03,
            "returnOnEquity": 0.22,
            "returnOnAssets": 0.11,
            "returnOnInvestedCapital": 0.15,
            "daysOfSalesOutstanding": 20.0,
            "operatingCycle": 50.0,
            "currentRatio": 1.7,
            "debtToEquity": 0.4,
        }]

    def ratios(self, symbol, period="annual", limit=5):
        return [{
            "date": "2025-12-31",
            "reportedCurrency": "USD",
            "priceToEarningsRatio": 25.0,
            "priceToBookRatio": 8.0,
            "priceToSalesRatio": 10.0,
            "grossProfitMargin": 0.7,
            "operatingProfitMargin": 0.35,
            "netProfitMargin": 0.29,
            "assetTurnover": 0.8,
            "inventoryTurnover": 6.0,
            "receivablesTurnover": 8.0,
            "workingCapitalTurnoverRatio": 2.0,
            "currentRatio": 1.8,
            "quickRatio": 1.5,
            "cashRatio": 1.1,
            "operatingCashFlowRatio": 0.6,
            "debtToEquityRatio": 0.45,
            "debtToAssetsRatio": 0.22,
            "interestCoverageRatio": 12.0,
            "dividendPayoutRatio": 0.1,
            "netIncomePerShare": 4.2,
            "bookValuePerShare": 6.5,
            "freeCashFlowPerShare": 3.3,
            "forwardPriceToEarningsGrowthRatio": 1.3,
        }]

    def ratios_ttm(self, symbol, limit=5):
        return [{
            "priceToEarningsRatioTTM": 24.0,
            "priceToBookRatioTTM": 7.5,
            "priceToSalesRatioTTM": 9.8,
            "grossProfitMarginTTM": 0.69,
            "operatingProfitMarginTTM": 0.34,
            "netProfitMarginTTM": 0.28,
            "assetTurnoverTTM": 0.82,
            "inventoryTurnoverTTM": 6.2,
            "receivablesTurnoverTTM": 8.4,
            "workingCapitalTurnoverRatioTTM": 2.1,
            "currentRatioTTM": 1.75,
            "quickRatioTTM": 1.45,
            "cashRatioTTM": 1.05,
            "operatingCashFlowRatioTTM": 0.58,
            "debtToEquityRatioTTM": 0.42,
            "debtToAssetsRatioTTM": 0.21,
            "interestCoverageRatioTTM": 11.5,
            "dividendPayoutRatioTTM": 0.11,
            "netIncomePerShareTTM": 4.1,
            "bookValuePerShareTTM": 6.4,
            "freeCashFlowPerShareTTM": 3.1,
            "enterpriseValueTTM": 1480.0,
            "forwardPriceToEarningsGrowthRatioTTM": 1.2,
        }]

    def financial_growth(self, symbol, period="annual", limit=5):
        return [{
            "date": "2025-12-31",
            "revenueGrowth": 0.18,
            "netIncomeGrowth": 0.2,
            "bookValueperShareGrowth": 0.12,
            "epsgrowth": 0.21,
            "freeCashFlowGrowth": 0.16,
            "operatingIncomeGrowth": 0.17,
            "ebitdaGrowth": 0.15,
        }]

    def income_statement(self, symbol, period="annual", limit=5):
        return [{
            "date": "2025-12-31",
            "reportedCurrency": "USD",
            "revenue": 1000.0,
            "eps": 4.2,
            "netIncome": 290.0,
            "operatingIncome": 350.0,
            "grossProfit": 700.0,
            "weightedAverageShsOutDil": 20.0,
            "weightedAverageShsOut": 21.0,
            "ebit": 340.0,
            "ebitda": 360.0,
            "researchAndDevelopmentExpenses": 120.0,
            "depreciationAndAmortization": 15.0,
            "interestExpense": 5.0,
        }]

    def cash_flow_statement(self, symbol, period="annual", limit=5):
        return [{
            "date": "2025-12-31",
            "reportedCurrency": "USD",
            "freeCashFlow": 180.0,
            "capitalExpenditure": -20.0,
            "depreciationAndAmortization": 18.0,
            "netCommonStockIssuance": -10.0,
            "netDividendsPaid": -8.0,
        }]


class FMPAdapterAiMetricsTests(unittest.TestCase):
    def setUp(self):
        self.adapter = FMPAdapter(client=StubFMPClient())

    def test_price_bars_fetch_returns_normalized_ohlcv_rows(self):
        result = self.adapter.fetch(DataRequest(
            category=DataCategory.PRICE_BARS,
            symbol="NVDA",
            market=Market.US,
            asset_type=AssetType.EQUITY,
            params={"start_date": "2026-05-29", "end_date": "2026-05-30"},
        ))

        self.assertTrue(result.ok)
        self.assertEqual(len(result.data), 2)
        self.assertEqual(result.data[0]["ticker"], "NVDA")
        self.assertEqual(result.data[0]["time"], "2026-05-29")
        self.assertEqual(result.data[1]["close"], 11.8)

    def test_financial_metrics_fetch_returns_normalized_annual_metrics(self):
        result = self.adapter.fetch(DataRequest(
            category=DataCategory.FINANCIAL_METRICS,
            symbol="NVDA",
            market=Market.US,
            asset_type=AssetType.EQUITY,
            period="annual",
            limit=1,
            as_of=date(2026, 5, 31),
        ))

        self.assertTrue(result.ok)
        self.assertEqual(len(result.data), 1)
        row = result.data[0]
        self.assertEqual(row["ticker"], "NVDA")
        self.assertEqual(row["report_period"], "2025-12-31")
        self.assertEqual(row["market_cap"], 1200.0)
        self.assertEqual(row["price_to_earnings_ratio"], 25.0)
        self.assertEqual(row["revenue_growth"], 0.18)
        self.assertEqual(row["free_cash_flow_per_share"], 3.3)

    def test_financial_metrics_fetch_supports_ttm_shape(self):
        result = self.adapter.fetch(DataRequest(
            category=DataCategory.FINANCIAL_METRICS,
            symbol="NVDA",
            market=Market.US,
            asset_type=AssetType.EQUITY,
            period="ttm",
            limit=1,
            as_of=date(2026, 5, 31),
        ))

        self.assertTrue(result.ok)
        row = result.data[0]
        self.assertEqual(row["period"], "ttm")
        self.assertEqual(row["enterprise_value"], 1500.0)
        self.assertEqual(row["price_to_earnings_ratio"], 24.0)
        self.assertEqual(row["current_ratio"], 1.75)

    def test_line_items_fetch_returns_requested_normalized_fields(self):
        result = self.adapter.fetch(DataRequest(
            category=DataCategory.LINE_ITEMS,
            symbol="NVDA",
            market=Market.US,
            asset_type=AssetType.EQUITY,
            period="annual",
            limit=1,
            fields=("revenue", "gross_margin", "free_cash_flow", "cash_and_equivalents", "goodwill_and_intangible_assets"),
        ))

        self.assertTrue(result.ok)
        row = result.data[0]
        self.assertEqual(row["revenue"], 1000.0)
        self.assertEqual(row["gross_margin"], 0.7)
        self.assertEqual(row["free_cash_flow"], 180.0)
        self.assertEqual(row["cash_and_equivalents"], 200.0)
        self.assertEqual(row["goodwill_and_intangible_assets"], 40.0)

    def test_company_facts_fetch_returns_partial_company_facts(self):
        result = self.adapter.fetch(DataRequest(
            category=DataCategory.COMPANY_FACTS,
            symbol="NVDA",
            market=Market.US,
            asset_type=AssetType.EQUITY,
        ))

        self.assertTrue(result.ok)
        self.assertEqual(result.data["ticker"], "NVDA")
        self.assertEqual(result.data["name"], "NVIDIA")
        self.assertEqual(result.data["description"], "Designs accelerated computing platforms.")
        self.assertEqual(result.data["category"], "equity")
        self.assertEqual(result.data["weighted_average_shares"], 20.0)

    def test_market_cap_fetch_returns_float_value(self):
        result = self.adapter.fetch(DataRequest(
            category=DataCategory.MARKET_CAP,
            symbol="NVDA",
            market=Market.US,
            asset_type=AssetType.EQUITY,
            as_of=date(2026, 5, 31),
        ))

        self.assertTrue(result.ok)
        self.assertEqual(result.data, 1000.0)


if __name__ == "__main__":
    unittest.main()
