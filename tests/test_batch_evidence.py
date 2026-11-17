import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from openpyxl import Workbook

from agent.batch_evidence import build_batch_evidence, confirm_developer_roster
from agent.batch_evidence_sources import discover_batch_files
from agent.team_store import Store


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.s=SimpleNamespace(db_path=root/"archive.db",media_dir=root,participants_path=root/"participants.json")
        self.s.participants_path.write_text(json.dumps({"developers":[{"id":"dev","name":"开发甲"}]}),encoding="utf-8")
        self.store=Store(root/"team.db")
        self.store.upsert_batch_registry([{"batch_id":"DEMO1001","supplier_code":"DEMO","roomid":"intake","msgtime":100}])
        with self.store._conn() as c:
            for rid,name,code in [("intake","资料整理群",""),("bound","供应商一群","DEMO"),("other","其他群","OTH")]:
                c.execute("INSERT INTO supplier_groups(roomid,group_name,supplier_code,created_at,updated_at) VALUES(?,?,?,'','')",(rid,name,code))
        self.store.bind_batch_group("demo1001","bound")
        self.db=sqlite3.connect(self.s.db_path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE messages(msgid TEXT,seq INTEGER,msgtime INTEGER,from_user TEXT,roomid TEXT,msgtype TEXT,raw_json TEXT);
          CREATE TABLE media_files(parent_msgid TEXT,seq INTEGER,file_name TEXT,file_path TEXT,error TEXT);
        """)
        self.msg(1,"dev","intake","批次编号：DEMO1001；供应商：DEMO；一部分销；品类：台灯")

    def msg(self,seq,sender,room,text="",file="",when=None,raw=None):
        typ="file" if file else "text"
        obj={"text":{"content":text}} if not file else {"file":{"filename":file}}
        if raw is not None:typ,obj=raw
        self.db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?)",(str(seq),seq,when or 100+seq,sender,room,typ,json.dumps(obj)))
        if file:self.db.execute("INSERT INTO media_files VALUES(?,?,?,?,?)",(str(seq),seq,file,str(self.s.media_dir/file),""))
        self.db.commit()

    def manifest(self,rows,name="DEMO1001_清单.xlsx"):
        b=Workbook();s=b.active;s.append(["SKU","库存","产品尺寸 (cm)","颜色"])
        for row in rows:s.append(row)
        b.save(self.s.media_dir/name)

    def result(self):
        return build_batch_evidence(self.s,self.store,"demo1001")

    def field(self,result,key,sku=""):
        return next(f for f in result["fields"] if f["key"]==key and f["sku"]==sku)

    def test_sku_and_field_resolution_updates_without_old_draft(self):
        name="DEMO1001_清单.xlsx"
        self.manifest([["L-1",0,"10x20x30","黑色"],["L-2",16,"不清楚",None]])
        self.msg(2,"dev","intake",file=name)
        self.msg(3,"wmV","bound","包装为全英文")
        self.msg(4,"wmV","other","包装有中文")
        self.msg(5,"wmV","","包装有中文")
        self.msg(6,"wmV","bound","是否指定 UPS？")
        with self.store._conn() as c:
            c.execute("INSERT INTO batch_template_drafts(batch_id,target_type,roomid,content,updated_by,updated_at) VALUES('DEMO1001','supplier_group','bound','旧追问：请再次提供包装语言','x','')")
        r=self.result()
        self.assertEqual((r["category"],r["sku_count"],r["zero_stock_skus"]),("台灯",2,["L-1"]))
        self.assertEqual(self.field(r,"packaging")["status"],"confirmed")
        self.assertEqual(self.field(r,"dimensions","L-1")["status"],"confirmed")
        self.assertEqual(self.field(r,"dimensions","L-2")["status"],"ambiguous")
        self.assertNotIn("包装语言",r["question_text"])
        self.assertNotIn("归档路径",r["finish_report"])
        self.assertTrue(all("sender" not in x for x in r["sources"]))
        self.msg(7,"wmV","bound","L-2 产品尺寸：20x20x30 cm")
        after=self.result()
        self.assertEqual(self.field(after,"dimensions","L-2")["status"],"confirmed")
        self.assertNotEqual(after["fingerprint"],r["fingerprint"])
        self.manifest([["L-1",3,"10x20x30","黑色"],["L-2",16,"20x20x30","白色"]])
        changed=self.result()
        self.assertEqual(changed["zero_stock_skus"],[])
        self.assertNotEqual(changed["fingerprint"],after["fingerprint"])

    def test_multiple_batches_rebinding_and_limits(self):
        self.store.upsert_batch_registry([{"batch_id":"DEMO1002","supplier_code":"DEMO","roomid":"intake","msgtime":120}])
        self.msg(2,"wmV","bound","包装为全英文")
        self.msg(3,"wmV","bound","DEMO1002 包装为全英文")
        self.msg(4,"employee","intake","批次编号：DEMO1001；品类：枕头")
        self.msg(5,"dev","intake",file="DEMO1001_清单.xlsx")
        r=self.result()
        self.assertEqual(self.field(r,"packaging")["status"],"missing")
        self.assertEqual(r["question_text"],"")
        self.assertIn("台灯",r["finish_report"])
        self.assertNotIn("枕头",r["finish_report"])
        self.msg(6,"wmV","bound","DEMO1001 包装有中文")
        self.assertEqual(self.field(self.result(),"packaging")["status"],"noncompliant")
        with self.assertRaises(ValueError):self.store.bind_batch_group("demo1001","other")
        with self.store._conn() as c:
            c.execute("INSERT INTO supplier_groups(roomid,group_name,supplier_code,created_at,updated_at) VALUES('bound2','同供应商二群','DEMO','','')")
        self.store.bind_batch_group("demo1001","bound2")
        self.assertEqual(self.field(self.result(),"packaging")["status"],"missing")

    def test_file_first_discovery_only_approved_developer_and_room(self):
        self.msg(2,"dev","intake",file="DEMO1003_批次清单.xlsx")
        self.msg(3,"dev","bound",file="DEMO1004_批次清单.xlsx")
        self.msg(4,"someone","intake",file="DEMO1005_批次清单.xlsx")
        self.msg(5,"dev","intake",file="DEMO1006_DEMO1007.xlsx")
        self.assertEqual(discover_batch_files(self.s,self.store,1,5),1)
        self.assertEqual(discover_batch_files(self.s,self.store,1,5),0)
        with self.assertRaises(ValueError):build_batch_evidence(self.s,self.store,"DEMO1004")

    def test_revoked_mixed_and_images(self):
        self.msg(2,"wmV","bound",raw=("mixed",{"mixed":{"item":[{"type":"text","content":json.dumps({"content":"包装为全英文"})}]}}))
        self.assertEqual(self.field(self.result(),"packaging")["status"],"confirmed")
        self.msg(3,"wmV","bound",raw=("revoke",{"revoke":{"pre_msgid":"2"}}))
        self.assertEqual(self.field(self.result(),"packaging")["status"],"missing")
        from PIL import Image, ImageDraw
        name="DEMO1001_尺寸图.jpg"
        pic=Image.new("RGB",(1001,1001),"white"); ImageDraw.Draw(pic).rectangle((70,90,900,800),fill="blue")
        pic.save(self.s.media_dir/name)
        self.msg(4,"dev","intake",file=name)
        self.assertEqual(self.field(self.result(),"image_diagram")["status"],"review")
        pic.resize((1000,1000)).save(self.s.media_dir/name)
        r=self.result()
        self.assertEqual(self.field(r,"image_diagram")["status"],"noncompliant")
        self.assertIn("1000",r["question_text"])

    def test_conflicting_rosters_are_not_added_and_unbound_never_prompts(self):
        self.manifest([["NEW-1",0,"10x20x30","红色"]])
        self.msg(2,"dev","intake",file="DEMO1001_清单.xlsx")
        with self.store._conn() as c:
            c.execute("INSERT INTO kdocs_rows(batch_id,sku,payload,created_at) VALUES('DEMO1001','OLD-1','{}','')")
            c.execute("DELETE FROM batch_supplier_bindings")
            c.execute("UPDATE supplier_groups SET supplier_code='' WHERE roomid='bound'")
        self.msg(3,"dev","intake","批次编号：DEMO1001；包装含中文")
        r=self.result()
        self.assertIsNone(r["sku_count"])
        self.assertEqual((r["zero_stock_skus"],r["questions"]),([],[]))
        self.assertNotIn("SKU 数量",r["finish_report"])
        self.assertIn("SKU 数量",r["developer_template"])
        self.assertTrue(any("口径" in w for w in r["limitations"]))

    def test_existing_answers_and_conflicting_specifications(self):
        self.manifest([["L-1",32,"10x20x30","蓝色"]])
        self.msg(2,"dev","intake",file="DEMO1001_清单.xlsx")
        self.msg(3,"wmV","bound","L-1 产品尺寸：11x20x30 cm；尺寸图没有；说明书明天发；UPS 可以，FedEx 不可以")
        r=self.result()
        self.assertEqual(self.field(r,"image_diagram","L-1")["status"],"unavailable")
        self.assertEqual(self.field(r,"manual","L-1")["status"],"promised")
        self.assertEqual(self.field(r,"carrier_ups")["value"],"支持指定")
        self.assertEqual(self.field(r,"carrier_fedex")["value"],"不支持指定")
        self.assertEqual(self.field(r,"dimensions","L-1")["status"],"ambiguous")
        self.assertIn("不一致",r["question_text"])
        self.msg(4,"wmV","bound","更正 L-1 产品尺寸：11x20x30 cm")
        self.assertEqual(self.field(self.result(),"dimensions","L-1")["status"],"confirmed")

    def test_manual_manifest_takes_precedence_for_only_this_version(self):
        self.manifest([["CURRENT",8,"10x20x30","红色"]])
        self.msg(2,"dev","intake",file="DEMO1001_清单.xlsx")
        self.msg(3,"wmV","bound","OLD-ONLY 库存：0")
        with self.store._conn() as c:
            c.execute("INSERT INTO kdocs_rows(batch_id,sku,payload,created_at) VALUES('DEMO1001','OLD-ONLY','{}','')")
        previous=self.result()
        candidate=previous["developer_roster_candidate"]
        self.assertTrue(previous["roster_conflict"])
        confirmed=confirm_developer_roster(self.s,self.store,"DEMO1001",candidate["fingerprint"],"核定采用开发清单")
        self.assertEqual(confirmed["developer_roster_selection"]["state"],"confirmed")
        self.assertEqual((confirmed["skus"],confirmed["sku_count"],confirmed["zero_stock_skus"]),(["CURRENT"],1,[]))
        self.assertNotIn("OLD-ONLY",confirmed["question_text"])
        self.assertEqual(self.store.register_zero_stock("DEMO1001",["OLD-ONLY"]),{})
        self.assertIsNone(self.store.zero_stock_batch("DEMO1001"))
        self.assertIn("SKU 数量：1",confirmed["finish_report"])
        with self.store._conn() as c:self.assertEqual(c.execute("SELECT count(*) FROM kdocs_rows").fetchone()[0],1)
        self.manifest([["NEW2",3,"14x20x30","红色"]])
        stale=self.result()
        self.assertEqual(stale["developer_roster_selection"]["state"],"stale")
        self.assertIsNone(stale["sku_count"])
        with self.assertRaises(ValueError):confirm_developer_roster(self.s,self.store,"DEMO1001",candidate["fingerprint"])
        second=stale["developer_roster_candidate"]
        new=confirm_developer_roster(self.s,self.store,"DEMO1001",second["fingerprint"])
        self.assertEqual((new["developer_roster_selection"]["state"],new["skus"]),("confirmed",["NEW2"]))
        self.assertEqual(self.store.register_zero_stock("DEMO1001",["CURRENT","OLD-ONLY","new2"])["skus"],["NEW2"])

    def test_chat_uses_confirmed_roster_for_sku_only_context(self):
        self.manifest([["NEW-1",20,"10x20x30","红色"],["SHARED",30,"10x20x30","蓝色"]])
        self.msg(2,"dev","intake",file="DEMO1001_清单.xlsx")
        self.store.upsert_batch_registry([{"batch_id":"DEMO1002","supplier_code":"DEMO","roomid":"intake","msgtime":105}])
        with self.store._conn() as c:
            c.executemany("INSERT INTO kdocs_rows(batch_id,sku,payload,created_at) VALUES(?,?,'{}','')",
                          [("DEMO1001","OLD-ONLY"),("DEMO1002","SHARED")])
        confirm_developer_roster(self.s,self.store,"DEMO1001",self.result()["developer_roster_candidate"]["fingerprint"])
        self.msg(7,"wmV","bound","OLD-ONLY 包装有中文")
        self.msg(8,"wmV","bound","SHARED 库存：0")
        self.msg(9,"wmV","bound","NEW-1 库存：0")
        r=self.result()
        self.assertEqual(r["zero_stock_skus"],["NEW-1"])
        self.assertEqual(self.field(r,"packaging")["status"],"missing")
        self.assertEqual(self.field(r,"stock","SHARED")["value"],"30")
        self.assertEqual([v["seq"] for v in r["sources"] if v["kind"]=="supplier_chat"],[9])
        self.manifest([["REVISED",16,"10x20x30","蓝色"]])
        stale=self.result()
        self.assertEqual(stale["developer_roster_selection"]["state"],"stale")
        self.assertFalse(any(v["kind"]=="supplier_chat" for v in stale["sources"]))
