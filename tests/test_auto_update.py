from __future__ import annotations

import unittest

from agent.auto_update import apply_changes


class _FakeClient:
    def __init__(self, content: str):
        self._content = content

    def chat(self, messages, **kwargs):
        return {"choices": [{"message": {"content": self._content}}]}


class AutoUpdateTests(unittest.TestCase):
    def test_numeric_change_is_applied(self) -> None:
        skus = [{"sku": "PT-1", "fields": {"stock": "50"}}]
        changes = [{
            "change_id": "CHG-001", "sku": "PT-1", "field": "库存/补货",
            "old_value": "50", "new_value": "120",
            "evidence": [{"msgid": "m1"}], "detected_at": "2026-10-22T10:00:00",
        }]
        client = _FakeClient('[{"change_id":"CHG-001","field":"stock","value":"120"}]')
        applied = apply_changes(skus, changes, client, batch_id="B1")
        self.assertEqual(len(applied), 1)
        self.assertEqual(skus[0]["fields"]["stock"], "120")
        self.assertEqual(changes[0]["status"], "auto_applied")
        trail = skus[0]["fields"]["_auto_updates"][0]
        self.assertEqual(trail["old"], "50")
        self.assertEqual(trail["new"], "120")
        self.assertEqual(trail["message_id"], "m1")

    def test_unknown_field_is_ignored(self) -> None:
        skus = [{"sku": "PT-1", "fields": {"stock": "50"}}]
        changes = [{"change_id": "CHG-001", "sku": "PT-1", "field": "库存", "old_value": "50", "new_value": "120"}]
        client = _FakeClient('[{"change_id":"CHG-001","field":"not_a_field","value":"120"}]')
        self.assertEqual(apply_changes(skus, changes, client), [])
        self.assertEqual(skus[0]["fields"]["stock"], "50")

    def test_same_value_is_not_recorded(self) -> None:
        skus = [{"sku": "PT-1", "fields": {"stock": "120"}}]
        changes = [{"change_id": "CHG-001", "sku": "PT-1", "field": "库存", "old_value": "50", "new_value": "120"}]
        client = _FakeClient('[{"change_id":"CHG-001","field":"stock","value":"120"}]')
        self.assertEqual(apply_changes(skus, changes, client), [])

    def test_malformed_model_output_is_safe(self) -> None:
        skus = [{"sku": "PT-1", "fields": {"stock": "50"}}]
        changes = [{"change_id": "CHG-001", "sku": "PT-1", "field": "库存", "old_value": "50", "new_value": "120"}]
        self.assertEqual(apply_changes(skus, changes, _FakeClient("抱歉我无法处理")), [])


if __name__ == "__main__":
    unittest.main()
