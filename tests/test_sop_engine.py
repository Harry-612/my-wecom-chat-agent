from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent.sop_engine import calculate_price
from agent.sop_extract import parse_excel_file


class PriceDispatchTests(unittest.TestCase):
    def test_arkswift(self) -> None:
        result = calculate_price(
            {"platform": "ArkSwift", "region": "DE"},
            {"unit_price": 100, "freight": 20, "stock": 50},
        )
        self.assertEqual(result["status"], "calculated")
        self.assertAlmostEqual(result["ddp"], 125.4, places=2)
        self.assertAlmostEqual(result["vat_rate"], 0.19)

    def test_giga_eu(self) -> None:
        result = calculate_price(
            {"platform": "欧洲大建", "region": "EU"},
            {"unit_price": 100, "freight": 20, "stock": 50},
        )
        self.assertEqual(result["status"], "calculated")
        self.assertAlmostEqual(result["ddp"], 120.49, places=2)

    def test_doba_low_stock(self) -> None:
        result = calculate_price(
            {"platform": "Doba", "region": "US"},
            {"pickup_ddp_price": 10, "dropship_price": 15, "stock": 9},
        )
        self.assertEqual(result["status"], "calculated")
        self.assertEqual(result["pickup"], 0)
        self.assertEqual(result["dropship"], 0)

    def test_platform_unknown(self) -> None:
        result = calculate_price({"platform": "", "region": ""}, {})
        self.assertEqual(result["status"], "missing")


class ExcelParserTests(unittest.TestCase):
    def test_extracts_sku_and_fields(self) -> None:
        import openpyxl

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "supplier.xlsx"
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.append(["产品型号", "库存", "产品尺寸", "包装尺寸", "净重", "毛重", "DDP", "一件代发"])
            sheet.append(["SKU-DEMO-1001-A", 120, "60*40*30cm", "65*45*35cm", "5.8kg", "7kg", 100, 120])
            workbook.save(path)
            result = parse_excel_file(path)
            self.assertIsNone(result["error"])
            self.assertEqual(len(result["rows"]), 1)
            row = result["rows"][0]
            self.assertEqual(row["sku"], "SKU-DEMO-1001-A")
            self.assertEqual(row["stock"], 120)
            self.assertEqual(row["net_weight"], "5.8kg")


if __name__ == "__main__":
    unittest.main()
