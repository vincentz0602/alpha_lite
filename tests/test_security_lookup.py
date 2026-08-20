from datetime import date
import unittest

from asset.domain.security_lookup import resolve_security_clarification, search_security


class SecurityLookupTests(unittest.TestCase):
    def test_bundled_security_master_resolves_xiangjiang(self):
        result = search_security("香江控股")

        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["selected"]["asset_code"], "600162")
        self.assertEqual(result["selected"]["market"], "A股")

    def test_missing_code_is_replaced_with_confirmable_trade_draft(self):
        model_payload = {
            "flow": "record_trade",
            "flow_risk": "none",
            "actions": [{
                "action_type": "REQUEST_CLARIFICATION",
                "tool_name": "system.request_clarification",
                "arguments": {"required_slots": ["asset_code"], "question_code": "MISSING_ASSET_CODE"},
                "reason_code": "MISSING_ASSET_CODE",
            }],
            "decision_trace": {},
        }

        result = resolve_security_clarification(
            "记录一笔2026年6月10号买入香江控股27600股，价格3.61元，手续费0",
            model_payload,
            current_date=date(2026, 8, 13),
        )

        self.assertEqual(result["flow"], "record_trade")
        self.assertEqual(result["flow_risk"], "write_draft")
        action = result["actions"][0]
        self.assertEqual(action["tool_name"], "trade.create_draft")
        self.assertEqual(action["arguments"]["trade"]["asset_code"], "600162")
        self.assertEqual(action["arguments"]["trade"]["trade_date"], "2026-06-10")
        self.assertEqual(action["arguments"]["trade"]["quantity"], 27600)
        self.assertEqual(action["arguments"]["trade"]["price"], 3.61)
        self.assertEqual(action["arguments"]["trade"]["fee"], 0)

    def test_company_name_misplaced_in_asset_code_also_triggers_lookup(self):
        payload = {
            "flow": "record_trade",
            "flow_risk": "write_draft",
            "actions": [{
                "action_type": "CALL_TOOL",
                "tool_name": "trade.create_draft",
                "arguments": {"trade": {
                    "date": "2026-06-10", "side": "buy", "asset_code": "香江控股",
                    "quantity": 27600, "price": 3.61, "fee": 0,
                }},
            }],
        }

        result = resolve_security_clarification(
            "记录一笔2026年6月10号买入香江控股27600股，价格3.61元，手续费0", payload
        )

        trade = result["actions"][0]["arguments"]["trade"]
        self.assertEqual(trade["asset_code"], "600162")
        self.assertEqual(trade["asset_name"], "香江控股")

    def test_lookup_miss_returns_second_clarification(self):
        payload = {
            "actions": [{
                "action_type": "REQUEST_CLARIFICATION",
                "tool_name": "system.request_clarification",
                "arguments": {"required_slots": ["asset_code"], "question_code": "MISSING_ASSET_CODE"},
            }]
        }
        lookup = lambda _mention: {
            "status": "unresolved", "selected": None, "candidates": [],
            "searched_markets": ["A股", "港股", "美股"], "errors": {},
        }

        result = resolve_security_clarification(
            "买入不存在公司100股，价格1元", payload, lookup=lookup
        )

        action = result["actions"][0]
        self.assertEqual(action["action_type"], "REQUEST_CLARIFICATION")
        self.assertEqual(action["arguments"]["question_code"], "SECURITY_LOOKUP_NOT_FOUND")

    def test_sell_all_keeps_all_quantity_for_portfolio_resolution(self):
        payload = {
            "actions": [{
                "action_type": "CALL_TOOL", "tool_name": "simulation.exit",
                "arguments": {
                    "asset_code": "香江控股", "quantity_scope": "all",
                    "expected_proceeds": 4.690, "currency": "CNY",
                },
            }]
        }

        result = resolve_security_clarification(
            "我今天卖出了所有的香江控股，卖出价4.690元。钱现在存放在股票账户中。分析一下操作",
            payload,
            current_date=date(2026, 8, 13),
        )

        trade = result["actions"][0]["arguments"]["trade"]
        self.assertEqual(trade["asset_code"], "600162")
        self.assertEqual(trade["side"], "SELL")
        self.assertEqual(trade["quantity"], "ALL")
        self.assertEqual(trade["price"], 4.690)
        self.assertEqual(trade["settlement_account"], "BROKER_CASH_CNY")
        self.assertEqual(result["flow"], "record_trade")
        self.assertEqual(result["flow_risk"], "write_draft")


if __name__ == "__main__":
    unittest.main()
