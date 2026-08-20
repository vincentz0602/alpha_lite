import csv
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from providers.contracts import Market, ProviderResult
from storage.historical_prices import HistoricalPriceStore
from storage.market_data import HistoricalFxStore, MarketDataRepository


class HistoricalPriceStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_batch_upsert_is_idempotent_and_uses_provider_trade_date(self):
        store = HistoricalPriceStore(self.base / "historical_prices.csv")
        entries = [
            {
                "symbol": "PDD", "market": Market.US, "trade_date": date(2026, 5, 30), "price_kind": "close",
                "result": ProviderResult.success("fmp", {"price": 100}, raw={"date": "2026-05-29"}),
            },
            {
                "symbol": "PDD", "market": Market.US, "trade_date": date(2026, 5, 30), "price_kind": "close",
                "result": ProviderResult.success("fmp", {"price": 101}, raw={"date": "2026-05-29"}),
            },
            {
                "symbol": "BTG", "market": Market.US, "trade_date": date(2026, 5, 30), "price_kind": "close",
                "result": ProviderResult.success("fmp", 4.2, raw={"date": "2026-05-29"}),
            },
        ]

        self.assertEqual(store.upsert_results(entries), 3)
        self.assertEqual(store.row_count(), 2)
        pdd = store.latest_close("PDD", Market.US, date(2026, 5, 30), allow_stale_days=7)
        self.assertIsNotNone(pdd)
        self.assertEqual(pdd.data, 101.0)
        self.assertEqual(pdd.raw["date"], "2026-05-29")
        self.assertTrue(pdd.raw["stale"])
        self.assertFalse(list(self.base.glob("*.tmp")))

    def test_store_reloads_when_another_instance_updates_file(self):
        path = self.base / "historical_prices.csv"
        first = HistoricalPriceStore(path)
        second = HistoricalPriceStore(path)
        first.upsert_result(
            "PDD", Market.US, date(2026, 5, 29), "close",
            ProviderResult.success("fmp", 100, raw={"date": "2026-05-29"}),
        )
        self.assertEqual(first.latest_close("PDD", Market.US, date(2026, 5, 29)).data, 100.0)

        second.upsert_result(
            "PDD", Market.US, date(2026, 5, 30), "close",
            ProviderResult.success("fmp", 105, raw={"date": "2026-05-30"}),
        )

        self.assertEqual(first.latest_close("PDD", Market.US, date(2026, 5, 30)).data, 105.0)
        self.assertEqual(first.row_count(), 2)

    def test_atomic_replace_retries_transient_onedrive_permission_error(self):
        path = self.base / "historical_prices.csv"
        store = HistoricalPriceStore(path)
        original_replace = Path.replace
        calls = []

        def flaky_replace(source, target):
            calls.append((source, target))
            if len(calls) < 3:
                error = PermissionError("temporarily locked")
                error.winerror = 5
                raise error
            return original_replace(source, target)

        with patch.object(Path, "replace", new=flaky_replace):
            store.upsert_result(
                "PDD", Market.US, date(2026, 5, 30), "close",
                ProviderResult.success("fmp", 100, raw={"date": "2026-05-30"}),
            )

        self.assertEqual(len(calls), 3)
        self.assertTrue(path.exists())
        self.assertEqual(store.row_count(), 1)
        self.assertFalse(list(self.base.glob("*.tmp")))


class HistoricalFxStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "historical_fx.csv"

    def tearDown(self):
        self._tmp.cleanup()

    def test_fx_store_deduplicates_and_derives_inverse_pair(self):
        store = HistoricalFxStore(self.path)
        self.assertTrue(store.upsert("USD", "CNY", date(2026, 5, 30), 7.2, "fmp"))
        self.assertTrue(store.upsert("USD", "CNY", date(2026, 5, 30), 7.25, "fmp"))
        self.assertEqual(store.row_count(), 1)
        self.assertEqual(store.latest("USD", "CNY", date(2026, 5, 30))["close"], 7.25)
        inverse = store.latest("CNY", "USD", date(2026, 5, 30))
        self.assertAlmostEqual(inverse["close"], 1 / 7.25)
        self.assertTrue(inverse["derived"])


class MarketDataMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_migrates_only_successful_previous_close_price_rows(self):
        cache_path = self.base / "provider_cache.csv"
        columns = [
            "cache_id", "request_seq", "data_type", "symbol", "market", "provider_id", "request_key",
            "request_params_json", "response_json", "raw_json", "warnings_json", "ok", "error",
            "requested_at", "as_of", "note",
        ]
        previous_close_key = [
            "PRICE", "PDD", "US", "EQUITY", "USD", None, "2026-05-30", ["price"],
            [["price_kind", "previous_close"]], ["fmp"],
        ]
        live_key = [
            "PRICE", "PDD", "US", "EQUITY", "USD", None, "2026-05-30", ["price"],
            [["price_kind", "live"]], ["fmp"],
        ]
        rows = [
            {
                "cache_id": "1", "request_seq": "1", "data_type": "previous_close", "symbol": "PDD",
                "market": "US", "provider_id": "fmp", "request_key": json.dumps(previous_close_key),
                "request_params_json": "{}", "response_json": json.dumps({"price": 123}),
                "raw_json": json.dumps({"date": "2026-05-29"}), "warnings_json": "[]", "ok": "True",
                "error": "", "requested_at": "2026-05-30T08:00:00", "as_of": "2026-05-30", "note": "",
            },
            {
                "cache_id": "2", "request_seq": "2", "data_type": "live", "symbol": "PDD",
                "market": "US", "provider_id": "fmp", "request_key": json.dumps(live_key),
                "request_params_json": "{}", "response_json": json.dumps({"price": 124}),
                "raw_json": json.dumps({"date": "2026-05-30"}), "warnings_json": "[]", "ok": "True",
                "error": "", "requested_at": "2026-05-30T09:00:00", "as_of": "2026-05-30", "note": "",
            },
        ]
        with cache_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)

        repo = MarketDataRepository(self.base / "historical_prices.csv", self.base / "historical_fx.csv")
        stats = repo.migrate_provider_price_cache(cache_path)

        self.assertEqual(stats["scanned"], 2)
        self.assertEqual(stats["price_candidates"], 1)
        self.assertEqual(stats["valid_entries"], 1)
        self.assertEqual(repo.prices.row_count(), 1)
        result = repo.prices.latest_close("PDD", Market.US, date(2026, 5, 30))
        self.assertEqual(result.data, 123.0)
        self.assertEqual(result.raw["date"], "2026-05-29")

        second_stats = repo.migrate_provider_price_cache(cache_path)
        self.assertEqual(second_stats["valid_entries"], 1)
        self.assertEqual(repo.prices.row_count(), 1)


if __name__ == "__main__":
    unittest.main()
