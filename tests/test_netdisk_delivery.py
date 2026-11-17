import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.netdisk_delivery import Delivery, DeliveryError
from agent.team_store import Store


class MountedDeliveryTests(unittest.TestCase):
    """Exercise a disposable filesystem only. No SMB login or production data."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.mount = base / "test-volume"
        home = base / "state"
        for directory in (self.mount, home/"data", home/"media", home/"reports", home/"config"):
            directory.mkdir(parents=True)
        self.settings = SimpleNamespace(data_home=home,media_dir=home/"media",reports_dir=home/"reports")
        self.store = Store(home/"data"/"team.db")
        self.source = home/"media"/"S1.txt"
        self.source.write_bytes(b"synthetic attachment")
        self.target = self.mount/"AI"/"AI整理"/"demo"/"S"/"SKU1"/"SKU1.txt"
        self.item = dict(batch_id="B1",sku="SKU1",category="demo",supplier_code="S",
                         source=str(self.source),target_name="SKU1.txt")
        self.report()
        self.env = patch.dict(os.environ, {"NETDISK_WRITE_ENABLED":"1","NETDISK_MOUNT":str(self.mount),
                                           "NETDISK_DESTINATION_ID":"test-only"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.delivery = Delivery(self.settings,self.store)

    def report(self):
        payload = {"netdisk":{"manifest":[self.item]}}
        (self.settings.reports_dir/"sop_run.json").write_text(json.dumps(payload),encoding="utf-8")

    def deliver(self):
        plan = self.delivery.preview("B1")
        receipt = self.delivery.confirm("B1",plan["plan_id"],True,"test")
        for _ in range(250):
            if receipt["status"] != "running":
                return receipt
            time.sleep(.02)
            receipt = self.delivery.latest("B1")
        self.fail("local test copy exceeded five seconds")

    def test_preview_only_and_repeat_confirm(self):
        plan = self.delivery.preview("B1")
        self.assertTrue(plan["can_upload"])
        self.assertEqual(list(self.mount.iterdir()),[])
        receipt = self.deliver()
        self.assertEqual(receipt["status"],"completed")
        self.assertEqual(receipt["bytes_verified"],len(self.source.read_bytes()))
        self.assertEqual(self.target.read_bytes(),self.source.read_bytes())
        self.assertEqual(self.deliver()["id"],receipt["id"])
        self.assertEqual(self.store.archive_status("B1")["status"],"uploaded")

    def test_conflict_does_not_overwrite_or_mark_uploaded(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"existing content")
        self.assertEqual(self.deliver()["status"],"failed")
        self.assertEqual(self.target.read_bytes(), b"existing content")
        self.assertNotEqual((self.store.archive_status("B1") or {}).get("status"),"uploaded")

    def test_no_writes_with_stock_hold_or_readonly_deployment(self):
        with patch.dict(os.environ,{"NETDISK_WRITE_ENABLED":"0"}):
            self.assertFalse(self.delivery.preview("B1")["can_upload"])
            with self.assertRaises(DeliveryError) as err:
                self.delivery.confirm("B1","",True,"test")
            self.assertEqual(err.exception.status,403)
        self.store.register_zero_stock("B1",["SKU1"])
        self.assertTrue(self.delivery.preview("B1")["blocked"])
        with self.assertRaises(DeliveryError):
            self.deliver()
        self.assertEqual(list(self.mount.iterdir()),[])

    def test_traversal_stale_preview_and_missing_sources(self):
        plan = self.delivery.preview("B1")
        self.source.write_bytes(b"changed")
        with self.assertRaises(DeliveryError):
            self.delivery.confirm("B1",plan["plan_id"],True,"test")
        self.source.unlink()
        self.assertFalse(self.delivery.preview("B1")["can_upload"])
        self.item["target_name"] = "../escape"
        self.report()
        with self.assertRaises(DeliveryError):
            self.delivery.preview("B1")
        self.assertEqual(list(self.mount.iterdir()),[])

    def select_roster(self, source_hash):
        self.store.upsert_batch_registry([{"batch_id":"B1","supplier_code":"S","roomid":"internal","msgtime":100}])
        self.store.save_developer_roster_selection("B1", {
            "fingerprint":"chosen-version","source_sha256":source_hash,"source_seq":9,"sku_set_sha256":"sku-hash",
            "skus":["sku1","SKU2","SKU3","SKU4","SKU5"],
        },"test")
        verified = {"developer_roster_selection":{"state":"confirmed","fingerprint":"chosen-version"},
                    "skus":["sku1","SKU2","SKU3","SKU4","SKU5"]}
        evidence = patch("agent.batch_evidence.build_batch_evidence",return_value=verified)
        mock = evidence.start()
        self.addCleanup(evidence.stop)
        return mock

    def test_corrected_manifest_delivers_selected_sku_and_exact_developer_original(self):
        self.select_roster(hashlib.sha256(b"confirmed original").hexdigest())
        original = self.settings.media_dir/"developer.xlsx"
        original.write_bytes(b"confirmed original")
        older = self.settings.media_dir/"old.xlsx"
        older.write_bytes(b"other version")
        records=[self.item, dict(self.item,sku="historical-only",target_name="extra.txt"),
                 dict(self.item,sku="",raw=True,source=str(original),target_name=original.name),
                 dict(self.item,sku="",raw=True,source=str(older),target_name=older.name)]
        (self.settings.reports_dir/"sop_run.json").write_text(json.dumps({"netdisk":{"manifest":records}}),encoding="utf-8")
        plan=self.delivery.preview("B1")
        self.assertEqual((plan["file_count"],plan["out_of_roster_count"],plan["unscoped_count"]),(2,1,1))
        self.assertEqual(self.deliver()["status"],"completed")
        self.assertEqual({f.name for f in self.mount.rglob("*") if f.is_file()},{"SKU1.txt","developer.xlsx"})
        self.assertNotEqual((self.store.archive_status("B1") or {}).get("status"),"uploaded")

    def test_unattributed_audit_cache_and_stale_selection_cannot_be_confirmed(self):
        evidence=self.select_roster("0"*64)
        previous=self.delivery.preview("B1")
        self.assertEqual(previous["file_count"],1)
        evidence.return_value={"developer_roster_selection":{"state":"stale","fingerprint":"chosen-version"},
                               "skus":["SKU1"]}
        stale=self.delivery.preview("B1")
        self.assertEqual((stale["roster_state"],stale["can_upload"],stale["file_count"]),("stale",False,0))
        with self.assertRaises(DeliveryError):
            self.delivery.confirm("B1",previous["plan_id"],True,"test")
        self.assertEqual(list(self.mount.iterdir()),[])
        evidence.return_value={"developer_roster_selection":{"state":"confirmed","fingerprint":"chosen-version"},
                               "skus":["SKU1"]}
        (self.settings.reports_dir/"sop_run.json").unlink()
        cache=[{"file_path":str(self.source),"name":"SKU1.txt","status":"pass"}]
        with self.store._conn() as db:
            db.execute("UPDATE batch_registry SET file_audit=? WHERE batch_id='B1'",(json.dumps(cache),))
        plan=self.delivery.preview("B1")
        self.assertEqual((plan["file_count"],plan["unscoped_count"],plan["can_upload"]),(0,1,False))
