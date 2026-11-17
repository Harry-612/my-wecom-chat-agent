from __future__ import annotations

import unittest

from agent.sop_rules import (
    arkswift_price,
    check_dimensions,
    check_sku,
    check_stock,
    check_weight,
    doba_price,
    giga_eu_price,
)


class PricingFormulaTests(unittest.TestCase):
    def test_giga_eu_formula(self) -> None:
        result = giga_eu_price(100, 20)
        # total=120; surcharge=0.132; ddp=120+(120.132*0.003)+0.132 = 120.492396
        # The public result is rounded to cents.
        self.assertAlmostEqual(result["ddp"], 120.49, places=2)
        self.assertEqual(result["status"], "calculated")

    def test_arkswift_fee_cap(self) -> None:
        result = arkswift_price(100, 20, fee_rate=0.20, vat_rate=0.21)
        self.assertAlmostEqual(result["ddp"], 125.4, places=2)
        self.assertEqual(result["fee_rate"], 0.045)

    def test_doba_low_stock_zeroed(self) -> None:
        result = doba_price(10, 15, stock=9, prepaid_label=True)
        self.assertEqual(result["pickup"], 0)
        self.assertEqual(result["dropship"], 0)
        self.assertTrue(result["stock_zeroed"])

    def test_doba_pickup_requires_prepaid_label(self) -> None:
        result = doba_price(10, 15, stock=50, prepaid_label=False)
        self.assertFalse(result["pickup_allowed"])


class CheckTests(unittest.TestCase):
    def test_sku_chinese(self) -> None:
        self.assertEqual(check_sku("SKU-DEMO-1001-A")["status"], "pass")
        self.assertEqual(check_sku("水泵-01")["status"], "fail")

    def test_weight_conflict(self) -> None:
        self.assertEqual(check_weight("7kg", "5.8kg")["status"], "fail")
        self.assertEqual(check_weight("5.8kg", "7.0kg")["status"], "pass")

    def test_dimensions_package_smaller(self) -> None:
        self.assertEqual(check_dimensions("60*40*30cm", "50*40*30cm")["status"], "fail")
        self.assertEqual(check_dimensions("60*40*30cm", "65*45*35cm")["status"], "pass")

    def test_stock_thresholds(self) -> None:
        pending = check_stock(0, replenishment_plan="预计月底补货 200 件")
        self.assertEqual((pending["status"], pending["ask_role"]), ("review", "operations"))
        self.assertEqual(check_stock(0, zero_stock_decision="no_plan")["status"], "exclude")
        self.assertEqual(check_stock(0, zero_stock_decision="has_plan")["status"], "pass")
        self.assertEqual(check_stock(30)["status"], "review")
        self.assertEqual(check_stock(100)["status"], "pass")
        self.assertEqual(check_stock(30, category="梯子", replenishment_plan="")["status"], "exclude")

    def test_stock_stale(self) -> None:
        self.assertEqual(check_stock(100, stock_as_of="2026-10-01T00:00:00+08:00")["status"], "fail")


if __name__ == "__main__":
    unittest.main()
