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

import app.api as api
import agents.app.api as agent_api
from storage.manager import StorageManager
from providers.contracts import DataCategory, ProviderResult


class AssetApiMvpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = StorageManager(self._tmp.name)
        self.storage.init_defaults()
        api.storage_mgr = self.storage
        api.asset_analyzer = None
        api._live_storage_mgr = self.storage
        api._debug_storage_mgr = StorageManager(Path(self._tmp.name) / "debug")
        api._active_data_mode = "live"
        api._provider_cache.clear()

        self._orig_fetch_fx_rate = api._fetch_fx_rate
        self._orig_latest_asset_price = api._latest_asset_price
        self._orig_latest_asset_fx = api._latest_asset_fx
        self._orig_registry_fetch = api.registry.fetch
        self._orig_registry_get_latest_price = api.registry.get_latest_price
        self._orig_fetch_provider_company_facts = api._fetch_provider_company_facts
        self._orig_fetch_provider_financial_metrics = api._fetch_provider_financial_metrics
        self._orig_fetch_provider_line_items = api._fetch_provider_line_items
        self._orig_fetch_provider_market_cap = api._fetch_provider_market_cap
        self._orig_fetch_provider_price_bars = api._fetch_provider_price_bars

        api._fetch_fx_rate = lambda currency, target_currency, as_of=None: {
            "ok": True,
            "rate": 7.2 if str(currency).upper() == "USD" else 1.0,
            "source": "test",
            "date": "2026-05-30",
            "raw": {},
        }
        api._latest_asset_price = lambda asset_code, market, currency, fallback_price: fallback_price or 100.0
        api._latest_asset_fx = lambda currency, fallback_fx: fallback_fx or (7.2 if str(currency).upper() == "USD" else 1.0)

    def tearDown(self):
        api._fetch_fx_rate = self._orig_fetch_fx_rate
        api._latest_asset_price = self._orig_latest_asset_price
        api._latest_asset_fx = self._orig_latest_asset_fx
        api.registry.fetch = self._orig_registry_fetch
        api.registry.get_latest_price = self._orig_registry_get_latest_price
        api._fetch_provider_company_facts = self._orig_fetch_provider_company_facts
        api._fetch_provider_financial_metrics = self._orig_fetch_provider_financial_metrics
        api._fetch_provider_line_items = self._orig_fetch_provider_line_items
        api._fetch_provider_market_cap = self._orig_fetch_provider_market_cap
        api._fetch_provider_price_bars = self._orig_fetch_provider_price_bars
        api._provider_cache.clear()
        api._live_storage_mgr = None
        api._debug_storage_mgr = None
        api._active_data_mode = "live"
        self._tmp.cleanup()

    def test_trade_accepts_note_alias_and_persists_notes_column(self):
        response = api.add_trade(api.TradeEntry(
            trade_date="2026-05-30",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            side="BUY",
            quantity=1,
            price=100,
            note="opened with note alias",
        ))

        self.assertEqual(response["status"], "success")
        trades = api.get_trades("PDD")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["notes"], "opened with note alias")
        self.assertEqual(trades[0]["source_type"], "manual_trade")

    def test_archive_closed_asset_keeps_history_but_hides_from_current_assets(self):
        api.add_trade(api.TradeEntry(
            trade_date="2026-05-30",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            side="BUY",
            quantity=2,
            price=100,
        ))
        api.add_trade(api.TradeEntry(
            trade_date="2026-05-30",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            side="SELL",
            quantity=2,
            price=120,
        ))

        all_assets = api.get_assets(include_hidden=True)
        pdd_asset = next(row for row in all_assets if row["asset_code"] == "PDD")
        result = api.delete_asset(str(pdd_asset["uid"]))

        self.assertEqual(result["status"], "success")
        self.assertIn("Archived", result["message"])
        hidden_assets = api.get_assets()
        self.assertFalse(any(row["asset_code"] == "PDD" for row in hidden_assets))
        visible_all = api.get_assets(include_hidden=True)
        archived_row = next(row for row in visible_all if row["asset_code"] == "PDD")
        self.assertEqual(archived_row["visibility"], "ARCHIVED")
        self.assertEqual(archived_row["visibility_reason"], "hidden from current assets")
        trades = api.get_trades("PDD")
        self.assertEqual(len(trades), 2)

    def test_provider_cache_persists_non_live_and_skips_live(self):
        previous_close_key = (
            "PRICE", "PDD", "US", "EQUITY", "USD", None, "2026-05-30",
            ("price",), (("price_kind", "previous_close"),), ("fmp",),
        )
        live_key = (
            "PRICE", "PDD", "US", "EQUITY", "USD", None, "2026-05-30",
            ("price",), (("price_kind", "live"),), ("fmp",),
        )
        result = ProviderResult.success("fmp", {"price": 123}, raw={"date": "2026-05-30"})

        api._set_provider_cache(previous_close_key, result)
        self.assertTrue(self.storage.provider_cache_path.exists())
        disk_text_before = self.storage.provider_cache_path.read_text(encoding="utf-8")
        self.assertIn("previous_close", disk_text_before)

        api._provider_cache.clear()
        cached = api._get_provider_cache(previous_close_key)
        self.assertIsNotNone(cached)
        self.assertTrue(cached.ok)
        self.assertEqual(cached.source, "fmp")

        fx_key = (
            "FX", None, "GLOBAL", "FX", "USD", "CNY", "2026-05-30",
            ("rate",), (("rate_kind", "previous_close"),), ("fmp",),
        )
        api._set_provider_cache(fx_key, ProviderResult.success("fmp", 6.7657, raw={"date": "2026-05-29"}))
        api._provider_cache.clear()
        cached_fx = api._get_provider_cache(fx_key)
        self.assertIsNotNone(cached_fx)
        self.assertEqual(cached_fx.data, 6.7657)
        disk_text_before_live = self.storage.provider_cache_path.read_text(encoding="utf-8")

        api._set_provider_cache(previous_close_key, ProviderResult.failure("fmp", "temporary failure"))
        disk_text_after_failure = self.storage.provider_cache_path.read_text(encoding="utf-8")
        self.assertEqual(disk_text_before_live, disk_text_after_failure)

        api._set_provider_cache(live_key, result)
        disk_text_after = self.storage.provider_cache_path.read_text(encoding="utf-8")
        self.assertEqual(disk_text_before_live, disk_text_after)
        self.assertNotIn('"live"', disk_text_after)

    def test_clear_cache_preserves_historical_prices(self):
        self.storage.historical_prices_path.write_text("symbol,market,trade_date,price_kind,price\nPDD,US,2026-05-30,close,100\n", encoding="utf-8")
        self.storage.provider_cache_path.write_text("cache_id\n1\n", encoding="utf-8")

        response = api.clear_cache()

        self.assertTrue(self.storage.historical_prices_path.exists())
        self.assertFalse(self.storage.provider_cache_path.exists())
        self.assertTrue(response["historical_prices_preserved"])

    def test_historical_build_progress_writes_latest_close(self):
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=1,
            price=100,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))

        def fake_get_latest_price(symbol, **kwargs):
            return ProviderResult.success("fmp", 101.5, as_of=date.today(), raw={"date": date.today().isoformat()})

        api.registry.get_latest_price = fake_get_latest_price
        api._build_historical_prices_for_manager(self.storage)

        progress = api._historical_price_store.progress.to_dict()
        self.assertEqual(progress["total_items"], 1)
        self.assertEqual(progress["completed_items"], 1)
        self.assertEqual(progress["failed_items"], 0)
        self.assertEqual(progress["percent"], 100.0)
        self.assertTrue(self.storage.historical_prices_path.exists())
        self.assertIn("PDD", self.storage.historical_prices_path.read_text(encoding="utf-8"))

    def test_provider_price_bars_reads_local_first(self):
        self.storage.save_provider_prices_us([
            {"ticker": "NVDA", "time": "2026-05-29", "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100, "provider_id": "fmp"},
            {"ticker": "NVDA", "time": "2026-05-30", "open": 11, "high": 12, "low": 10, "close": 11.5, "volume": 120, "provider_id": "fmp"},
        ])
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            return ProviderResult.failure("registry", "should not fetch")

        api.registry.fetch = fake_fetch

        response = api.get_provider_price_bars("NVDA", "2026-05-29", "2026-05-30")

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "local")
        self.assertEqual(response["count"], 2)
        self.assertEqual(calls, [])

    def test_provider_price_bars_fetches_remote_and_persists(self):
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            self.assertEqual(request.category, DataCategory.PRICE_BARS)
            return ProviderResult.success("fmp", [
                {"ticker": "NVDA", "time": "2026-05-29", "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100},
                {"ticker": "NVDA", "time": "2026-05-30", "open": 11, "high": 12, "low": 10, "close": 11.5, "volume": 120},
            ])

        api.registry.fetch = fake_fetch

        response = api.get_provider_price_bars("NVDA", "2026-05-29", "2026-05-30")

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "fmp")
        self.assertEqual(response["count"], 2)
        self.assertEqual(calls, ["PRICE_BARS"])
        saved_df = self.storage.load_provider_prices_us("NVDA")
        self.assertEqual(len(saved_df), 2)

    def test_provider_financial_metrics_reads_local_first(self):
        self.storage.save_provider_financial_metrics_us([
            {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "market_cap": 1000},
            {"ticker": "NVDA", "report_period": "2024-12-31", "period": "annual", "market_cap": 900},
        ])
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            return ProviderResult.failure("registry", "should not fetch")

        api.registry.fetch = fake_fetch

        response = api.get_provider_financial_metrics("NVDA", "2026-05-31", period="annual", limit=2)

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "local")
        self.assertEqual(response["count"], 2)
        self.assertEqual(calls, [])

    def test_provider_financial_metrics_fetches_remote_and_persists(self):
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            self.assertEqual(request.category, DataCategory.FINANCIAL_METRICS)
            return ProviderResult.success("fmp", [
                {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "market_cap": 1100},
                {"ticker": "NVDA", "report_period": "2024-12-31", "period": "annual", "market_cap": 950},
            ])

        api.registry.fetch = fake_fetch

        response = api.get_provider_financial_metrics("NVDA", "2026-05-31", period="annual", limit=2)

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "fmp")
        self.assertEqual(response["count"], 2)
        self.assertEqual(calls, ["FINANCIAL_METRICS"])
        saved_rows = self.storage.load_provider_financial_metrics_us(symbol="NVDA", period="annual")
        self.assertEqual(len(saved_rows), 2)

    def test_provider_line_items_reads_local_first(self):
        self.storage.save_provider_line_items_us([
            {"ticker": "NVDA", "report_period": "2025-12-31", "period": "annual", "revenue": 1000, "free_cash_flow": 180},
        ])
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            return ProviderResult.failure("registry", "should not fetch")

        api.registry.fetch = fake_fetch
        response = api.get_provider_line_items("NVDA", "2026-05-31", "revenue,free_cash_flow", period="annual", limit=1)

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "local")
        self.assertEqual(response["count"], 1)
        self.assertEqual(calls, [])

    def test_provider_company_facts_fetches_remote_and_persists(self):
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            self.assertEqual(request.category, DataCategory.COMPANY_FACTS)
            return ProviderResult.success("fmp", {"ticker": "NVDA", "name": "NVIDIA", "market_cap": 1000})

        api.registry.fetch = fake_fetch
        response = api.get_provider_company_facts("NVDA")

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "fmp")
        self.assertEqual(response["data"]["name"], "NVIDIA")
        self.assertEqual(calls, ["COMPANY_FACTS"])
        saved_row = self.storage.load_provider_company_facts_us("NVDA")
        self.assertEqual(saved_row["market_cap"], 1000)

    def test_provider_market_cap_reads_local_company_facts_first(self):
        self.storage.save_provider_company_facts_us({"ticker": "NVDA", "market_cap": 1234.0})
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.category.value)
            return ProviderResult.failure("registry", "should not fetch")

        api.registry.fetch = fake_fetch
        response = api.get_provider_market_cap("NVDA", "2026-05-31")

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["source"], "local")
        self.assertEqual(response["data"]["market_cap"], 1234.0)
        self.assertEqual(calls, [])

    def test_agent_health_reports_supported_inputs_without_insider(self):
        response = agent_api.get_agent_health()

        self.assertEqual(response["status"], "success")
        self.assertIn("valuation", [item["id"] for item in response["data"]["supported_agents"]])
        self.assertIn("warren_buffett", [item["id"] for item in response["data"]["supported_agents"]])
        self.assertIn("insider_trades", response["data"]["blocked_inputs"])
        self.assertFalse(response["data"]["provider_inputs"]["insider_trades"])

    def test_agent_run_uses_existing_provider_chain_and_returns_reports(self):
        api._fetch_provider_company_facts = lambda symbol: {"row": {"ticker": symbol, "name": "NVIDIA"}, "source": "local", "saved": True}
        api._fetch_provider_financial_metrics = lambda symbol, end_date, period, limit: {
            "rows": [{
                "ticker": symbol,
                "report_period": "2025-12-31",
                "period": period,
                "market_cap": 1200.0,
                "price_to_earnings_ratio": 18.0,
                "price_to_book_ratio": 2.5,
                "free_cash_flow_yield": 0.05,
                "return_on_equity": 0.18,
                "return_on_invested_capital": 0.14,
                "current_ratio": 1.8,
                "debt_to_equity": 0.4,
                "revenue_growth": 0.12,
                "earnings_per_share": 4.2,
            }],
            "source": "local",
            "saved": True,
        }
        api._fetch_provider_line_items = lambda symbol, end_date, period, limit, requested_items: {
            "rows": [{
                "ticker": symbol,
                "report_period": "2025-12-31",
                "period": period,
                "free_cash_flow": 80.0,
                "net_income": 100.0,
                "earnings_per_share": 4.2,
                "shareholders_equity": 500.0,
            }],
            "source": "local",
            "saved": True,
        }
        api._fetch_provider_market_cap = lambda symbol, end_date: {"value": 1200.0, "source": "local", "saved": True}
        api._fetch_provider_price_bars = lambda symbol, start_date, end_date: {
            "rows": [
                {"ticker": symbol, "time": "2026-05-01", "close": 100.0},
                {"ticker": symbol, "time": "2026-05-31", "close": 110.0},
            ],
            "source": "local",
            "saved": True,
        }

        response = agent_api.run_agent_mvp(agent_api.AgentRunRequest(
            ticker="NVDA",
            end_date="2026-05-31",
            selected_agents=["valuation", "fundamentals", "ben_graham", "warren_buffett"],
            user_question="现在更像便宜还是稳健？",
        ))

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["data"]["ticker"], "NVDA")
        self.assertEqual(len(response["data"]["reports"]), 4)
        self.assertEqual(response["data"]["coverage"]["company_name"], "NVIDIA")
        self.assertEqual(response["data"]["reports"][0]["agent_id"], "valuation")
        self.assertEqual(response["data"]["reports"][3]["agent_id"], "warren_buffett")

    def test_agents_page_route_returns_html(self):
        html = agent_api.get_agents_page()

        self.assertIn("Alpha Lite Agents", html)
        self.assertIn("/api/agent/run", html)

    def test_agent_run_persists_history_and_continues_existing_run(self):
        api._fetch_provider_company_facts = lambda symbol: {"row": {"ticker": symbol, "name": "NVIDIA"}, "source": "local", "saved": True}
        api._fetch_provider_financial_metrics = lambda symbol, end_date, period, limit: {
            "rows": [{
                "ticker": symbol,
                "report_period": "2025-12-31",
                "period": period,
                "market_cap": 1200.0,
                "price_to_earnings_ratio": 18.0,
                "price_to_book_ratio": 2.5,
                "free_cash_flow_yield": 0.05,
                "return_on_equity": 0.18,
                "return_on_invested_capital": 0.14,
                "current_ratio": 1.8,
                "debt_to_equity": 0.4,
                "revenue_growth": 0.12,
                "earnings_per_share": 4.2,
            }],
            "source": "local",
            "saved": True,
        }
        api._fetch_provider_line_items = lambda symbol, end_date, period, limit, requested_items: {
            "rows": [{
                "ticker": symbol,
                "report_period": "2025-12-31",
                "period": period,
                "free_cash_flow": 80.0,
                "earnings_per_share": 4.2,
                "shareholders_equity": 500.0,
            }],
            "source": "local",
            "saved": True,
        }
        api._fetch_provider_market_cap = lambda symbol, end_date: {"value": 1200.0, "source": "local", "saved": True}
        api._fetch_provider_price_bars = lambda symbol, start_date, end_date: {
            "rows": [
                {"ticker": symbol, "time": "2026-05-01", "close": 100.0},
                {"ticker": symbol, "time": "2026-05-31", "close": 110.0},
            ],
            "source": "local",
            "saved": True,
        }

        first = agent_api.run_agent_mvp(agent_api.AgentRunRequest(
            ticker="NVDA",
            end_date="2026-05-31",
            selected_agents=["valuation"],
            user_question="第一问",
        ))
        run_id = first["data"]["run_id"]

        self.assertTrue(run_id)
        self.assertEqual(len(first["data"]["messages"]), 2)

        second = agent_api.run_agent_mvp(agent_api.AgentRunRequest(
            run_id=run_id,
            ticker="NVDA",
            end_date="2026-05-31",
            selected_agents=["valuation"],
            user_question="第二问",
        ))

        self.assertEqual(second["data"]["run_id"], run_id)
        self.assertEqual(len(second["data"]["messages"]), 4)

        history = agent_api.get_agent_runs(limit=10)
        self.assertEqual(history["status"], "success")
        self.assertEqual(len(history["data"]), 1)
        self.assertEqual(history["data"][0]["run_id"], run_id)

        detail = agent_api.get_agent_run(run_id)
        self.assertEqual(detail["status"], "success")
        self.assertEqual(detail["data"]["messages"][0]["content"], "第一问")
        self.assertEqual(detail["data"]["messages"][2]["content"], "第二问")

    def test_rebalance_save_execute_and_undo_restores_plan_state(self):
        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="g1",
                name="PDD + BTG",
                members=[
                    api.PortfolioGroupMember(asset_code="PDD", target_pct=50),
                    api.PortfolioGroupMember(asset_code="BTG", target_pct=50),
                ],
            )
        ])

        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=10,
            price=100,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="BTG",
            asset_name="BTG",
            market="美股",
            currency="USD",
            quantity=5,
            price=50,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))

        saved = api.save_rebalance(api.RebalanceSaveRequest(group_id="g1", note="plan note"))
        self.assertEqual(saved["status"], "success")
        rebalance_id = saved["data"]["rebalance_id"]
        detail_before = api.get_rebalance_detail(rebalance_id)
        self.assertEqual(detail_before["data"]["status"], "PLANNED")

        executed = api.execute_rebalance(rebalance_id, api.RebalanceExecuteRequest(trade_date="2026-05-30", note="exec note"))
        self.assertEqual(executed["status"], "success")

        rebalance_trades = [row for row in api.get_trades() if row.get("source_type") == "rebalance_execution"]
        self.assertTrue(rebalance_trades)
        self.assertTrue(all(row.get("source_id") == rebalance_id for row in rebalance_trades))

        undo_result = api.undo_trade_action()
        self.assertEqual(undo_result["status"], "success")
        detail_after_undo = api.get_rebalance_detail(rebalance_id)
        self.assertEqual(detail_after_undo["data"]["status"], "PLANNED")
        rebalance_trades_after_undo = [row for row in api.get_trades() if row.get("source_type") == "rebalance_execution"]
        self.assertFalse(rebalance_trades_after_undo)

        redo_result = api.redo_trade_action()
        self.assertEqual(redo_result["status"], "success")
        detail_after_redo = api.get_rebalance_detail(rebalance_id)
        self.assertEqual(detail_after_redo["data"]["status"], "EXECUTED")

    def test_delete_planned_rebalance_removes_saved_plan(self):
        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="g1",
                name="PDD + BTG",
                members=[
                    api.PortfolioGroupMember(asset_code="PDD", target_pct=50),
                    api.PortfolioGroupMember(asset_code="BTG", target_pct=50),
                ],
            )
        ])

        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=10,
            price=100,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="BTG",
            asset_name="BTG",
            market="美股",
            currency="USD",
            quantity=5,
            price=50,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))

        saved = api.save_rebalance(api.RebalanceSaveRequest(group_id="g1", note="plan note"))
        rebalance_id = saved["data"]["rebalance_id"]

        deleted = api.delete_rebalance(rebalance_id)
        self.assertEqual(deleted["status"], "success")
        self.assertFalse(any(row["rebalance_id"] == rebalance_id for row in api.get_rebalances()))
        with self.assertRaises(api.HTTPException):
            api.get_rebalance_detail(rebalance_id)

    def test_delete_executed_rebalance_removes_trades_and_plan(self):
        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="g1",
                name="PDD + BTG",
                members=[
                    api.PortfolioGroupMember(asset_code="PDD", target_pct=50),
                    api.PortfolioGroupMember(asset_code="BTG", target_pct=50),
                ],
            )
        ])

        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=10,
            price=100,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="BTG",
            asset_name="BTG",
            market="美股",
            currency="USD",
            quantity=5,
            price=50,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))

        saved = api.save_rebalance(api.RebalanceSaveRequest(group_id="g1", note="plan note"))
        rebalance_id = saved["data"]["rebalance_id"]
        api.execute_rebalance(rebalance_id, api.RebalanceExecuteRequest(trade_date="2026-05-30", note="exec note"))

        deleted = api.delete_rebalance(rebalance_id)
        self.assertEqual(deleted["status"], "success")
        self.assertFalse(any(row["rebalance_id"] == rebalance_id for row in api.get_rebalances()))
        self.assertFalse(any(
            row.get("source_type") == "rebalance_execution" and row.get("source_id") == rebalance_id
            for row in api.get_trades()
        ))
        with self.assertRaises(api.HTTPException):
            api.get_rebalance_detail(rebalance_id)

    def test_rebalance_preview_uses_local_currency_and_override_values(self):
        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="g1",
                name="PDD + BTG",
                members=[
                    api.PortfolioGroupMember(asset_code="PDD", target_pct=50),
                    api.PortfolioGroupMember(asset_code="BTG", target_pct=50),
                ],
            )
        ])

        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=10,
            price=100,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="BTG",
            asset_name="BTG",
            market="美股",
            currency="USD",
            quantity=5,
            price=50,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))

        preview = api.preview_rebalance(api.RebalancePreviewRequest(
            group_id="g1",
            cash_delta=50,
            order_overrides=[
                {"asset_code": "PDD", "current_price": 120, "current_quantity": 8, "target_weight": 60},
                {"asset_code": "BTG", "target_weight": 40},
            ],
        ))

        self.assertEqual(preview["status"], "success")
        data = preview["data"]
        self.assertEqual(data["base_currency"], "LOCAL")
        self.assertEqual(data["total_value"], 1210.0)
        self.assertEqual(data["target_total_value"], 1260.0)
        self.assertEqual(data["target_weight_total"], 1.0)

        orders = {row["asset_code"]: row for row in data["orders"]}
        self.assertEqual(orders["PDD"]["current_price"], 120.0)
        self.assertEqual(orders["PDD"]["current_quantity"], 8.0)
        self.assertEqual(orders["PDD"]["target_weight"], 0.6)
        self.assertEqual(orders["PDD"]["target_value"], 756.0)
        self.assertEqual(orders["PDD"]["delta_value"], -204.0)
        self.assertEqual(orders["PDD"]["suggested_quantity"], 1.7)

        saved = api.save_rebalance(api.RebalanceSaveRequest(
            group_id="g1",
            reason="rebalance",
            note="local mode",
            order_overrides=[
                {"asset_code": "PDD", "current_price": 120, "current_quantity": 8, "target_weight": 60},
                {"asset_code": "BTG", "target_weight": 40},
            ],
        ))
        self.assertEqual(saved["status"], "success")
        saved_orders = {row["asset_code"]: row for row in saved["data"]["orders"]}
        self.assertEqual(saved_orders["PDD"]["current_price"], 120.0)
        self.assertEqual(saved_orders["PDD"]["current_quantity"], 8.0)

    def test_debug_mode_clones_live_data_and_keeps_changes_isolated(self):
        api.add_trade(api.TradeEntry(
            trade_date="2026-05-30",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            side="BUY",
            quantity=1,
            price=100,
            note="live trade",
        ))
        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="live-group",
                name="Live Group",
                members=[api.PortfolioGroupMember(asset_code="PDD", target_pct=100)],
            )
        ])

        switched = api.update_runtime_mode(api.RuntimeModeUpdate(mode="debug", clone_live=True))
        self.assertEqual(switched["status"], "success")
        self.assertEqual(switched["data"]["mode"], "debug")

        debug_trades = api.get_trades()
        self.assertEqual(len(debug_trades), 1)
        self.assertEqual(debug_trades[0]["notes"], "live trade")

        api.add_trade(api.TradeEntry(
            trade_date="2026-05-31",
            asset_code="BTG",
            asset_name="BTG",
            market="美股",
            currency="USD",
            side="BUY",
            quantity=2,
            price=50,
            note="debug trade",
        ))
        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="debug-group",
                name="Debug Group",
                members=[api.PortfolioGroupMember(asset_code="BTG", target_pct=100)],
            )
        ])

        back_live = api.update_runtime_mode(api.RuntimeModeUpdate(mode="live"))
        self.assertEqual(back_live["data"]["mode"], "live")
        live_trades = api.get_trades()
        self.assertEqual(len(live_trades), 1)
        self.assertEqual(live_trades[0]["asset_code"], "PDD")
        live_groups = api.get_portfolio_groups()
        self.assertEqual(len(live_groups), 1)
        self.assertEqual(live_groups[0]["id"], "live-group")

        api.update_runtime_mode(api.RuntimeModeUpdate(mode="debug"))
        debug_groups = api.get_portfolio_groups()
        debug_trades_again = api.get_trades()
        self.assertEqual(len(debug_trades_again), 2)
        self.assertTrue(any(row["asset_code"] == "BTG" for row in debug_trades_again))
        self.assertEqual(debug_groups[0]["id"], "debug-group")

    def test_runtime_mode_persists_debug_across_reconfigure(self):
        debug_path = Path(self._tmp.name) / "debug"

        switched = api.update_runtime_mode(api.RuntimeModeUpdate(mode="debug", clone_live=True))
        self.assertEqual(switched["data"]["mode"], "debug")

        api.configure_runtime_storage(self.storage.base_dir, debug_path)

        mode_after_restart = api.get_runtime_mode()
        self.assertEqual(mode_after_restart["data"]["mode"], "debug")
        self.assertEqual(Path(mode_after_restart["data"]["live_base_dir"]), self.storage.base_dir)
        self.assertEqual(Path(mode_after_restart["data"]["debug_base_dir"]), debug_path)

    def test_runtime_storage_update_persists_path_and_clones_live_data(self):
        settings = {}
        orig_load_runtime_settings = api.load_runtime_settings
        orig_save_runtime_settings = api.save_runtime_settings
        api.load_runtime_settings = lambda: dict(settings)
        api.save_runtime_settings = lambda payload: settings.update(payload)

        try:
            api.add_trade(api.TradeEntry(
                trade_date="2026-05-30",
                asset_code="PDD",
                asset_name="PDD",
                market="美股",
                currency="USD",
                side="BUY",
                quantity=1,
                price=100,
                note="live trade",
            ))

            new_live_dir = Path(self._tmp.name) / "custom_data"
            response = api.update_runtime_storage(api.RuntimeStorageUpdate(
                live_base_dir=str(new_live_dir),
                clone_current=True,
            ))

            self.assertEqual(response["status"], "success")
            self.assertEqual(response["data"]["mode"], "live")
            self.assertEqual(Path(response["data"]["live_base_dir"]), new_live_dir.resolve())
            self.assertEqual(settings["data_dir"], str(new_live_dir.resolve()))
            self.assertTrue((new_live_dir / "trades.csv").exists())
            self.assertEqual(api.get_trades()[0]["asset_code"], "PDD")
        finally:
            api.load_runtime_settings = orig_load_runtime_settings
            api.save_runtime_settings = orig_save_runtime_settings

    def test_rebalance_save_execute_in_debug_does_not_touch_live_files(self):
        debug_path = Path(self._tmp.name) / "debug"

        api.update_portfolio_groups([
            api.PortfolioGroup(
                id="g1",
                name="PDD + BTG",
                members=[
                    api.PortfolioGroupMember(asset_code="PDD", target_pct=20),
                    api.PortfolioGroupMember(asset_code="BTG", target_pct=80),
                ],
            )
        ])

        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=10,
            price=100,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="BTG",
            asset_name="BTG",
            market="美股",
            currency="USD",
            quantity=5,
            price=50,
            fx_rate=7.2,
            record_date="2026-05-30",
        ))

        live_rebalance_before = self.storage.rebalance_events_path.read_text(encoding="utf-8") if self.storage.rebalance_events_path.exists() else None
        live_trades_before = self.storage.trades_path.read_text(encoding="utf-8") if self.storage.trades_path.exists() else None

        api.update_runtime_mode(api.RuntimeModeUpdate(mode="debug", clone_live=True))
        saved = api.save_rebalance(api.RebalanceSaveRequest(group_id="g1", note="debug plan"))
        rebalance_id = saved["data"]["rebalance_id"]
        executed = api.execute_rebalance(rebalance_id, api.RebalanceExecuteRequest(trade_date="2026-05-30", note="debug exec"))
        self.assertEqual(executed["status"], "success")

        api.update_runtime_mode(api.RuntimeModeUpdate(mode="live"))
        live_rebalance_after = self.storage.rebalance_events_path.read_text(encoding="utf-8") if self.storage.rebalance_events_path.exists() else None
        live_trades_after = self.storage.trades_path.read_text(encoding="utf-8") if self.storage.trades_path.exists() else None

        self.assertEqual(live_rebalance_after, live_rebalance_before)
        self.assertEqual(live_trades_after, live_trades_before)

        api.update_runtime_mode(api.RuntimeModeUpdate(mode="debug"))
        debug_events_path = StorageManager(debug_path).rebalance_events_path
        debug_trades_path = StorageManager(debug_path).trades_path
        self.assertTrue(debug_events_path.exists())
        self.assertIn(rebalance_id, debug_events_path.read_text(encoding="utf-8"))
        self.assertIn("rebalance_execution", debug_trades_path.read_text(encoding="utf-8"))

    def test_current_prices_foreign_asset_keeps_non_zero_fx_and_local_values(self):
        def fake_fetch(request, allowed_provider_ids=None):
            if request.category.value == "FX":
                return ProviderResult.success("fmp", {"rate": 7.2}, raw={"date": "2026-05-30"})
            if request.category.value == "PRICE":
                return ProviderResult.success("fmp", {"price": 110}, raw={"date": "2026-05-30", "price_kind": "previous_close"})
            return ProviderResult.failure("fmp", "unsupported")

        api.registry.fetch = fake_fetch
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=2,
            price=100,
            fx_rate=7.0,
            record_date="2026-05-30",
        ))

        rows = api.get_current_prices()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["currency"], "USD")
        self.assertEqual(row["fx_rate"], 7.2)
        self.assertEqual(row["current_price"], 110.0)
        self.assertEqual(row["current_value_local"], 220.0)
        self.assertEqual(row["cost_value_local"], 200.0)
        self.assertEqual(row["gain_local"], 20.0)
        self.assertEqual(row["current_value_cny"], 1584.0)
        self.assertEqual(row["gain_cny"], 144.0)

    def test_current_prices_uses_recorded_fx_when_provider_fx_fails(self):
        api._fetch_fx_rate = lambda currency, target_currency, as_of=None: {
            "ok": False,
            "rate": None,
            "source": "fmp",
            "date": "",
            "error": "weekend fx unavailable",
        }

        def fake_fetch(request, allowed_provider_ids=None):
            if request.category.value == "PRICE":
                return ProviderResult.success("fmp", {"price": 110}, raw={"date": "2026-05-30", "price_kind": "previous_close"})
            return ProviderResult.failure("fmp", "unsupported")

        api.registry.fetch = fake_fetch
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层",
            asset_type="单只股票 (Stock)",
            asset_code="PDD",
            asset_name="PDD",
            market="美股",
            currency="USD",
            quantity=2,
            price=100,
            fx_rate=7.0,
            record_date="2026-05-30",
        ))

        rows = api.get_current_prices()
        row = rows[0]
        self.assertEqual(row["fx_rate"], 7.0)
        self.assertEqual(row["fx_source"], "recorded_close")
        self.assertIn("fallback to recorded fx", row["fx_error"])
        self.assertEqual(row["current_value_cny"], 1540.0)
        self.assertEqual(row["price_source"], "fmp 最近收盘")

    def test_fx_is_fetched_once_per_day_and_saved_to_historical_fx(self):
        api._fetch_fx_rate = self._orig_fetch_fx_rate
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append((request.currency, request.target_currency, request.as_of.isoformat() if request.as_of else None))
            if request.category.value == "FX":
                return ProviderResult.success("fmp", 7.2, request.as_of, raw={"date": "2026-05-30"})
            return ProviderResult.failure("fmp", "unsupported")

        api.registry.fetch = fake_fetch

        first = api._fetch_fx_rate("USD", "CNY")
        second = api._fetch_fx_rate("USD", "CNY")

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(first["rate"], 7.2)
        self.assertEqual(second["rate"], 7.2)
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.storage.historical_fx_path.exists())
        fx_df = api._read_historical_fx_df()
        self.assertEqual(len(fx_df), 1)
        self.assertEqual(str(fx_df.iloc[0]["currency"]), "USD")
        self.assertEqual(str(fx_df.iloc[0]["target_currency"]), "CNY")

    def test_fx_falls_back_to_latest_saved_historical_value(self):
        api._fetch_fx_rate = self._orig_fetch_fx_rate
        api._save_historical_fx("USD", "CNY", api.date(2026, 5, 29), 7.18, "fmp")

        def fake_fetch(request, allowed_provider_ids=None):
            if request.category.value == "FX":
                return ProviderResult.failure("fmp", "holiday fx unavailable")
            return ProviderResult.failure("fmp", "unsupported")

        api.registry.fetch = fake_fetch

        result = api._fetch_fx_rate("USD", "CNY", api.date(2026, 5, 30))
        self.assertTrue(result["ok"])
        self.assertEqual(result["rate"], 7.18)
        self.assertEqual(result["date"], "2026-05-29")
        self.assertEqual(result["source"], "fmp")
        self.assertTrue(result.get("stale"))


if __name__ == "__main__":
    unittest.main()
