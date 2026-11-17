import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from agent.team_app import TeamHandler
from agent.team_store import Store


class ZeroStockHTTPTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "team.db")

        class Handler(TeamHandler):
            def log_message(self, *args):
                pass

        Handler.store = store
        self.store = store
        self.tokens = {}
        for role in ("operations", "data"):
            user = "demo-" + role
            store.register(user, "example-password", user, role)
            person = next(p for p in store.pending_users() if p["username"] == user)
            store.set_user_status(person["id"], "active", "demo")
            self.tokens[role] = store.login(user, "example-password")["token"]
        store.register_zero_stock("SAMPLE", ["SKU-0"])
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, method, path, role=None, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        headers = {"Content-Type": "application/json"}
        if role:
            headers["Cookie"] = "team_token=" + self.tokens[role]
        try:
            conn.request(method, path, json.dumps(data) if data is not None else None, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_no_plan_and_permissions(self):
        api = "/api/operations/zero-stock"
        decision = {"batch_id": "SAMPLE", "decision": "no_plan", "note": "synthetic confirmation",
                    "expected_skus": ["SKU-0"]}
        self.assertEqual(401, self.request("GET", api)[0])
        self.assertEqual(403, self.request("POST", api, "data", decision)[0])
        self.assertEqual("pending", self.request("GET", api, "data")[1]["items"][0]["decision"])
        self.assertEqual(409, self.request("GET", "/api/kdocs/write/apply?batch_id=SAMPLE", "data")[0])
        self.assertEqual(404, self.request("POST", api, "operations", dict(decision, batch_id="unknown"))[0])
        self.assertEqual(200, self.request("POST", api, "operations", decision)[0])
        self.assertEqual(200, self.request("POST", api, "operations", decision)[0])
        current = self.request("GET", api + "?batch_id=SAMPLE", "data")[1]["item"]
        self.assertEqual(("no_plan", "demo-operations", decision["note"]),
                         (current["decision"], current["decided_by"], current["note"]))
        self.assertEqual(["SKU-0"], current["history"][0]["skus"])
        self.assertEqual(1, len(current["history"]))
        self.assertEqual(409, self.request("POST", api, "operations", dict(decision, decision="has_plan"))[0])
        self.assertEqual(409, self.request("POST", "/api/operations/decision", "operations",
                                          {"batch_id": "SAMPLE", "decision": "continue"})[0])
        self.assertEqual(409, self.request("POST", "/api/batch/complete", "data", {"batch_id": "SAMPLE"})[0])

    def test_planned_restock_releases_batch(self):
        self.assertEqual(200, self.request("POST", "/api/operations/zero-stock", "operations",
                                          {"batch_id": "SAMPLE", "decision": "has_plan",
                                           "expected_skus": ["SKU-0"]})[0])
        self.assertFalse(self.store.zero_stock_blocked("SAMPLE"))
        self.store.register_zero_stock("SAMPLE", ["SKU-0", "LATER-0"])
        current = self.request("GET", "/api/operations/zero-stock?batch_id=SAMPLE", "data")[1]["item"]
        self.assertEqual("pending", current["decision"])
        self.assertEqual("has_plan", current["history"][0]["decision"])

    def test_changed_skus_require_new_confirmation(self):
        self.store.register_zero_stock("SAMPLE", ["SKU-0", "SKU-1"])
        self.assertEqual(409, self.request("POST", "/api/operations/zero-stock", "operations",
                                          {"batch_id": "SAMPLE", "decision": "has_plan",
                                           "expected_skus": ["SKU-0"]})[0])
        self.assertTrue(self.store.zero_stock_blocked("SAMPLE"))
