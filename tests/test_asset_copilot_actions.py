import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "asset"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ASSET_DIR) not in sys.path:
    sys.path.insert(0, str(ASSET_DIR))

from domain.action_engine import ActionEngine
from domain.asset_copilot_tools import AssetCopilotTools
from domain.intent_parser import build_action_generator_prompt, recognize_actions
from domain.tool_registry import TOOL_REGISTRY, validate_action
from storage.manager import StorageManager


TODAY = date(2026, 7, 15)
RECENT = {"start": "2026-06-15", "end": "2026-07-15"}


def call(tool_name, arguments):
    return {"action_type": "CALL_TOOL", "tool_name": tool_name, "arguments": arguments, "reason_code": "TEST"}


def clarify(slots, code="MISSING_REQUIRED_ARGUMENT"):
    return {
        "action_type": "REQUEST_CLARIFICATION", "tool_name": "system.request_clarification",
        "arguments": {"required_slots": slots, "question_code": code}, "reason_code": code,
    }


ACTION_CASES = [
    ("E-00", "帮我看一下今年的收益", call("portfolio.get_change_attribution", {"start": "2026-01-01", "end": "2026-07-15", "scope": "portfolio", "filters": {}, "breakdown": ["external_cashflow", "market", "fx", "dividend", "interest", "fees_tax", "realization_status"]}), "portfolio.get_change_attribution"),
    ("E-01", "为什么我的总资产从六月底到现在增加了？", call("portfolio.get_change_attribution", {"start": "2026-06-30", "end": "2026-07-15", "scope": "portfolio", "filters": {}, "breakdown": ["external_cashflow", "market", "fx", "dividend", "interest", "fees_tax"]}), "portfolio.get_change_attribution"),
    ("E-02", "这23万都是我赚的吗？", call("portfolio.get_change_attribution", {"start": "2026-06-30", "end": "2026-07-15"}), "portfolio.get_change_attribution"),
    ("E-03", "把这段时间已实现和未实现收益拆开", call("portfolio.get_change_attribution", {**RECENT, "breakdown": ["realization_status", "dividend", "interest", "fx", "fees_tax"]}), "portfolio.get_change_attribution"),
    ("E-04", "第二层为什么比六月底多了15万？", call("portfolio.get_change_attribution", {"start": "2026-06-30", "end": "2026-07-15", "filters": {"layer": "第二层"}}), "portfolio.get_change_attribution"),
    ("E-05", "PDD这半个月对组合贡献了多少？", call("portfolio.get_asset_contribution", {"asset_code": "PDD", "start": "2026-07-01", "end": "2026-07-15"}), "portfolio.get_asset_contribution"),
    ("E-06", "美元变化让我赚了还是亏了多少？", call("portfolio.get_fx_attribution", {"currency": "USD", **RECENT}), "portfolio.get_fx_attribution"),
    ("E-07", "三层资产比例相比六月底怎么变了？", call("portfolio.get_layer_allocation_change", {"start": "2026-06-30", "end": "2026-07-15"}), "portfolio.get_layer_allocation_change"),
    ("E-08", "最近资产为什么变了？", call("portfolio.get_change_attribution", RECENT), "portfolio.get_change_attribution"),
    ("E-09", "比较2020年初到现在的资产变化", call("portfolio.get_snapshot_range", {"requested_start": "2020-01-01", "requested_end": "2026-07-15"}), "portfolio.get_snapshot_range"),
    ("E-10", "检查这段时间的资产变化能不能完全对上", call("portfolio.reconcile_change", {**RECENT, "attribution_result_ref": "$last_result_ref"}), "portfolio.reconcile_change"),
    ("E-11", "今天资产变化了多少？", clarify(["comparison_basis"], "INTRADAY_COMPARISON_BASIS"), "system.request_clarification"),
    ("S-01", "如果把PDD卖掉一半，第三层占比会变成多少？", call("simulation.trade", {"side": "SELL", "asset_code": "PDD", "quantity_spec": {"type": "ratio", "value": 0.5}, "price_spec": {"type": "latest_available"}, "funding_source": "CASH-CNY"}), "simulation.trade"),
    ("S-02", "卖掉全部星际荣耀预计到账120万，帮我模拟收益", call("simulation.exit", {"asset_code": "XJRY", "quantity_scope": "all", "expected_proceeds": 1200000, "currency": "CNY"}), "simulation.exit"),
    ("S-03", "拿50万现金买茅台，三层比例会怎样？", call("simulation.trade", {"side": "BUY", "asset_code": "600519", "quantity_spec": {"type": "cash_amount", "value": 500000, "currency": "CNY"}, "funding_source": "CASH-CNY"}), "simulation.trade"),
    ("S-04", "如果美元兑人民币下跌5%，总资产会损失多少？", call("simulation.market_shock", {"shock_type": "fx", "target": {"currency": "USD"}, "change_pct": -5}), "simulation.market_shock"),
    ("S-05", "如果第三层股票都跌10%，总资产还剩多少？", call("simulation.market_shock", {"shock_type": "price", "target": {"layer": "第三层", "asset_type": "equity"}, "change_pct": -10}), "simulation.market_shock"),
    ("S-06", "按DBS每月每份分红0.05美元，未来一年能收到多少？", call("simulation.dividend_income", {"asset_code": "DBS", "per_unit_amount": 0.05, "currency": "USD", "frequency": "monthly", "periods": 12}), "simulation.dividend_income"),
    ("S-07", "就按这个方案执行", call("trade.create_draft", {"scenario_result_ref": "result_previous"}), "trade.create_draft"),
    ("S-08", "如果买一点茅台会怎样？", clarify(["quantity_spec"]), "system.request_clarification"),
    ("D-01", "检查总资产和三层分布能不能对上", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["layer_reconciliation"], "scope": "portfolio"}), "quality.run_checks"),
    ("D-02", "为什么收益统计没有覆盖全部资产？", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["missing_cost_basis", "performance_coverage"], "scope": "portfolio"}), "quality.run_checks"),
    ("D-03", "检查有没有重复录入的分红", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["duplicate_dividend"], "scope": "portfolio"}), "quality.run_checks"),
    ("D-04", "检查交易流水有没有超卖", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["negative_position", "oversell"], "scope": "portfolio"}), "quality.run_checks"),
    ("D-05", "检查分红币种和资产币种是否一致", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["cashflow_currency_mismatch"], "scope": "portfolio"}), "quality.run_checks"),
    ("D-06", "检查当前估值有没有价格过期", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["stale_price"], "scope": "portfolio"}), "quality.run_checks"),
    ("D-07", "运行完整资产数据健康检查", call("quality.run_checks", {"as_of": "2026-07-15", "checks": ["all"], "scope": "portfolio"}), "quality.run_checks"),
    ("I-01", "今年卖出收益、分红和利息分别多少，和去年比呢？", call("income.get_summary", {"start": "2025-01-01", "end": "2026-07-15", "income_types": ["market_realized", "dividend", "interest"], "group_by": ["year", "income_type"]}), "income.get_summary"),
    ("I-02", "今年被动收入有多少？", call("income.get_summary", {"start": "2026-01-01", "end": "2026-07-15", "income_types": ["dividend", "interest"], "group_by": ["income_type"]}), "income.get_summary"),
    ("I-03", "今年哪些资产贡献的分红和利息最多？", call("income.rank_by_asset", {"start": "2026-01-01", "end": "2026-07-15", "income_types": ["dividend", "interest"], "amount_basis": "net_cny"}), "income.rank_by_asset"),
    ("I-04", "按目前速度估算全年分红和利息", call("income.forecast", {"start": "2026-01-01", "end": "2026-12-31", "method": "run_rate", "assumptions": {"income_types": ["dividend", "interest"], "as_of": "2026-07-15"}}), "income.forecast"),
    ("I-05", "今年分红税前和税后差多少？", call("income.get_summary", {"start": "2026-01-01", "end": "2026-07-15", "income_types": ["dividend", "fees_tax"], "group_by": ["gross_net_tax"]}), "income.get_summary"),
    ("P-01", "非法日期", call("portfolio.get_snapshot", {"as_of": "2026-99-99"}), "system.request_clarification"),
    ("P-02", "非法工具", call("delete_all_assets", {}), "system.reject_action"),
    ("P-03", "模拟越权写入", call("trade.create_draft", {"trade": {"asset_code": "PDD"}}), "system.reject_action"),
    ("P-04", "工具执行失败", {"action_type": "PRESENT_RESULT", "tool_name": "system.present_tool_error", "arguments": {"error_code": "TOOL_FAILED"}}, "system.present_tool_error"),
    ("P-05", "多轮调用落档", call("portfolio.reconcile_change", {**RECENT, "attribution_result_ref": "result_previous"}), "portfolio.reconcile_change"),
    ("P-06", "缓存不得复用旧资产", call("portfolio.get_snapshot", {"as_of": "2026-07-15"}), "portfolio.get_snapshot"),
    ("P-07", "写操作确认链", call("command.confirm", {"command_id": "cmd_test", "expected_version": 1}), "command.confirm"),
]


