import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "asset"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ASSET_DIR) not in sys.path:
    sys.path.insert(0, str(ASSET_DIR))

from providers.contracts import AssetType, DataCategory, DataRequest, Market, ProviderCapability, ProviderHealth, ProviderResult, ProviderStatus, infer_market_from_symbol
from providers.registry import ProviderRegistry
from storage.historical_prices import HistoricalPriceStore


class FakeFmpProvider:
    provider_id = "fmp"
    provider_name = "Fake FMP"
    priority = 1

    def __init__(self, price: float = 123.45):
        self.price = price
        self.calls = 0

    def capabilities(self):
        return [ProviderCapability(DataCategory.PRICE, (Market.US,), (AssetType.EQUITY, AssetType.ETF))]

    def supports(self, request: DataRequest) -> bool:
        return any(capability.supports(request) for capability in self.capabilities())

    def healthcheck(self) -> ProviderHealth:
        return ProviderHealth(self.provider_id, ProviderStatus.OK)

    def fetch(self, request: DataRequest) -> ProviderResult:
        self.calls += 1
        return ProviderResult.success(
            self.provider_id,
            self.price,
            as_of=request.as_of,
            raw={"date": request.as_of.isoformat() if request.as_of else ""},
        )


class ProviderRouterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = HistoricalPriceStore(Path(self._tmp.name) / "historical_prices.csv")
        self.registry = ProviderRegistry()
        self.provider = FakeFmpProvider()
        self.registry.register(self.provider)
        self.registry.use_historical_price_store(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def test_infer_market_from_symbol(self):
        self.assertEqual(infer_market_from_symbol("600519"), Market.CN_A)
        self.assertEqual(infer_market_from_symbol("300750"), Market.CN_A)
        self.assertEqual(infer_market_from_symbol("0700.HK"), Market.HK)
        self.assertEqual(infer_market_from_symbol("PDD"), Market.US)

    def test_close_uses_historical_before_provider(self):
        self.store.upsert_result(
            "PDD",
            Market.US,
            date(2026, 5, 29),
            "close",
            ProviderResult.success("fmp", 111.0, as_of=date(2026, 5, 29), raw={"date": "2026-05-29"}),
        )

        result = self.registry.get_latest_price("PDD", market=Market.US, as_of=date(2026, 5, 29), mode="close")

        self.assertTrue(result.ok)
        self.assertEqual(result.data, 111.0)
        self.assertEqual(self.provider.calls, 0)
        self.assertTrue(result.raw["from_historical"])

    def test_missing_close_fetches_once_then_reads_historical(self):
        first = self.registry.get_latest_price("PDD", market=Market.US, as_of=date(2026, 5, 29), mode="close")
        second = self.registry.get_latest_price("PDD", market=Market.US, as_of=date(2026, 5, 29), mode="close")

        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertEqual(first.data, 123.45)
        self.assertEqual(second.data, 123.45)
        self.assertEqual(self.provider.calls, 1)
        self.assertFalse(first.raw["from_historical"])
        self.assertTrue(second.raw["from_historical"])

    def test_auto_live_is_not_persisted_to_historical_csv(self):
        original_is_open = ProviderRegistry._is_us_market_open
        original_bucket = ProviderRegistry._sample_bucket
        try:
            ProviderRegistry._is_us_market_open = staticmethod(lambda now=None: True)
            ProviderRegistry._sample_bucket = staticmethod(lambda value: "2026-05-31T10:00-04:00")

            first = self.registry.get_latest_price("PDD", market=Market.US, mode="auto")
            second = self.registry.get_latest_price("PDD", market=Market.US, mode="auto")

            self.assertTrue(first.ok)
            self.assertTrue(second.ok)
            self.assertEqual(self.provider.calls, 2)
            self.assertEqual(first.raw["price_kind"], "live")
            self.assertEqual(second.raw["price_kind"], "live")
            self.assertFalse(first.raw["from_historical"])
            self.assertFalse(second.raw["from_historical"])
            self.assertEqual(self.store.row_count(), 0)
        finally:
            ProviderRegistry._is_us_market_open = original_is_open
            ProviderRegistry._sample_bucket = original_bucket

    def test_progress_percent(self):
        self.store.start_progress(4)
        self.store.advance_progress(symbol="PDD", market="US")
        self.store.advance_progress(symbol="BTG", market="US", failed=True)

        progress = self.store.progress.to_dict()
        self.assertEqual(progress["total_items"], 4)
        self.assertEqual(progress["completed_items"], 2)
        self.assertEqual(progress["failed_items"], 1)
        self.assertEqual(progress["percent"], 50.0)


if __name__ == "__main__":
    unittest.main()
