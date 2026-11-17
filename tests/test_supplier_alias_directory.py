import tempfile
import unittest
from pathlib import Path

from agent.team_store import Store


class SupplierAliasDirectoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "team.db")

    def test_pending_alias_includes_registered_batch_without_todos(self):
        self.store.upsert_batch_registry([
            {"batch_id": "ORDER1001", "supplier_code": "AC9"},
            {"batch_id": "ORDER1002", "supplier_code": "AC9"},
            {"batch_id": "UNASSIGNED-DEMO", "supplier_code": "SAMPLE"},
        ])
        directory = self.store.supplier_alias_directory()
        self.assertEqual(directory["missing"], [{
            "supplier_code": "AC9", "batch_id": "ORDER1002", "batch_ids": ["ORDER1002", "ORDER1001"]
        }])
        self.assertEqual(self.store.set_alias("ac9", "甲供应商"), "甲供应商")
        self.assertEqual(self.store.supplier_alias_directory()["missing"], [])
        self.assertEqual(self.store.set_alias("AC9", "乙供应商"), "甲供应商")
        self.assertEqual(self.store.get_alias("ac9")["supplier_name"], "甲供应商")

    def test_intake_name_and_old_task_with_custom_draft(self):
        self.store.save_batch_intake("ORDER2001", "NEW", "确认供应商", "tester")
        self.store.replace_todos([{"role": "data", "batch_id": "OLD1001", "title": "测试待办", "source": "fixture"}])
        todo, = self.store.todos_for("data", "open")
        self.store.set_template_draft(todo["id"], "OLD1001", "", "supplier_group", "已核实的问题", "tester")
        todo, = self.store.todos_for("data", "open")
        self.assertEqual(todo["note"], "已核实的问题")
        self.assertTrue(todo["template_custom"])
        self.store.set_todo_status(todo["id"], "done", "tester")
        self.assertEqual(len(self.store.todos_for(None, "done")), 1)
        directory = self.store.supplier_alias_directory()
        self.assertEqual(directory["aliases"][0]["supplier_name"], "确认供应商")
        self.assertEqual(directory["missing"][0]["supplier_code"], "OLD")