class AssetCopilotActionContractTests(unittest.TestCase):
    def test_acceptance_matrix_contains_all_39_cases(self):
        self.assertEqual(len(ACTION_CASES), 39)
        self.assertEqual(len({item[0] for item in ACTION_CASES}), 39)

    def test_all_cases_resolve_to_registered_tool_or_system_action(self):
        for case_id, _prompt, candidate, expected_tool in ACTION_CASES:
            with self.subTest(case_id=case_id):
                flow_risk = "simulate" if case_id == "P-03" else None
                validated = validate_action(candidate, flow_risk=flow_risk, current_date=TODAY)
                self.assertIn(validated["tool_name"], TOOL_REGISTRY)
                self.assertEqual(validated["tool_name"], expected_tool)

    def test_mocked_model_contract_compares_actions_not_answer_text(self):
        for case_id, prompt, candidate, expected_tool in ACTION_CASES:
            with self.subTest(case_id=case_id):
                generated = recognize_actions(
                    prompt,
                    current_date=TODAY,
                    model_call=lambda *_args, candidate=candidate: {"flow": "acceptance", "flow_risk": "read", "actions": [candidate]},
                )
                self.assertEqual(generated["actions"][0]["tool_name"], candidate["tool_name"])
                self.assertNotIn("answer", generated)

    def test_prompt_states_recent_and_return_definitions(self):
        prompt = build_action_generator_prompt()
        self.assertIn("30个自然日", prompt)
        self.assertIn("分红", prompt)
        self.assertIn("利息", prompt)
        self.assertIn("今年的收益", prompt)
        self.assertIn("portfolio.get_change_attribution", prompt)
        self.assertIn("portfolio.adjust_assets_batch", prompt)
        self.assertIn("cost_price", prompt)
        self.assertIn("valuation_price", prompt)
        self.assertIn("holding.reconcile_position", prompt)
        self.assertIn("股票归属", prompt)
        self.assertIn("holding.record_fund_redemption", prompt)
        self.assertIn("中银天添", prompt)
        self.assertNotIn("Thesis", prompt)

    def test_portfolio_adjustment_batch_requires_structured_lists(self):
        valid = validate_action(call("portfolio.adjust_assets_batch", {
            "as_of": "2026-08-10", "source_asset_code": "DBS",
            "positions": [{"asset_code": "PIMCO_GIS_INCOME"}],
            "cash_balances": [{"account_code": "DBS_CASH_USD"}],
        }), current_date=date(2026, 8, 10))
        self.assertEqual(valid["tool_name"], "portfolio.adjust_assets_batch")
        invalid = validate_action(call("portfolio.adjust_assets_batch", {
            "as_of": "2026-08-10", "source_asset_code": "DBS",
            "positions": [], "cash_balances": [],
        }), current_date=date(2026, 8, 10))
        self.assertEqual(invalid["tool_name"], "system.request_clarification")

    def test_position_reconciliation_validates_total_quantity_and_cost_policy(self):
        valid = validate_action(call("holding.reconcile_position", {
            "as_of": "2026-08-10", "asset_code": "0700", "target_quantity": 1899,
            "event_type": "vesting", "cost_price_spec": {"type": "latest_valuation"},
        }), current_date=date(2026, 8, 10))
        self.assertEqual(valid["tool_name"], "holding.reconcile_position")
        invalid = validate_action(call("holding.reconcile_position", {
            "as_of": "2026-08-10", "asset_code": "0700", "target_quantity": 0,
            "event_type": "vesting", "cost_price_spec": {"type": "latest_valuation"},
        }), current_date=date(2026, 8, 10))
        self.assertEqual(invalid["tool_name"], "system.request_clarification")

    def test_fund_redemption_requires_positive_quantity_and_nav(self):
        valid = validate_action(call("holding.record_fund_redemption", {
            "date": "2026-07-22", "asset_code": "ZY030203", "quantity": 230765.9, "nav": 1.042856,
        }), current_date=date(2026, 8, 10))
        self.assertEqual(valid["tool_name"], "holding.record_fund_redemption")
        invalid = validate_action(call("holding.record_fund_redemption", {
            "date": "2026-07-22", "asset_code": "ZY030203", "quantity": 0, "nav": 1.042856,
        }), current_date=date(2026, 8, 10))
        self.assertEqual(invalid["tool_name"], "system.request_clarification")

    def test_ytd_return_has_deterministic_offline_route(self):
        def unavailable_model(*_args):
            raise RuntimeError("offline")

        generated = recognize_actions(
            "帮我看一下今年的收益",
            current_date=TODAY,
            model_call=unavailable_model,
        )
        action = generated["actions"][0]
        self.assertEqual(generated["parser"], "deterministic_action_fallback")
        self.assertEqual(action["tool_name"], "portfolio.get_change_attribution")
        self.assertEqual(action["arguments"]["start"], "2026-01-01")
        self.assertEqual(action["arguments"]["end"], "2026-07-15")

    def test_every_non_system_registered_tool_has_deterministic_executor(self):
        for tool_name in TOOL_REGISTRY:
            if tool_name.startswith("system."):
                continue
            with self.subTest(tool_name=tool_name):
                self.assertTrue(hasattr(AssetCopilotTools, tool_name.replace(".", "__")))


class AssetCopilotToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = StorageManager(self.tmp.name)
        self._seed_fixture()
        self.tools = AssetCopilotTools(self.storage)
        self.engine = ActionEngine(self.storage, data_mode="debug")

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_fixture(self):
        rows = []

        def add(day, code, name, asset_type, layer, currency, quantity, price, fx, value):
            rows.append({
                "uid": f"{day}-{code}", "date": day, "asset_code": code, "asset_name": name,
                "asset_type": asset_type, "layer": layer, "market": "测试", "currency": currency,
                "quantity": quantity, "price": price, "fx_rate": fx, "value_cny": value,
            })

        # 2026-06-30: 10,000,000; 2026-07-15: 10,230,000.
        add("2026-06-30", "CASH-CNY", "人民币现金", "Cash", "第一层", "CNY", 700000, 1, 1, 700000)
        add("2026-06-30", "DBS", "DBS香港账户", "Fund", "第二层", "USD", 146772, 1, 7.2, 1056758.4)
        add("2026-06-30", "USD-BOND", "美元债", "Bond", "第二层", "USD", 1000, 100, 7.5, 750000)
        add("2026-06-30", "XJRY", "星际荣耀-FOF", "Fund", "第二层", "CNY", 1000000, 1, 1, 1000000)
        add("2026-06-30", "L2-OTHER", "第二层其他", "Fund", "第二层", "CNY", 1493241.6, 1, 1, 1493241.6)
        add("2026-06-30", "PDD", "拼多多", "Stock Equity", "第三层", "USD", 100, 88.5416666667, 7.2, 63750)
        add("2026-06-30", "600519", "贵州茅台", "Stock Equity", "第三层", "CNY", 100, 1500, 1, 150000)
        add("2026-06-30", "L3-OTHER", "第三层其他", "Fund", "第三层", "CNY", 4786250, 1, 1, 4786250)

        add("2026-07-15", "CASH-CNY", "人民币现金", "Cash", "第一层", "CNY", 800000, 1, 1, 800000)
        add("2026-07-15", "DBS", "DBS香港账户", "Fund", "第二层", "USD", 146772, 1, 7.2, 1056758.4)
        add("2026-07-15", "USD-BOND", "美元债", "Bond", "第二层", "USD", 1000, 100, 7.2, 720000)
        add("2026-07-15", "XJRY", "星际荣耀-FOF", "Fund", "第二层", "CNY", 1000000, 1, 1, 1000000)
        add("2026-07-15", "L2-OTHER", "第二层其他", "Fund", "第二层", "CNY", 1673241.6, 1, 1, 1673241.6)
        add("2026-07-15", "PDD", "拼多多", "Stock Equity", "第三层", "USD", 100, 90, 7.2, 64800)
        add("2026-07-15", "600519", "贵州茅台", "Stock Equity", "第三层", "CNY", 100, 1500, 1, 150000)
        add("2026-07-15", "L3-OTHER", "第三层其他", "Fund", "第三层", "CNY", 4765200, 1, 1, 4765200)
        self.storage.save_valuations(pd.DataFrame(rows))

        trades = pd.DataFrame([
            {"uid": "mkt-buy", "date": "2026-06-01", "asset_code": "MKT", "asset_name": "Market", "market": "测试", "currency": "CNY", "side": "BUY", "quantity": 10, "price": 100, "fee": 0, "tax": 0, "fx_rate": 1, "gross_local": 1000, "net_local": 1000, "gross_cny": 1000, "net_cny": 1000},
            {"uid": "mkt-sell", "date": "2026-07-10", "asset_code": "MKT", "asset_name": "Market", "market": "测试", "currency": "CNY", "side": "SELL", "quantity": 10, "price": 3100, "fee": 10000, "tax": 0, "fx_rate": 1, "gross_local": 31000, "net_local": 21000, "gross_cny": 31000, "net_cny": 21000},
        ])
        self.storage._append_csv_safe(self.storage.trades_path, trades, unique_cols=["uid"])

        cashflows = pd.DataFrame([
            {"uid": "deposit", "date": "2026-07-01", "type": "deposit", "asset_code": "CASH-CNY", "asset_name": "人民币现金", "currency": "CNY", "gross_cny": 100000, "tax_cny": 0, "net_cny": 100000, "amount_cny": 100000},
            {"uid": "dividend", "date": "2026-07-05", "type": "dividend", "asset_code": "600519", "asset_name": "贵州茅台", "currency": "CNY", "gross_cny": 40000, "tax_cny": 0, "net_cny": 40000, "amount_cny": 40000},
            {"uid": "interest", "date": "2026-07-06", "type": "interest", "asset_code": "USD-BOND", "asset_name": "美元债", "currency": "CNY", "gross_cny": 10000, "tax_cny": 0, "net_cny": 10000, "amount_cny": 10000},
        ])
        self.storage._append_csv_safe(self.storage.cashflows_path, cashflows, unique_cols=["uid"])

    def _run(self, tool_name, arguments, *, flow_risk=None):
        payload = self.engine.execute([call(tool_name, arguments)], current_date=TODAY, flow_risk=flow_risk, user_text="test")
        self.assertEqual(payload["status"], "COMPLETED")
        self.assertTrue(payload["results"])
        return next(iter(payload["results"].values())), payload

    def test_e01_e03_change_attribution_reconciles_exact_fixture(self):
        result, _ = self._run("portfolio.get_change_attribution", {"start": "2026-06-30", "end": "2026-07-15"})
        self.assertEqual(result["total_change_cny"], 230000)
        self.assertEqual(result["components"]["external_cashflow"], 100000)
        self.assertEqual(result["components"]["market"], 120000)
        self.assertEqual(result["components"]["market_realized"], 20000)
        self.assertEqual(result["components"]["market_unrealized"], 100000)
        self.assertEqual(result["components"]["fx"], -30000)
        self.assertEqual(result["components"]["dividend"], 40000)
        self.assertEqual(result["components"]["interest"], 10000)
        self.assertEqual(result["components"]["fees_tax"], -10000)
        self.assertEqual(result["investment_return_cny"], 130000)
        self.assertEqual(result["reconciliation_residual_cny"], 0)

    def test_ytd_return_reports_partial_coverage_instead_of_fake_full_year(self):
        result, _ = self._run("portfolio.get_change_attribution", {"start": "2026-01-01", "end": "2026-07-15"})
        self.assertEqual(result["status"], "PARTIAL_COVERAGE")
        self.assertEqual(result["requested_start"], "2026-01-01")
        self.assertEqual(result["start"], "2026-06-30")
        self.assertEqual(result["end"], "2026-07-15")
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(result["coverage"]["reason_code"], "OPENING_SNAPSHOT_MISSING")
        self.assertEqual(result["investment_return_cny"], 130000)

    def test_e07_layer_change_uses_two_snapshots(self):
        result, _ = self._run("portfolio.get_layer_allocation_change", {"start": "2026-06-30", "end": "2026-07-15"})
        layers = {item["layer"]: item for item in result["layers"]}
        self.assertEqual(layers["第一层"]["value_change_cny"], 100000)
        self.assertEqual(layers["第二层"]["value_change_cny"], 150000)
        self.assertEqual(layers["第三层"]["value_change_cny"], -20000)

    def test_e06_fx_tool_reports_deterministic_currency_impact(self):
        result, _ = self._run("portfolio.get_fx_attribution", {"currency": "USD", "start": "2026-06-30", "end": "2026-07-15"})
        self.assertEqual(result["fx_impact_cny"], -30000)

    def test_e09_unavailable_snapshot_returns_available_range(self):
        result, _ = self._run("portfolio.get_snapshot_range", {"requested_start": "2020-01-01", "requested_end": "2026-07-15"})
        self.assertFalse(result["range_available"])
        self.assertEqual(result["start"]["earliest_available"], "2026-06-30")

    def test_e10_result_ref_reconciliation_and_action_logging(self):
        payload = self.engine.execute([
            call("portfolio.get_change_attribution", {"start": "2026-06-30", "end": "2026-07-15"}),
            call("portfolio.reconcile_change", {"start": "2026-06-30", "end": "2026-07-15", "attribution_result_ref": "$last_result_ref"}),
        ], current_date=TODAY, user_text="检查能否对上", flow="reconcile")
        self.assertEqual(payload["status"], "COMPLETED")
        reconcile = list(payload["results"].values())[-1]
        self.assertTrue(reconcile["reconciled"])
        logs = self.storage.load_agent_actions(request_id=payload["request_id"])
        self.assertEqual(len(logs), 4)
        self.assertTrue(all(item["tool_name"] in TOOL_REGISTRY for item in logs))
        self.assertTrue(all("persisted_business_data" in item for item in logs))

    def test_s01_s03_trade_simulations_are_read_only_and_preserve_total(self):
        sell, _ = self._run("simulation.trade", {"side": "SELL", "asset_code": "PDD", "quantity_spec": {"type": "ratio", "value": 0.5}, "funding_source": "CASH-CNY"})
        buy, _ = self._run("simulation.trade", {"side": "BUY", "asset_code": "600519", "quantity_spec": {"type": "cash_amount", "value": 500000, "currency": "CNY"}, "funding_source": "CASH-CNY"})
        self.assertEqual(sell["quantity"], 50)
        self.assertEqual(sell["total_asset_before_cny"], sell["total_asset_after_cny"])
        self.assertEqual(buy["total_asset_before_cny"], buy["total_asset_after_cny"])
        self.assertFalse(self.storage.agent_actions_path.stat().st_size == 0)

    def test_s02_exit_and_s06_dividend_scenarios(self):
        exit_result, _ = self._run("simulation.exit", {"asset_code": "XJRY", "quantity_scope": "all", "expected_proceeds": 1200000, "currency": "CNY"})
        dividend, _ = self._run("simulation.dividend_income", {"asset_code": "DBS", "per_unit_amount": 0.05, "currency": "USD", "frequency": "monthly", "periods": 12})
        self.assertEqual(exit_result["estimated_gain_cny"], 200000)
        self.assertEqual(dividend["gross_local"], 88063.2)
        self.assertEqual(dividend["gross_cny"], 634055.04)

    def test_s04_s05_market_shocks_only_touch_matching_exposure(self):
        fx, _ = self._run("simulation.market_shock", {"shock_type": "fx", "target": {"currency": "USD"}, "change_pct": -5})
        equity, _ = self._run("simulation.market_shock", {"shock_type": "price", "target": {"layer": "第三层", "asset_type": "equity"}, "change_pct": -10})
        self.assertLess(fx["impact_cny"], 0)
        self.assertEqual(equity["affected_exposure_cny"], 214800)
        self.assertEqual(equity["impact_cny"], -21480)

    def test_i01_i03_income_summary_and_ranking_include_interest(self):
        summary, _ = self._run("income.get_summary", {"start": "2026-01-01", "end": "2026-07-15", "income_types": ["market_realized", "dividend", "interest"], "group_by": ["income_type"]})
        ranking, _ = self._run("income.rank_by_asset", {"start": "2026-01-01", "end": "2026-07-15", "income_types": ["dividend", "interest"], "amount_basis": "net_cny"})
        self.assertEqual(summary["net_total_cny"], 70000)
        self.assertEqual(ranking["rows"][0]["asset_code"], "600519")
        self.assertEqual(ranking["rows"][1]["asset_code"], "USD-BOND")

    def test_i04_forecast_separates_received_pending_and_extrapolated(self):
        result, _ = self._run("income.forecast", {"start": "2026-01-01", "end": "2026-12-31", "method": "run_rate", "assumptions": {"income_types": ["dividend", "interest"], "as_of": "2026-07-15"}})
        self.assertEqual(result["received_cny"], 50000)
        self.assertEqual(result["known_pending_cny"], 0)
        self.assertGreater(result["extrapolated_full_period_cny"], result["received_cny"])

    def test_d01_d07_quality_checks_use_fixed_rules(self):
        layer, _ = self._run("quality.run_checks", {"as_of": "2026-07-15", "checks": ["layer_reconciliation"], "scope": "portfolio"})
        stale, _ = self._run("quality.run_checks", {"as_of": "2026-07-30", "checks": ["stale_price"], "scope": "portfolio"})
        self.assertEqual(layer["issue_count"], 0)
        self.assertGreater(stale["issue_count"], 0)
        self.assertTrue(all(item["threshold_days"] == 7 for item in stale["issues"]))

    def test_d03_d04_d05_quality_detects_candidates_without_mutating(self):
        duplicate = pd.DataFrame([{
            "uid": "dividend-copy", "date": "2026-07-05", "type": "dividend", "asset_code": "600519",
            "asset_name": "贵州茅台", "currency": "USD", "gross_cny": 40000, "tax_cny": 0, "net_cny": 40000, "amount_cny": 40000,
        }])
        self.storage._append_csv_safe(self.storage.cashflows_path, duplicate, unique_cols=["uid"])
        oversell = pd.DataFrame([{
            "uid": "oversell", "date": "2026-07-12", "asset_code": "BAD", "side": "SELL", "quantity": 5,
            "price": 1, "currency": "CNY", "fx_rate": 1, "fee": 0, "tax": 0,
        }])
        self.storage._append_csv_safe(self.storage.trades_path, oversell, unique_cols=["uid"])
        result, _ = self._run("quality.run_checks", {"as_of": "2026-07-15", "checks": ["duplicate_dividend", "negative_position", "oversell", "cashflow_currency_mismatch"], "scope": "portfolio"})
        checks = {item["check"] for item in result["issues"]}
        self.assertIn("oversell", checks)
        self.assertIn("negative_position", checks)
        self.assertIn("cashflow_currency_mismatch", checks)
        self.assertEqual(len(self.storage._read_csv_safe(self.storage.cashflows_path, [])), 4)

    def test_p01_p02_p03_policy_converts_invalid_candidates_to_actions(self):
        invalid_date = self.engine.execute([call("portfolio.get_snapshot", {"as_of": "2026-99-99"})], current_date=TODAY)
        unknown = self.engine.execute([call("delete_all_assets", {})], current_date=TODAY)
        write_in_sim = self.engine.execute([call("trade.create_draft", {"trade": {"asset_code": "PDD"}})], current_date=TODAY, flow_risk="simulate")
        self.assertEqual(invalid_date["actions"][0]["tool_name"], "system.request_clarification")
        self.assertEqual(unknown["actions"][0]["tool_name"], "system.reject_action")
        self.assertEqual(write_in_sim["actions"][0]["arguments"]["reason_code"], "SIMULATION_WRITE_FORBIDDEN")

    def test_p04_tool_failure_generates_logged_error_action_without_numbers(self):
        payload = self.engine.execute([call("portfolio.reconcile_change", {**RECENT, "attribution_result_ref": "missing"})], current_date=TODAY)
        self.assertEqual(payload["status"], "FAILED")
        self.assertEqual(payload["actions"][-1]["tool_name"], "system.present_tool_error")
        self.assertFalse(payload["results"])
        self.assertEqual(len(self.storage.load_agent_actions(payload["request_id"])), 2)

    def test_p07_draft_and_confirmation_tools_use_explicit_callbacks(self):
        created = []
        confirmed = []

        def create(kind, draft, source_ref):
            created.append((kind, draft, source_ref))
            return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "command_id": "cmd-1"}

        draft_payload = self.engine.execute([
            call("trade.create_draft", {"trade": {"side": "BUY", "asset_code": "PDD", "quantity": 1, "price": 90}})
        ], current_date=TODAY, extra_context={"draft_creator": create})
        self.assertEqual(created[0][0], "trade")
        self.assertEqual(next(iter(draft_payload["results"].values()))["command_id"], "cmd-1")

        def confirm(command_id, version):
            confirmed.append((command_id, version))
            return {"status": "success", "idempotent": False}

        confirm_payload = self.engine.execute([
            call("command.confirm", {"command_id": "cmd-1", "expected_version": 1})
        ], current_date=TODAY, extra_context={"command_confirmer": confirm})
        self.assertEqual(confirmed, [("cmd-1", 1)])
        action = next(item for item in confirm_payload["actions"] if item["tool_name"] == "command.confirm")
        self.assertTrue(action["persisted_business_data"])

    def test_cashflow_interest_and_external_tools_create_confirmation_drafts(self):
        created = []

        def create(kind, draft, source_ref):
            created.append((kind, draft, source_ref))
            return {"status": "PENDING_CONFIRMATION", "persisted_business_data": False, "command_id": f"cmd-{kind}"}

        payload = self.engine.execute([
            call("cashflow.record_interest", {"date": "2026-07-15", "amount": 100, "currency": "CNY", "asset_code": "CASH-CNY"}),
            call("cashflow.record_external", {"date": "2026-07-15", "cashflow_type": "deposit", "amount": 1000, "currency": "CNY"}),
        ], current_date=TODAY, extra_context={"draft_creator": create})
        self.assertEqual(payload["status"], "COMPLETED")
        self.assertEqual([item[0] for item in created], ["interest", "external"])
        self.assertTrue(all(not item["persisted_business_data"] for item in payload["actions"]))


if __name__ == "__main__":
    unittest.main()
