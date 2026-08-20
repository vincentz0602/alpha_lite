import sys
import tempfile
import unittest
import asyncio
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "asset"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ASSET_DIR) not in sys.path:
    sys.path.insert(0, str(ASSET_DIR))

import app.api as api
import agents.app.api as agent_api
import agents.domain.agents.value_research as value_research_agent
import domain.intent_parser as intent_parser
import domain.slot_resolvers as slot_resolvers
from llm.deepseek import DeepSeekLLM
from storage.manager import StorageManager
from providers.contracts import DataCategory, Market, ProviderResult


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
        api._market_data_repo = None
        api._historical_price_store = None
        api.registry.use_historical_price_store(None)
        api._provider_cache.clear()
        api._pending_commands.clear()
        self._orig_recognize_intent = api.recognize_intent
        api.recognize_intent = lambda text: intent_parser.recognize_intent(
            text,
            model_call=lambda *_: (_ for _ in ()).throw(RuntimeError("offline test")),
        )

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
        self._orig_value_research_synthesis = value_research_agent._deepseek_synthesis
        value_research_agent._deepseek_synthesis = lambda *args, **kwargs: None

        api._fetch_fx_rate = lambda currency, target_currency, as_of=None, refresh=False: {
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
        value_research_agent._deepseek_synthesis = self._orig_value_research_synthesis
        api.recognize_intent = self._orig_recognize_intent
        api._provider_cache.clear()
        api._pending_commands.clear()
        api._live_storage_mgr = None
        api._debug_storage_mgr = None
        api._market_data_repo = None
        api._historical_price_store = None
        api.registry.use_historical_price_store(None)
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

    def test_portfolio_adjustment_batch_separates_cost_valuation_cash_and_dividend(self):
        self.storage.save_valuations(__import__("pandas").DataFrame([{
            "uid": "dbs", "date": "2026-08-10", "asset_code": "DBS", "asset_name": "DBS香港账户",
            "asset_type": "固定收益理财", "layer": "第二层", "market": "场外理财/现金",
            "currency": "USD", "quantity": 146772, "price": 1, "fx_rate": 7.2, "value_cny": 1056758.4,
        }]))
        draft_result = api._create_copilot_pending_draft("portfolio_adjustment", {
            "as_of": "2026-08-10", "source_asset_code": "DBS", "archive_source": True,
            "positions": [{
                "asset_code": "PIMCO_GIS_INCOME", "asset_name": "PIMCO GIS Income Fund",
                "asset_type": "基金", "layer": "第二层", "market": "场外基金", "currency": "USD",
                "quantity": 11714.569, "cost_price": 10.24, "valuation_price": 9.9,
            }],
            "cash_balances": [
                {"account_code": "DBS_CASH_USD", "account_name": "DBS投资现金 USD", "layer": "第一层", "currency": "USD", "amount": 20608, "mode": "set"},
                {"account_code": "DBS_CASH_HKD", "account_name": "DBS投资现金 HKD", "layer": "第一层", "currency": "HKD", "amount": 25093, "mode": "set"},
            ],
            "dividends": [{
                "date": "2026-07-30", "asset_code": "PIMCO_GIS_INCOME",
                "asset_name": "PIMCO GIS Income Fund", "currency": "USD", "gross_amount": 608, "tax": 0,
            }],
        })
        command = draft_result["command"]
        self.assertTrue(command["preview"]["can_execute"])
        self.assertAlmostEqual(command["preview"]["positions"][0]["cost_local"], 119957.18656)
        confirmed = api.confirm_natural_language_command(command["command_id"], api.CommandConfirmRequest(expected_version=1))
        self.assertFalse(confirmed["idempotent"])

        assets = {row["asset_code"]: row for row in api.get_assets()}
        self.assertNotIn("DBS", assets)
        self.assertEqual(assets["PIMCO_GIS_INCOME"]["layer"], "第二层")
        self.assertEqual(float(assets["PIMCO_GIS_INCOME"]["price"]), 9.9)
        self.assertEqual(float(assets["DBS_CASH_USD"]["quantity"]), 20608)
        self.assertEqual(float(assets["DBS_CASH_HKD"]["quantity"]), 25093)
        trades = api.get_trades("PIMCO_GIS_INCOME")
        self.assertEqual(float(trades[0]["price"]), 10.24)
        dividends = api.get_dividends(asset_code="PIMCO_GIS_INCOME")
        self.assertEqual(len(dividends), 1)
        self.assertEqual(float(dividends[0]["gross_local"]), 608)
        self.assertEqual(float(dividends[0]["tax_local"]), 0)

    def test_stock_vesting_reconciles_to_total_quantity_at_latest_valuation_cost(self):
        api.add_trade(api.TradeEntry(
            trade_date="2026-05-17", asset_code="0700", asset_name="腾讯控股",
            market="港股", currency="HKD", side="BUY", quantity=1518, price=456.4,
        ))
        self.storage.save_valuations(__import__("pandas").DataFrame([{
            "uid": "tencent", "date": "2026-08-10", "asset_code": "0700", "asset_name": "腾讯控股",
            "asset_type": "单只股票 (Stock)", "layer": "第三层", "market": "港股", "currency": "HKD",
            "quantity": 1518, "price": 479.20001, "fx_rate": 0.86029, "value_cny": 625796.98,
        }]))
        created = api._create_copilot_pending_draft("position_reconciliation", {
            "as_of": "2026-08-10", "asset_code": "腾讯股票", "target_quantity": 1899,
            "event_type": "vesting", "cost_price_spec": {"type": "latest_valuation"},
        })
        command = created["command"]
        self.assertTrue(command["preview"]["can_execute"])
        self.assertEqual(command["draft"]["asset_code"], "0700")
        self.assertEqual(command["preview"]["layer"], "第三层")
        self.assertEqual(command["preview"]["delta_quantity"], 381)
        self.assertEqual(command["preview"]["cost_price"], 479.20001)
        api.confirm_natural_language_command(command["command_id"], api.CommandConfirmRequest(expected_version=1))

        asset = next(row for row in api.get_assets() if api._asset_code_matches(row["asset_code"], "0700"))
        self.assertEqual(float(asset["quantity"]), 1899)
        self.assertEqual(asset["layer"], "第三层")
        trade_rows = self.storage._read_csv_safe(self.storage.trades_path, api._trade_columns()).fillna("").to_dict(orient="records")
        vesting = next(row for row in trade_rows if row["source_type"] == "stock_vesting")
        self.assertEqual(float(vesting["quantity"]), 381)
        self.assertEqual(float(vesting["price"]), 479.20001)

    def test_balance_reconciliation_builds_baseline_before_delta_sync(self):
        self.storage.save_valuations(__import__("pandas").DataFrame([{
            "uid": "cash", "date": "2026-08-10", "asset_code": "CASH_TEST",
            "asset_name": "Cash", "asset_type": "Cash", "layer": "绗竴灞?",
            "market": "Cash", "currency": "CNY", "quantity": 100, "price": 1,
            "fx_rate": 1, "value_cny": 100,
        }]))
        created = api._create_copilot_pending_draft("position_reconciliation", {
            "as_of": "2026-08-11", "asset_code": "CASH_TEST", "target_quantity": 150,
            "event_type": "position_correction", "cost_price_spec": {"type": "latest_valuation"},
        })
        command = created["command"]
        self.assertTrue(command["preview"]["baseline_required"])
        api.confirm_natural_language_command(command["command_id"], api.CommandConfirmRequest(expected_version=1))

        api._sync_assets_from_trade_positions({"CASH_TEST"})
        asset = next(row for row in api.get_assets() if row["asset_code"] == "CASH_TEST")
        self.assertEqual(float(asset["quantity"]), 150)
        trades = api.get_trades("CASH_TEST")
        self.assertEqual({row["side"] for row in trades}, {"RESET", "BUY"})
        self.assertEqual(float(next(row for row in trades if row["side"] == "RESET")["quantity"]), 100)

    def test_fund_redemption_builds_baseline_and_corrects_later_valuations(self):
        rows = []
        for day in ["2026-07-15", "2026-07-31", "2026-08-10"]:
            rows.append({
                "uid": "fund", "date": day, "asset_code": "ZY030203", "asset_name": "中银天添-FOF",
                "asset_type": "固定收益理财", "layer": "第二层", "market": "场外理财/现金",
                "currency": "CNY", "quantity": 769219.67, "price": 1.0423, "fx_rate": 1,
                "value_cny": round(769219.67 * 1.0423, 2),
            })
        self.storage.save_valuations(__import__("pandas").DataFrame(rows))
        created = api._create_copilot_pending_draft("fund_redemption", {
            "date": "2026-07-22", "asset_code": "中银天添", "quantity": 230765.9, "nav": 1.042856,
        })
        command = created["command"]
        self.assertTrue(command["preview"]["can_execute"])
        self.assertTrue(command["preview"]["baseline_required"])
        self.assertEqual(command["draft"]["asset_code"], "ZY030203")
        self.assertAlmostEqual(command["preview"]["remaining_quantity"], 538453.77)
        api.confirm_natural_language_command(command["command_id"], api.CommandConfirmRequest(expected_version=1))

        trades = self.storage._read_csv_safe(self.storage.trades_path, api._trade_columns()).fillna("")
        self.assertEqual(set(trades["side"]), {"RESET", "SELL"})
        sell = trades[trades["side"] == "SELL"].iloc[0]
        self.assertEqual(float(sell["quantity"]), 230765.9)
        self.assertEqual(float(sell["price"]), 1.042856)
        valuations = self.storage._read_csv_safe(self.storage.valuations_path, [])
        corrected = valuations[
            valuations["asset_code"].astype(str).eq("ZY030203")
            & (valuations["date"].astype(str) >= "2026-07-22")
        ]
        self.assertTrue((corrected["quantity"].astype(float) == 538453.77).all())
        self.assertIn("2026-07-22", set(corrected["date"].astype(str)))

    def test_natural_language_trade_requires_confirmation_and_is_idempotent(self):
        parsed = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="今天以86.5美元买入10股PDD，佣金1美元，理由：恢复目标仓位"
        ))["data"]

        self.assertEqual(parsed["status"], "PENDING_CONFIRMATION")
        self.assertEqual(parsed["draft"]["asset_code"], "PDD")
        self.assertEqual(parsed["draft"]["quantity"], 10)
        self.assertEqual(parsed["preview"]["position_after"], 10)
        self.assertEqual(api.get_trades("PDD"), [])

        request = api.CommandConfirmRequest(expected_version=parsed["version"])
        first = api.confirm_natural_language_command(parsed["command_id"], request)
        second = api.confirm_natural_language_command(parsed["command_id"], request)

        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(len(api.get_trades("PDD")), 1)

    def test_natural_language_sell_preview_blocks_overselling(self):
        parsed = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="以100美元卖出2股PDD"
        ))["data"]

        self.assertFalse(parsed["preview"]["can_execute"])
        self.assertTrue(parsed["preview"]["warnings"])

    def test_natural_language_missing_price_returns_editable_draft(self):
        parsed = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="今天买入10股PDD"
        ))["data"]

        self.assertEqual(parsed["status"], "PENDING_CONFIRMATION")
        self.assertIsNone(parsed["draft"]["price"])
        self.assertIn("成交价", parsed["preview"]["missing_fields"])
        self.assertFalse(parsed["preview"]["can_execute"])

    def test_intent_prompt_recognizes_distribution_analysis(self):
        result = intent_parser.recognize_intent(
            "我想知道我现在低风险的资产占比多少，收益如何",
            model_call=lambda *_: {
                "intent": "asset_distribution_analysis",
                "confidence": 0.98,
                "normalized_request": "查询低风险资产占比和收益",
                "operation": None,
                "entities": {},
                "query": {
                    "metrics": ["allocation", "return"],
                    "risk_level": "low",
                    "group_by": "risk_level",
                },
                "missing_fields": [],
                "reason": "用户要求按风险层分析组合",
            },
        )

        self.assertEqual(result["intent"], "asset_distribution_analysis")
        self.assertEqual(result["query"]["risk_level"], "low")
        self.assertEqual(result["parser"], "deepseek")

    def test_intent_slots_drive_trade_draft_for_natural_word_order(self):
        api.recognize_intent = lambda _text: intent_parser.recognize_intent(
            "今天买了30股PDD 84.5",
            model_call=lambda *_: {
                "intent": "asset_adjustment",
                "confidence": 0.99,
                "normalized_request": "今天以84.5买入30股PDD",
                "operation": "buy",
                "entities": {"asset_code": "PDD", "quantity": 30, "price": 84.5},
                "query": {},
                "missing_fields": [],
                "reason": "已发生买入交易",
            },
        )

        parsed = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="今天买了30股PDD 84.5"
        ))["data"]

        self.assertEqual(parsed["recognized_intent"], "asset_adjustment")
        self.assertEqual(parsed["draft"]["quantity"], 30)
        self.assertEqual(parsed["draft"]["price"], 84.5)

    def test_distribution_intent_returns_read_only_analysis(self):
        result = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="我想知道我现在低风险的资产占比多少，收益如何"
        ))["data"]

        self.assertEqual(result["intent"], "asset_distribution_analysis")
        self.assertEqual(result["status"], "COMPLETED")
        self.assertIn("allocation_pct", result["analysis"]["summary"])
        self.assertFalse(api._pending_commands)

    def test_unknown_intent_exposes_deepseek_candidate_for_debug(self):
        api.recognize_intent = lambda _text: intent_parser.recognize_intent(
            "每当PDD跌破80美元提醒我",
            model_call=lambda *_: {
                "intent": "unknown",
                "candidate_intent": "asset_price_alert",
                "interpretation": "为PDD创建跌破80美元的价格提醒",
                "confidence": 0.97,
                "normalized_request": "创建PDD价格提醒",
                "operation": None,
                "entities": {"asset_code": "PDD", "price": 80, "currency": "USD"},
                "query": {},
                "missing_fields": [],
                "reason": "用户要求未来条件触发通知，不属于当前三类意图",
            },
        )

        result = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="每当PDD跌破80美元提醒我"
        ))["data"]

        self.assertEqual(result["status"], "NEEDS_REVIEW")
        self.assertEqual(result["recognition"]["candidate_intent"], "asset_price_alert")
        self.assertEqual(result["recognition"]["parser"], "deepseek")
        self.assertFalse(result["debug"]["persisted"])

    def test_cashflow_phrase_is_forced_out_of_trade_domain(self):
        api.recognize_intent = lambda _text: intent_parser.recognize_intent(
            "今天茅台分红了14000块",
            model_call=lambda *_: {
                "intent": "asset_adjustment",
                "candidate_intent": None,
                "interpretation": "记录茅台分红14000元",
                "confidence": 0.93,
                "normalized_request": "记录茅台分红14000元",
                "operation": "buy",
                "entities": {"asset_name": "茅台", "price": 14000, "currency": "CNY"},
                "query": {},
                "missing_fields": [],
                "reason": "模型错误地归为资产调整",
            },
        )

        result = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="今天茅台分红了14000块"
        ))["data"]

        self.assertEqual(result["intent"], "cashflow.dividend.create")
        self.assertEqual(result["status"], "PENDING_CONFIRMATION")
        self.assertEqual(result["recognition"]["candidate_intent"], "record_dividend")
        self.assertEqual(result["recognition"]["flow"], "record_dividend")
        self.assertEqual(result["recognition"]["capability"]["status"], "matched")
        self.assertTrue(result["recognition"]["domain_boundary_override"])
        self.assertEqual(result["preview"]["gross_local"], 14000)
        self.assertEqual(api.get_dividends(), [])

    def test_per_share_dividend_resolves_portfolio_quantity_and_requires_confirmation(self):
        self.storage.save_valuations(api.pd.DataFrame([{
            "uid": "dbs-fund-snapshot",
            "date": "2026-07-15",
            "asset_code": "DBS",
            "asset_name": "DBS香港账户",
            "asset_type": "公募/私募基金 (Fund)",
            "layer": "第二层",
            "market": "美股",
            "currency": "USD",
            "quantity": 1000,
            "price": 10,
            "fx_rate": 7.2,
            "value_cny": 72000,
        }]))

        parsed = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="2026年7月15日DBS基金每股分红0.05美元"
        ))["data"]

        self.assertEqual(parsed["intent"], "cashflow.dividend.create")
        self.assertEqual(parsed["status"], "PENDING_CONFIRMATION")
        self.assertEqual(parsed["draft"]["asset_code"], "DBS")
        self.assertEqual(parsed["draft"]["asset_name"], "DBS香港账户")
        self.assertEqual(parsed["draft"]["amount_basis"], "per_share")
        self.assertEqual(parsed["draft"]["per_share_amount"], 0.05)
        self.assertEqual(parsed["draft"]["quantity"], 1000)
        self.assertEqual(parsed["preview"]["gross_local"], 50)
        self.assertEqual(parsed["preview"]["net_cny"], 360)
        self.assertNotIn("asset_code", parsed["recognition"]["missing_slots"])
        self.assertEqual(api.get_dividends(), [])

        request = api.CommandConfirmRequest(expected_version=parsed["version"])
        first = api.confirm_natural_language_command(parsed["command_id"], request)
        second = api.confirm_natural_language_command(parsed["command_id"], request)

        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        rows = api.get_dividends(2026, "DBS")
        self.assertEqual(len(rows), 1)
        self.assertEqual(float(rows[0]["net_cny"]), 360)

    def test_annual_income_combines_sale_realized_pnl_and_net_dividends(self):
        api.add_trade(api.TradeEntry(
            trade_date="2026-01-10", asset_code="TEST", asset_name="Test Asset",
            market="A股", currency="CNY", side="BUY", quantity=10, price=100,
        ))
        api.add_trade(api.TradeEntry(
            trade_date="2026-06-10", asset_code="TEST", asset_name="Test Asset",
            market="A股", currency="CNY", side="SELL", quantity=10, price=120,
        ))
        api.add_dividend(api.DividendEntry(
            payment_date="2026-07-15", asset_code="TEST", asset_name="Test Asset",
            market="A股", currency="CNY", amount_basis="total",
            gross_amount=60, tax=10, net_amount=50, fx_rate=1,
        ))

        annual = api.get_annual_income()
        row = next(item for item in annual["years"] if item["year"] == 2026)

        self.assertEqual(row["sale_realized_pnl_cny"], 200)
        self.assertEqual(row["dividend_income_cny"], 50)
        self.assertEqual(row["total_realized_income_cny"], 250)
        self.assertIn("卖出本金不计入收益", annual["definition"])

    def test_strict_action_api_interest_requires_confirmation_then_persists(self):
        draft_response = api.execute_copilot_actions(api.ActionExecuteRequest(
            actions=[{
                "action_type": "CALL_TOOL",
                "tool_name": "cashflow.record_interest",
                "arguments": {
                    "date": "2026-07-15", "amount": 120, "currency": "CNY",
                    "asset_code": "CASH_CNY", "notes": "活期利息",
                },
            }],
            user_text="今天收到活期利息120元",
            flow="record_interest",
            current_date="2026-07-15",
        ))["data"]

        draft_result = next(iter(draft_response["results"].values()))
        command_id = draft_result["command_id"]
        self.assertEqual(draft_result["status"], "PENDING_CONFIRMATION")
        self.assertTrue(api._cashflow_frame().empty)

        confirm_response = api.execute_copilot_actions(api.ActionExecuteRequest(
            actions=[{
                "action_type": "CALL_TOOL",
                "tool_name": "command.confirm",
                "arguments": {"command_id": command_id, "expected_version": 1},
            }],
            user_text="确认",
            flow="confirm_command",
            current_date="2026-07-15",
        ))["data"]

        self.assertEqual(confirm_response["status"], "COMPLETED")
        rows = api._cashflow_frame()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows.iloc[0]["type"], "interest")
        self.assertEqual(float(rows.iloc[0]["net_cny"]), 120)
        annual = api.get_annual_income()
        year = next(item for item in annual["years"] if item["year"] == 2026)
        self.assertEqual(year["interest_income_cny"], 120)
        self.assertEqual(year["total_realized_income_cny"], 120)

    def test_asset_snapshot_summary_uses_all_latest_assets_and_three_layers(self):
        self.storage.save_valuations(api.pd.DataFrame([
            {"uid": "l1", "date": "2026-07-15", "asset_code": "L1", "asset_name": "Layer 1", "asset_type": "Cash", "layer": "第一层", "market": "现金", "currency": "CNY", "quantity": 100, "price": 1, "fx_rate": 1, "value_cny": 100},
            {"uid": "l2", "date": "2026-07-15", "asset_code": "L2", "asset_name": "Layer 2", "asset_type": "Fund", "layer": "第二层", "market": "场外", "currency": "CNY", "quantity": 200, "price": 1, "fx_rate": 1, "value_cny": 200},
            {"uid": "l3", "date": "2026-07-15", "asset_code": "L3", "asset_name": "Layer 3", "asset_type": "Stock", "layer": "第三层", "market": "A股", "currency": "CNY", "quantity": 300, "price": 1, "fx_rate": 1, "value_cny": 300},
        ]))

        summary = api.get_asset_snapshot_summary()
        by_layer = {row["layer"]: row for row in summary["layer_distribution"]}

        self.assertEqual(summary["total_asset_cny"], 600)
        self.assertEqual(summary["asset_count"], 3)
        self.assertEqual(by_layer["第一层"]["value_cny"], 100)
        self.assertEqual(by_layer["第二层"]["value_cny"], 200)
        self.assertEqual(by_layer["第三层"]["value_cny"], 300)
        self.assertEqual(sum(row["allocation_pct"] for row in by_layer.values()), 100)

    def test_portfolio_timeseries_uses_canonical_valuation_snapshots(self):
        self.storage.save_valuations(api.pd.DataFrame([
            {"uid": "pdd", "date": "2026-08-13", "asset_code": "PDD", "asset_name": "PDD", "asset_type": "Stock", "layer": "第三层", "market": "美股", "currency": "USD", "quantity": 100, "price": 80, "fx_rate": 7, "value_cny": 56000},
            {"uid": "cash", "date": "2026-08-13", "asset_code": "CASH", "asset_name": "Cash", "asset_type": "Cash", "layer": "第一层", "market": "现金", "currency": "CNY", "quantity": 44000, "price": 1, "fx_rate": 1, "value_cny": 44000},
            {"uid": "pdd", "date": "2026-08-16", "asset_code": "PDD", "asset_name": "PDD", "asset_type": "Stock", "layer": "第三层", "market": "美股", "currency": "USD", "quantity": 100, "price": 90, "fx_rate": 7, "value_cny": 63000},
            {"uid": "cash", "date": "2026-08-16", "asset_code": "CASH", "asset_name": "Cash", "asset_type": "Cash", "layer": "第一层", "market": "现金", "currency": "CNY", "quantity": 44000, "price": 1, "fx_rate": 1, "value_cny": 44000},
        ]))
        self.storage._append_csv_safe(self.storage.trades_path, api.pd.DataFrame([{
            "uid": "bad-bootstrap", "date": "2026-08-10", "asset_code": "PDD", "asset_name": "PDD",
            "market": "美股", "currency": "USD", "side": "BUY", "quantity": 999, "price": 80,
            "fee": 0, "tax": 0, "fx_rate": 7, "net_local": 79920,
        }]), unique_cols=["uid"])

        rows = api.get_portfolio_timeseries(freq="monthly")
        latest = rows[-1]
        holdings = {row["asset_code"]: row for row in latest["holdings"]}

        self.assertEqual(latest["total_value_cny"], 107000)
        self.assertEqual(holdings["PDD"]["quantity"], 100)
        self.assertEqual(latest["source"], "valuations_canonical")
        self.assertEqual(api.get_asset_snapshot_summary()["total_asset_cny"], latest["total_value_cny"])

        reconciliation = api.get_portfolio_reconciliation()
        self.assertEqual(reconciliation["status"], "NEEDS_REVIEW")
        pdd = next(row for row in reconciliation["canonical_overrides"] if row["asset_code"] == "PDD")
        self.assertEqual(pdd["canonical_quantity"], 100)
        self.assertEqual(pdd["trade_replay_quantity"], 999)
        self.assertEqual(pdd["status"], "CANONICAL_AUTHORITATIVE")

    def test_new_trade_applies_delta_to_canonical_position_without_replaying_bad_history(self):
        self.storage.save_valuations(api.pd.DataFrame([{
            "uid": "pdd", "date": "2026-08-13", "asset_code": "PDD", "asset_name": "PDD",
            "asset_type": "Stock", "layer": "第三层", "market": "美股", "currency": "USD",
            "quantity": 100, "price": 80, "fx_rate": 7, "value_cny": 56000,
        }]))
        self.storage._append_csv_safe(self.storage.trades_path, api.pd.DataFrame([{
            "uid": "bad-history", "date": "2026-05-01", "asset_code": "PDD", "asset_name": "PDD",
            "market": "美股", "currency": "USD", "side": "BUY", "quantity": 999, "price": 80,
            "fee": 0, "tax": 0, "fx_rate": 7, "net_local": 79920,
        }]), unique_cols=["uid"])

        api.add_trade(api.TradeEntry(
            trade_date="2026-08-16", asset_code="PDD", asset_name="PDD", market="美股",
            currency="USD", side="BUY", quantity=10, price=82,
        ))
        after_buy = next(row for row in api.get_assets() if row["asset_code"] == "PDD")
        self.assertEqual(float(after_buy["quantity"]), 110)

        api.add_trade(api.TradeEntry(
            trade_date="2026-08-16", asset_code="PDD", asset_name="PDD", market="美股",
            currency="USD", side="SELL", quantity=20, price=83,
        ))
        after_sell = next(row for row in api.get_assets() if row["asset_code"] == "PDD")
        self.assertEqual(float(after_sell["quantity"]), 90)

    def test_parser_info_exposes_prompt_and_non_reasoning_model(self):
        info = api.get_command_parser_info()

        self.assertEqual(info["model"], "deepseek-v4-pro")
        self.assertTrue(info["chain_of_thought_enabled"])
        self.assertIn("record_cashflow", info["prompt"])
        self.assertIn("record_trade", info["flow_registry"])

    def test_command_generator_native_schema_routes_trade(self):
        result = intent_parser.recognize_intent(
            "今天买了30股PDD 84.5",
            model_call=lambda *_: {
                "speech_act": "record",
                "domain": "trade",
                "flow": "record_trade",
                "confidence": 0.99,
                "interpretation": "记录今天买入30股PDD的交易",
                "candidate_flows": [{"flow": "record_trade", "confidence": 0.99, "reason": "包含已发生买入"}],
                "commands": [
                    {"type": "start_flow", "flow": "record_trade"},
                    {"type": "set_slot", "slot": "asset_code", "value": "PDD", "source_text": "PDD", "inferred": False},
                ],
                "slots": {"side": "BUY", "asset_code": "PDD", "quantity": 30, "price": 84.5},
                "missing_slots": [],
                "decision_trace": {
                    "recognized_cues": ["买了", "30股", "PDD", "84.5"],
                    "selected_because": "描述了一笔已经发生的证券买入",
                    "alternatives_rejected": [{"flow": "simulate_trade", "reason": "没有假设语气"}],
                    "assumptions": [],
                },
            },
        )

        self.assertEqual(result["intent"], "asset_adjustment")
        self.assertEqual(result["flow"], "record_trade")
        self.assertEqual(result["entities"]["quantity"], 30)
        self.assertEqual(result["capability"]["status"], "matched")
        self.assertTrue(result["decision_trace"]["recognized_cues"])

    def test_streamed_reasoning_is_attached_to_normalized_debug_result(self):
        result = intent_parser.recognize_intent_from_model_result(
            "今天买了30股PDD 84.5",
            {
                "speech_act": "record",
                "domain": "trade",
                "flow": "record_trade",
                "confidence": 0.99,
                "slots": {"side": "BUY", "asset_code": "PDD", "quantity": 30, "price": 84.5},
                "decision_trace": {"recognized_cues": ["买了", "30股"]},
            },
            reasoning_content="先识别为已发生交易，再检查必需字段。",
        )

        self.assertEqual(result["parser"], "deepseek_stream")
        self.assertIn("已发生交易", result["debug"]["reasoning_content"])
        self.assertEqual(result["flow"], "record_trade")

    def test_asset_resolver_prefers_existing_portfolio_asset(self):
        recognition = {
            "flow": "query_asset_price",
            "intent": "asset_query",
            "entities": {"asset_name": "紫金矿业"},
            "query": {},
            "slots": {"asset_name": "紫金矿业"},
            "capability": {"status": "matched"},
            "decision_trace": {},
        }
        resolved = slot_resolvers.resolve_typed_slots(
            recognition,
            [{"asset_code": "601899", "asset_name": "紫金矿业", "market": "A股", "currency": "CNY"}],
            original_text="我想查紫金矿业的价格",
        )

        self.assertEqual(resolved["asset_resolution"]["status"], "resolved")
        self.assertEqual(resolved["asset_resolution"]["source"], "portfolio")
        self.assertEqual(resolved["query"]["asset_code"], "601899")
        self.assertTrue(resolved["asset_resolution"]["selected"]["in_portfolio"])

    def test_asset_resolver_requires_market_for_non_portfolio_dual_listing(self):
        recognition = {
            "flow": "query_asset_price",
            "intent": "asset_query",
            "entities": {"asset_name": "紫金矿业"},
            "query": {},
            "slots": {"asset_name": "紫金矿业"},
            "capability": {"status": "matched"},
            "decision_trace": {},
        }
        ambiguous = slot_resolvers.resolve_typed_slots(
            recognition, [], original_text="我想查紫金矿业的价格"
        )
        hk = slot_resolvers.resolve_typed_slots(
            recognition, [], original_text="我想查港股紫金矿业的价格"
        )

        self.assertEqual(ambiguous["capability"]["status"], "ambiguous")
        self.assertEqual(len(ambiguous["clarification"]["options"]), 2)
        self.assertEqual(hk["query"]["asset_code"], "02899.HK")

    def test_price_query_ambiguity_never_falls_back_to_all_assets(self):
        api.recognize_intent = lambda _text: {
            "flow": "query_asset_price",
            "intent": "asset_query",
            "speech_act": "query",
            "domain": "market_data",
            "entities": {"asset_name": "紫金矿业"},
            "query": {},
            "slots": {"asset_name": "紫金矿业"},
            "capability": {"status": "matched", "available": True},
            "decision_trace": {},
        }

        result = api.parse_natural_language_command(api.NaturalLanguageCommandRequest(
            text="我想查紫金矿业的价格"
        ))["data"]

        self.assertEqual(result["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(result["recognition"]["asset_resolution"]["status"], "ambiguous")
        self.assertNotIn("analysis", result)

    def test_time_resolver_normalizes_relative_period(self):
        resolved = slot_resolvers.resolve_time_slot(
            {"query": {}, "slots": {}},
            "查询紫金矿业近一周的价格",
            current_date=date(2026, 7, 11),
        )

        self.assertEqual(resolved["normalized"]["start"], "2026-07-04")
        self.assertEqual(resolved["normalized"]["end"], "2026-07-11")

    def test_deepseek_stream_preserves_finish_reason_and_usage(self):
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(reasoning_content="分析", content=None), finish_reason=None
            )], usage=None),
            SimpleNamespace(choices=[SimpleNamespace(
                delta=SimpleNamespace(reasoning_content=None, content='{"ok":true}'), finish_reason="stop"
            )], usage=None),
            SimpleNamespace(choices=[], usage=SimpleNamespace(
                model_dump=lambda: {"completion_tokens": 12, "completion_tokens_details": {"reasoning_tokens": 8}}
            )),
        ]
        client = DeepSeekLLM()
        client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **_kwargs: chunks
        )))

        events = list(client.stream_chat_with_reasoning(
            system_prompt="test", user_message="test", max_tokens=4096
        ))

        self.assertEqual([event["type"] for event in events], ["reasoning", "content", "finish", "usage"])
        self.assertEqual(events[2]["finish_reason"], "stop")
        self.assertEqual(events[3]["usage"]["completion_tokens_details"]["reasoning_tokens"], 8)

    @patch("alpha_lite.llm.get_llm")
    def test_command_stream_routes_strict_actions_instead_of_free_text(self, get_llm):
        action_json = json.dumps({
            "flow": "clarify_action",
            "flow_risk": "none",
            "actions": [{
                "action_type": "REQUEST_CLARIFICATION",
                "tool_name": "system.request_clarification",
                "arguments": {"required_slots": ["comparison_basis"], "question_code": "INTRADAY_COMPARISON_BASIS"},
                "reason_code": "INTRADAY_COMPARISON_BASIS",
            }],
            "decision_trace": {"recognized_cues": ["今天"], "selected_because": "比较基准不明确", "assumptions": []},
        }, ensure_ascii=False)

        class FakeLlm:
            def stream_chat_with_reasoning(self, **_kwargs):
                yield {"type": "reasoning", "delta": "识别比较基准"}
                yield {"type": "content", "delta": action_json}
                yield {"type": "finish", "finish_reason": "stop"}

        get_llm.return_value = FakeLlm()
        response = api.stream_natural_language_command(api.NaturalLanguageCommandRequest(text="今天资产变化了多少？"))

        async def consume():
            chunks = []
            async for chunk in response.body_iterator:
                chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))
            return "".join(chunks)

        events = [json.loads(line) for line in asyncio.run(consume()).splitlines() if line.strip()]
        result = next(event["payload"] for event in events if event["type"] == "result")
        self.assertEqual(result["data"]["status"], "NEEDS_CLARIFICATION")
        self.assertEqual(result["data"]["actions"][0]["tool_name"], "system.request_clarification")
        self.assertEqual(result["data"]["recognition"]["parser"], "deepseek_stream_action_generator")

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

        self.assertFalse(any(row["asset_code"] == "PDD" for row in api.get_assets()))
        self.assertFalse(any(row["asset_code"] == "PDD" for row in api.get_trade_position_summary()))
        self.assertFalse(any(row["asset_code"] == "PDD" for row in api.get_asset_performance()["assets"]))
        self.assertEqual(len(api.get_trades("PDD")), 2)

        all_assets = api.get_assets(include_hidden=True)
        pdd_asset = next(row for row in all_assets if row["asset_code"] == "PDD")
        self.assertEqual(pdd_asset["visibility"], "ARCHIVED")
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

    def test_zero_quantity_non_trade_asset_is_hidden_from_current_views(self):
        self.storage.save_valuations(__import__("pandas").DataFrame([{
            "uid": "closed-fund", "date": "2026-08-11", "asset_code": "CLOSED_FUND",
            "asset_name": "Closed Fund", "asset_type": "Fund", "layer": "绗簩灞?",
            "market": "OTC", "currency": "CNY", "quantity": 0, "price": 1.05,
            "fx_rate": 1, "value_cny": 0,
        }]))

        self.assertFalse(any(row["asset_code"] == "CLOSED_FUND" for row in api.get_assets()))
        archived_view = api.get_assets(include_hidden=True)
        self.assertTrue(any(row["asset_code"] == "CLOSED_FUND" for row in archived_view))

    def test_asset_performance_reports_coverage_and_uses_canonical_stock_quantity(self):
        self.storage.save_valuations(__import__("pandas").DataFrame([
            {
                "uid": "covered", "date": "2026-08-11", "asset_code": "COVERED",
                "asset_name": "Covered", "asset_type": "Stock", "layer": "第三层",
                "market": "A股", "currency": "CNY", "quantity": 10, "price": 10,
                "fx_rate": 1, "value_cny": 100,
            },
            {
                "uid": "missing", "date": "2026-08-11", "asset_code": "MISSING",
                "asset_name": "Missing cost", "asset_type": "Fund", "layer": "第二层",
                "market": "场外基金", "currency": "CNY", "quantity": 20, "price": 10,
                "fx_rate": 1, "value_cny": 200,
            },
            {
                "uid": "mismatch", "date": "2026-08-11", "asset_code": "MISMATCH",
                "asset_name": "Mismatch", "asset_type": "Fund", "layer": "第二层",
                "market": "场外基金", "currency": "CNY", "quantity": 30, "price": 10,
                "fx_rate": 1, "value_cny": 300,
            },
            {
                "uid": "stock-sync", "date": "2026-08-11", "asset_code": "STOCK_SYNC",
                "asset_name": "Canonical stock", "asset_type": "Stock", "layer": "第三层",
                "market": "A股", "currency": "CNY", "quantity": 40, "price": 10,
                "fx_rate": 1, "value_cny": 400,
            },
        ]))
        self.storage._append_csv_safe(self.storage.trades_path, __import__("pandas").DataFrame([
            {
                "uid": "covered-buy", "date": "2026-08-01", "asset_code": "COVERED",
                "asset_name": "Covered", "market": "A股", "currency": "CNY", "side": "BUY",
                "quantity": 10, "price": 9, "fee": 0, "tax": 0, "fx_rate": 1, "net_local": 90,
            },
            {
                "uid": "mismatch-buy", "date": "2026-08-01", "asset_code": "MISMATCH",
                "asset_name": "Mismatch", "market": "A股", "currency": "CNY", "side": "BUY",
                "quantity": 25, "price": 9, "fee": 0, "tax": 0, "fx_rate": 1, "net_local": 225,
            },
            {
                "uid": "stock-sync-buy", "date": "2026-08-01", "asset_code": "STOCK_SYNC",
                "asset_name": "Canonical stock", "market": "A股", "currency": "CNY", "side": "BUY",
                "quantity": 35, "price": 8, "fee": 0, "tax": 0, "fx_rate": 1, "net_local": 280,
            },
        ]), unique_cols=["uid"])

        performance = api.get_asset_performance()
        summary = performance["summary"]
        stock = next(row for row in performance["assets"] if row["asset_code"] == "STOCK_SYNC")

        self.assertEqual(summary["open_asset_count"], 4)
        self.assertEqual(summary["covered_asset_count"], 2)
        self.assertEqual(summary["missing_cost_asset_count"], 1)
        self.assertEqual(summary["position_mismatch_asset_count"], 1)
        self.assertEqual(summary["canonical_quantity_asset_count"], 1)
        self.assertEqual(summary["market_value_cny"], 1000)
        self.assertEqual(summary["covered_market_value_cny"], 500)
        self.assertEqual(summary["market_value_coverage_pct"], 50)
        self.assertEqual(stock["position_qty"], 40)
        self.assertEqual(stock["trade_replay_quantity"], 35)
        self.assertEqual(stock["avg_cost_local"], 8)
        self.assertEqual(stock["position_cost_cny"], 320)
        self.assertEqual(stock["unrealized_pnl_cny"], 80)
        self.assertTrue(stock["quantity_reconciled_to_canonical"])

    def test_broker_cost_reset_anchors_current_stock_cost(self):
        self.storage.save_valuations(__import__("pandas").DataFrame([{
            "uid": "pdd", "date": "2026-08-21", "asset_code": "PDD",
            "asset_name": "PDD", "asset_type": "Stock", "layer": "第三层",
            "market": "美股", "currency": "USD", "quantity": 8, "price": 110,
            "fx_rate": 7, "value_cny": 6160,
        }]))
        self.storage._append_csv_safe(self.storage.trades_path, __import__("pandas").DataFrame([
            {
                "uid": "historical-buy", "date": "2026-08-01", "asset_code": "PDD",
                "asset_name": "PDD", "market": "美股", "currency": "USD", "side": "BUY",
                "quantity": 20, "price": 80, "fee": 0, "tax": 0, "fx_rate": 7,
                "gross_local": 1600, "net_local": 1600, "source_type": "manual_trade",
            },
            {
                "uid": "historical-sell", "date": "2026-08-10", "asset_code": "PDD",
                "asset_name": "PDD", "market": "美股", "currency": "USD", "side": "SELL",
                "quantity": 5, "price": 120, "fee": 0, "tax": 0, "fx_rate": 7,
                "gross_local": 600, "net_local": 600, "source_type": "manual_trade",
            },
            {
                "uid": "broker-reset", "date": "2026-08-21", "asset_code": "PDD",
                "asset_name": "PDD", "market": "美股", "currency": "USD", "side": "RESET",
                "quantity": 10, "price": 101.25, "fee": 0, "tax": 0, "fx_rate": 7,
                "gross_local": 1012.5, "net_local": 1012.5,
                "source_type": "broker_cost_reconciliation",
            },
            {
                "uid": "post-baseline-sell", "date": "2026-08-22", "asset_code": "PDD",
                "asset_name": "PDD", "market": "美股", "currency": "USD", "side": "SELL",
                "quantity": 2, "price": 120, "fee": 0, "tax": 0, "fx_rate": 7,
                "gross_local": 240, "net_local": 240, "source_type": "manual_trade",
            },
        ]), unique_cols=["uid"])

        with patch.object(api, "_latest_asset_price", return_value=120):
            performance = api.get_asset_performance()
        pdd = next(row for row in performance["assets"] if row["asset_code"] == "PDD")

        self.assertEqual(pdd["position_qty"], 8)
        self.assertEqual(pdd["avg_cost_local"], 101.25)
        self.assertEqual(pdd["position_cost_cny"], 5670)
        self.assertEqual(pdd["unrealized_pnl_cny"], 490)
        self.assertEqual(pdd["realized_pnl_cny"], 262.5)
        self.assertEqual(pdd["total_pnl_cny"], 752.5)
        self.assertEqual(pdd["cost_source"], "BROKER_FIXED_BASELINE")
        self.assertEqual(pdd["realized_pnl_status"], "UNCALIBRATED_BEFORE_BASELINE")
        self.assertEqual(pdd["uncalibrated_sell_count"], 1)
        self.assertFalse(any(row["uid"] == "historical-sell" for row in performance["sell_events"]))
        sell = next(row for row in performance["sell_events"] if row["uid"] == "post-baseline-sell")
        self.assertEqual(sell["avg_cost_local"], 101.25)
        self.assertEqual(sell["realized_pnl_local"], 37.5)
        self.assertEqual(performance["summary"]["broker_cost_asset_count"], 1)
        self.assertEqual(performance["summary"]["uncalibrated_realized_asset_count"], 1)
        self.assertEqual(performance["summary"]["uncalibrated_sell_count"], 1)

    def test_provider_cache_keeps_market_quotes_in_memory_and_persists_non_market_data(self):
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
        cached = api._get_provider_cache(previous_close_key)
        self.assertIsNotNone(cached)
        self.assertTrue(cached.ok)
        self.assertEqual(cached.source, "fmp")
        self.assertFalse(self.storage.provider_cache_path.exists())

        metrics_key = (
            "FINANCIAL_METRICS", "PDD", "US", "EQUITY", "USD", None, "2026-05-30",
            ("metrics",), (), ("fmp",),
        )
        api._set_provider_cache(metrics_key, ProviderResult.success("fmp", {"pe": 12.3}, raw={"date": "2026-05-30"}))
        self.assertTrue(self.storage.provider_cache_path.exists())
        disk_text_before = self.storage.provider_cache_path.read_text(encoding="utf-8")
        self.assertIn("financial_metrics", disk_text_before)
        self.assertNotIn("previous_close", disk_text_before)

        fx_key = (
            "FX", None, "GLOBAL", "FX", "USD", "CNY", "2026-05-30",
            ("rate",), (("rate_kind", "previous_close"),), ("fmp",),
        )
        api._set_provider_cache(fx_key, ProviderResult.success("fmp", 6.7657, raw={"date": "2026-05-29"}))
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
        self.storage.historical_fx_path.write_text("date,currency,target_currency,close,source,error\n2026-05-30,USD,CNY,7.2,fmp,\n", encoding="utf-8")
        self.storage.provider_cache_path.write_text("cache_id\n1\n", encoding="utf-8")

        response = api.clear_cache()

        self.assertTrue(self.storage.historical_prices_path.exists())
        self.assertTrue(self.storage.historical_fx_path.exists())
        self.assertFalse(self.storage.provider_cache_path.exists())
        self.assertTrue(response["historical_prices_preserved"])
        self.assertTrue(response["historical_fx_preserved"])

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

    def test_historical_build_records_write_error_without_crashing_thread(self):
        api.add_or_update_asset(api.AssetEntry(
            layer="第三层", asset_type="单只股票 (Stock)", asset_code="PDD", asset_name="PDD",
            market="美股", currency="USD", quantity=1, price=100, fx_rate=7.2, record_date="2026-05-30",
        ))
        api.registry.get_latest_price = lambda *args, **kwargs: ProviderResult.success(
            "fmp", 101.5, as_of=date.today(), raw={"date": date.today().isoformat()},
        )

        with patch.object(api.HistoricalPriceStore, "upsert_result", side_effect=PermissionError("OneDrive busy")):
            api._build_historical_prices_for_manager(self.storage)

        progress = api._historical_price_store.progress.to_dict()
        self.assertEqual(progress["completed_items"], 1)
        self.assertEqual(progress["failed_items"], 1)
        self.assertIn("OneDrive busy", progress["last_error"])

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
        self.assertEqual([item["id"] for item in response["data"]["supported_agents"]], ["value_research"])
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
            selected_agents=["value_research"],
            user_question="现在更像便宜还是稳健？",
        ))

        self.assertEqual(response["status"], "success")
        self.assertEqual(response["data"]["ticker"], "NVDA")
        self.assertEqual(len(response["data"]["reports"]), 1)
        self.assertEqual(response["data"]["coverage"]["company_name"], "NVIDIA")
        self.assertEqual(response["data"]["reports"][0]["agent_id"], "value_research")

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
            selected_agents=["value_research"],
            user_question="第一问",
        ))
        run_id = first["data"]["run_id"]

        self.assertTrue(run_id)
        self.assertEqual(len(first["data"]["messages"]), 2)

        second = agent_api.run_agent_mvp(agent_api.AgentRunRequest(
            run_id=run_id,
            ticker="NVDA",
            end_date="2026-05-31",
            selected_agents=["value_research"],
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

    @patch.object(api, "_fetch_ah_return_prices", return_value={})
    @patch.object(api, "_fetch_us_return_prices", return_value={})
    def test_rebalance_preview_uses_local_currency_and_override_values(self, _us_prices, _ah_prices):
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
        api._fetch_fx_rate = lambda currency, target_currency, as_of=None, refresh=False: {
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

    def test_close_price_batch_uses_local_csv_without_provider_call(self):
        store = api._ensure_market_data_repository().prices
        store.upsert_result(
            "PDD", Market.US, api.date.today(), "close",
            ProviderResult.success("fmp", 111, raw={"date": api.date.today().isoformat()}),
        )
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request)
            return ProviderResult.failure("registry", "local close should have been used")

        api.registry.fetch = fake_fetch
        results = api._fetch_us_return_prices([
            {"asset_code": "PDD", "market": "美股", "currency": "USD"},
        ], use_live=False)

        self.assertEqual(results["PDD"].data, 111.0)
        self.assertTrue(results["PDD"].raw["from_historical"])
        self.assertEqual(calls, [])

    def test_portfolio_timeseries_never_calls_provider_for_snapshot_prices(self):
        self.storage.save_valuations(api.pd.DataFrame([
            {"uid": "local", "date": "2026-05-30", "asset_code": "600000", "asset_name": "本地快照测试", "asset_type": "Stock", "layer": "第三层", "market": "A股", "currency": "CNY", "quantity": 10, "price": 10, "fx_rate": 1, "value_cny": 100},
            {"uid": "local", "date": "2026-06-01", "asset_code": "600000", "asset_name": "本地快照测试", "asset_type": "Stock", "layer": "第三层", "market": "A股", "currency": "CNY", "quantity": 10, "price": 11, "fx_rate": 1, "value_cny": 110},
        ]))
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request)
            return ProviderResult.failure("registry", "network must not be used by timeseries")

        api.registry.fetch = fake_fetch
        rows = api.get_portfolio_timeseries("2026-05-30", "2026-06-01", "monthly")

        self.assertEqual(len(rows), 2)
        self.assertEqual(calls, [])
        self.assertEqual(rows[-1]["holdings"][0]["price_source"], "valuation_snapshot")
        self.assertEqual(rows[-1]["total_value_cny"], 110)

    def test_portfolio_timeseries_resamples_before_calculating_period_change(self):
        self.storage.save_valuations(api.pd.DataFrame([
            {"uid": "local", "date": "2026-05-31", "asset_code": "600000", "asset_name": "月度聚合测试", "asset_type": "Stock", "layer": "第三层", "market": "A股", "currency": "CNY", "quantity": 10, "price": 10, "fx_rate": 1, "value_cny": 100},
            {"uid": "local", "date": "2026-06-01", "asset_code": "600000", "asset_name": "月度聚合测试", "asset_type": "Stock", "layer": "第三层", "market": "A股", "currency": "CNY", "quantity": 10, "price": 11, "fx_rate": 1, "value_cny": 110},
            {"uid": "local", "date": "2026-06-15", "asset_code": "600000", "asset_name": "月度聚合测试", "asset_type": "Stock", "layer": "第三层", "market": "A股", "currency": "CNY", "quantity": 10, "price": 15, "fx_rate": 1, "value_cny": 150},
        ]))

        rows = api.get_portfolio_timeseries(freq="monthly")

        self.assertEqual([(row["date"], row["total_value_cny"]) for row in rows], [
            ("2026-05-31", 100),
            ("2026-06-15", 150),
        ])
        self.assertEqual(rows[-1]["change_cny"], 50)

    def test_portfolio_timeseries_rejects_daily_frequency(self):
        with self.assertRaises(api.HTTPException) as context:
            api.get_portfolio_timeseries(freq="daily")

        self.assertEqual(context.exception.status_code, 400)

    def test_portfolio_timeseries_merges_restored_history_from_may_first(self):
        api.pd.DataFrame([
            {"date": "2026-04-30", "total_value_cny": 90000, "asset_count": 10, "coverage_pct": 100, "source": "backup"},
            {"date": "2026-05-30", "total_value_cny": 100000, "asset_count": 12, "coverage_pct": 100, "source": "backup"},
            {"date": "2026-06-30", "total_value_cny": 110000, "asset_count": 12, "coverage_pct": 100, "source": "backup"},
        ]).to_csv(Path(self.storage.base_dir) / "portfolio_history.csv", index=False)
        self.storage.save_valuations(api.pd.DataFrame([{
            "uid": "cash", "date": "2026-08-19", "asset_code": "CASH", "asset_name": "Cash",
            "asset_type": "Cash", "layer": "第一层", "market": "现金", "currency": "CNY",
            "quantity": 120000, "price": 1, "fx_rate": 1, "value_cny": 120000,
        }]))

        rows = api.get_portfolio_timeseries(freq="monthly")

        self.assertEqual([(row["date"], row["total_value_cny"]) for row in rows], [
            ("2026-05-30", 100000),
            ("2026-06-30", 110000),
            ("2026-08-19", 120000),
        ])
        self.assertEqual(rows[1]["change_cny"], 10000)

    def test_live_price_uses_memory_ttl_without_persisting_provider_cache(self):
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.params.get("price_kind"))
            return ProviderResult.success("fmp", {"price": 112}, raw={"date": "2026-05-30"})

        api.registry.fetch = fake_fetch
        assets = [{"asset_code": "PDD", "market": "美股", "currency": "USD"}]
        first = api._fetch_us_price_requests(assets, "live", api.LIVE_PRICE_CACHE_TTL_SECONDS)
        second = api._fetch_us_price_requests(assets, "live", api.LIVE_PRICE_CACHE_TTL_SECONDS)

        self.assertEqual(first["PDD"].data, {"price": 112})
        self.assertEqual(second["PDD"].data, {"price": 112})
        self.assertEqual(calls, ["live"])
        self.assertFalse(self.storage.provider_cache_path.exists())

    def test_fx_uses_saved_close_by_default_and_refreshes_only_when_requested(self):
        api._fetch_fx_rate = self._orig_fetch_fx_rate
        api._save_historical_fx("USD", "CNY", api.date(2026, 5, 29), 7.18, "fmp")
        calls = []

        def fake_fetch(request, allowed_provider_ids=None):
            calls.append(request.as_of)
            return ProviderResult.success("fmp", 7.2, request.as_of, raw={"date": "2026-05-30"})

        api.registry.fetch = fake_fetch
        local = api._fetch_fx_rate("USD", "CNY", api.date(2026, 5, 30))
        refreshed = api._fetch_fx_rate("USD", "CNY", api.date(2026, 5, 30), refresh=True)

        self.assertEqual(local["rate"], 7.18)
        self.assertTrue(local["stale"])
        self.assertEqual(refreshed["rate"], 7.2)
        self.assertEqual(len(calls), 1)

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
