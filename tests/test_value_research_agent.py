import unittest
from datetime import date
from unittest.mock import patch

from agents.app import api as agent_api
from agents.domain.agents.base import AgentContext
from agents.domain.agents.value_research import run
from agents.domain.skills import evaluate_value_research_skills


class ValueResearchSkillTests(unittest.TestCase):
    def setUp(self):
        self.metrics = [{
            "return_on_equity": 0.20,
            "return_on_invested_capital": 0.16,
            "operating_margin": 0.22,
            "price_to_earnings_ratio": 16.0,
            "price_to_book_ratio": 2.0,
        }]
        self.lines = [
            self._line(130, 24, 28, 22, 360, 60, 180, 90, 100),
            self._line(120, 22, 24, 20, 350, 65, 170, 90, 101),
            self._line(110, 20, 21, 18, 340, 70, 160, 90, 102),
        ]
        self.snapshot = {
            "ticker": "TEST",
            "end_date": "2026-07-10",
            "metrics": self.metrics[0],
            "line_items": self.lines[0],
            "market_cap": 230.0,
            "company_facts": {
                "name": "Test Corp",
                "description": "Provides mission-critical software sold through recurring subscriptions.",
                "industry": "Software",
                "sector": "Technology",
            },
            "sources": {"financial_metrics": "fixture", "line_items": "fixture"},
        }

    @staticmethod
    def _line(revenue, net_income, operating_cash_flow, free_cash_flow, assets, debt, current_assets, current_liabilities, shares):
        return {
            "revenue": revenue,
            "net_income": net_income,
            "operating_cash_flow": operating_cash_flow,
            "free_cash_flow": free_cash_flow,
            "total_assets": assets,
            "total_debt": debt,
            "current_assets": current_assets,
            "current_liabilities": current_liabilities,
            "outstanding_shares": shares,
            "gross_margin": 0.50,
            "operating_margin": 0.22,
            "cash_and_equivalents": 40,
        }

    def test_pipeline_produces_seven_auditable_skills(self):
        result = evaluate_value_research_skills(self.snapshot, self.metrics, self.lines)

        self.assertEqual(set(result), {
            "business_model",
            "operating_trends",
            "financial_strength",
            "capital_efficiency",
            "intrinsic_value",
            "counter_thesis",
            "result_validation",
        })
        self.assertGreater(result["financial_strength"]["available_points"], 5)
        self.assertEqual(result["business_model"]["status"], "grounded")
        self.assertIn("revenue", result["operating_trends"]["cagr"])
        self.assertEqual(len(result["intrinsic_value"]["scenarios"]), 3)
        self.assertIn("confidence_cap", result["result_validation"])

    @patch("agents.domain.agents.value_research._deepseek_synthesis")
    def test_agent_applies_deepseek_and_validation_cap(self, synthesize):
        synthesize.return_value = {
            "signal": "bullish",
            "confidence": 99,
            "company_quality": "strong",
            "valuation_status": "attractive",
            "bull_case": "资本回报和现金流均有支撑。",
            "bear_case": "估值对长期增长假设仍然敏感。",
            "reasoning": "在数据覆盖约束下偏积极。",
            "next_evidence": ["验证管理层资本配置"],
        }
        ctx = AgentContext(
            symbol="TEST",
            end_date=date(2026, 7, 10),
            user_question="这家公司靠什么赚钱，增长能持续吗？",
            snapshot=self.snapshot,
            fetch_financial_metrics=lambda *args: {"rows": self.metrics},
            fetch_line_items=lambda *args: {"rows": self.lines},
        )

        report = run(ctx)

        self.assertEqual(report["agent_id"], "value_research")
        self.assertEqual(report["signal"], "bullish")
        self.assertLessEqual(report["confidence"], report["data_points"]["validation"]["confidence_cap"])
        self.assertEqual(report["data_points"]["model"], "deepseek-chat")
        self.assertIn("bear_case", report["data_points"])
        self.assertEqual(report["question_context"], "这家公司靠什么赚钱，增长能持续吗？")
        self.assertEqual(synthesize.call_args.kwargs["user_question"], "这家公司靠什么赚钱，增长能持续吗？")

    def test_skills_endpoint_lists_sources(self):
        response = agent_api.get_agent_skills()

        self.assertEqual(response["status"], "success")
        self.assertEqual(len(response["data"]), 7)
        self.assertEqual(response["data"][0]["id"], "business_model")
        self.assertIn("source", response["data"][0])


if __name__ == "__main__":
    unittest.main()
