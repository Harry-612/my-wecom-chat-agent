"""Read explicitly attributable records from the local archive; never fetch remote content."""
from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import re
import sqlite3
from .batch_evidence_files import read_file
from .team_store import Store


DECL = re.compile(r"(?:批次(?:编号|号)?|编号)\s*[:：=]\s*([A-Za-z][A-Za-z0-9_-]{2,60})(?![A-Za-z0-9_-])", re.I)
INTERNAL = ("资料整理", "运营部", "内部群", "产品信息通知")

def developers(settings):
    """Only explicit development identities can introduce a development attachment."""
    try:
        contacts=json.loads(Path(settings.participants_path).read_text("utf-8-sig"))
    except (AttributeError,OSError,ValueError):
        return set()
    identities=set()
    for row in contacts.get("developers",[]):
        names=[row] if isinstance(row,str) else [row.get("id"),row.get("name"),*(row.get("aliases") or [])]
        identities.update(str(name).strip().casefold() for name in names if name)
    try:
        names=json.loads((Path(settings.db_path).parent/"member_names.json").read_text("utf-8-sig")).get("names",{})
    except (ValueError,OSError):
        names={}
    identities.update(userid.casefold() for userid,name in names.items() if isinstance(name,str) and name.strip().casefold() in identities)
    return identities


def discover_batch_files(settings,store,from_seq,to_seq):
    if to_seq<=from_seq or not Path(settings.db_path).is_file():
        return 0
    devs=developers(settings)
    if not devs:return 0
    with store._conn() as conn:
        groups=records(conn,"supplier_groups","roomid group_name")
        registry=records(conn,"batch_registry","batch_id supplier_code roomid group_name")
    rooms={r["roomid"] for r in [*groups,*registry] if "资料整理" in str(r.get("group_name") or "")}
    templates=defaultdict(set)
    for r in registry:
        code=str(r.get("supplier_code") or "").upper()
        bid=str(r["batch_id"]).upper()
        if code and bid.startswith(code) and bid[len(code):].isdigit():
            templates[code].add(len(bid)-len(code))
    with closing(sqlite3.connect(Path(settings.db_path).resolve().as_uri()+"?mode=ro",uri=True)) as conn:
        conn.row_factory=sqlite3.Row
        rows=records(conn,"messages","msgid seq msgtime from_user roomid raw_json msgtype","WHERE seq>? AND seq<=?",(from_seq,to_seq))
        if not rooms:
            seen=defaultdict(set)
            for m in records(conn,"messages","roomid from_user raw_json","WHERE msgtype='text'"):
                if not m["roomid"] or str(m["from_user"]).casefold() not in devs:continue
                try:text=json.loads(m["raw_json"]).get("text",{}).get("content","")
                except (TypeError,ValueError):continue
                if "供应商" in text and "分销" in text:seen[m["roomid"]].update(DECL.findall(text))
            rooms.update(r for r,ids in seen.items() if len(ids)>=2)
    found=[]
    for m in rows:
        if m["roomid"] not in rooms or str(m["from_user"]).casefold() not in devs or m["msgtype"]!="file":continue
        try:name=str(json.loads(m["raw_json"]).get("file",{}).get("filename") or "")
        except (TypeError,ValueError):continue
        if Path(name).suffix.lower() not in {".xlsx",".xls",".et",".zip",".rar",".7z",".docx",".pdf",".csv"}:continue
        ids={s.upper() for s in re.findall(r"批次(?:号|编号)?[\s:：=_-]*([A-Za-z][A-Za-z0-9-]*[0-9])(?=$|[^A-Za-z0-9])",name)}
        for code,lens in templates.items():
            for length in lens:
                pat=r"(?<![A-Za-z0-9])"+re.escape(code)+rf"\d{{{length}}}(?![A-Za-z0-9])"
                ids.update(s.upper() for s in re.findall(pat,name,re.I))
        if len(ids)!=1:continue
        bid=ids.pop()
        code=next((c for c in templates if bid.startswith(c) and bid[len(c):].isdigit() and len(bid)-len(c) in templates[c]),"")
        found.append({"batch_id":bid,"supplier_code":code,"roomid":m["roomid"],"msgtime":m["msgtime"],"text":"开发批次附件 #"+str(m["seq"])})
    return store.upsert_batch_registry(found)


def records(conn, table, columns, where="", params=()):
    allowed = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not allowed:
        return []
    cols = [c for c in columns.split() if c in allowed]
    if not cols:
        return []
    return [dict(r) for r in conn.execute(f"SELECT {','.join(cols)} FROM {table} {where}",params)]


def _time(value):
    try:
        n = float(value)
        return n/1000 if n > 1e11 else n
    except (TypeError, ValueError):
        try:
            moment = datetime.fromisoformat(str(value).replace("Z","+00:00"))
            if not moment.tzinfo:
                moment = moment.replace(tzinfo=timezone(timedelta(hours=8)))
            return moment.timestamp()
        except ValueError:
            return 0


def _tag(text, word):
    return bool(word and re.search(r"(?<![a-z0-9_-])"+re.escape(word)+r"(?![a-z0-9_-])",text,re.I))

def _file_tag(text, word):
    return bool(word and re.search(r"(?<![a-z0-9])"+re.escape(word)+r"(?![a-z0-9])",text,re.I))

def _sku_pattern(skus):
    if skus:
        return re.compile(r"(?<![a-z0-9_-])(?:"+"|".join(re.escape(s) for s in sorted(skus,key=len,reverse=True))+r")(?![a-z0-9_-])",re.I)
    return None

def _message_text(raw):
    texts=[str((raw.get("text") or {}).get("content") or "")]
    for i in (raw.get("mixed") or {}).get("item") or []:
        if i.get("type")!="text":continue
        v=i.get("content")
        try:v=json.loads(v) if isinstance(v,str) else v
        except (TypeError,ValueError):continue
        if isinstance(v,dict) and v.get("content"):texts.append(str(v["content"]))
    return "\n".join(t for t in texts if t)

def _verified_chat_skus(files,selection):
    direct=[f for f in files if f["kind"]=="developer_file" and Path(f["name"]).suffix.lower() in {".xlsx",".xlsm",".et"} and
            not re.search(r"配件|备件|零件|accessor|spare|parts",f["name"],re.I)]
    latest=max((f["time"] for f in direct),default=0)
    for f in direct:
        if f["time"]!=latest or f["seq"]!=selection["source_seq"] or not f["path"]:continue
        try:
            st=f["path"].stat()
            values,warnings,sha=read_file(str(f["path"]),f["name"],st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        except OSError:continue
        if sha==selection["source_sha256"] and not warnings:
            return {v.upper() for _,header,v,_ in values if header=="sku"}
    return set()


def _safe_media(raw, media_dir):
    root=Path(media_dir).resolve()
    portable=str(raw or "").replace("\\","/")
    parts=portable.split("/")
    candidates=[Path(portable)] if Path(portable).is_absolute() else []
    if "media" in parts:
        candidates.append(root.joinpath(*parts[parts.index("media")+1:]))
    candidates.append(root.joinpath(*parts))
    for p in candidates:
        try:
            p=p.resolve()
            if p.is_relative_to(root) and p.is_file():
                return p
        except (OSError,ValueError):
            continue
    return None


def collect(settings, store, bid):
    with store._conn() as tc:
        regs=records(tc,"batch_registry","batch_id supplier_code roomid group_name first_seen source_text distribution")
        intake=records(tc,"batch_intake","batch_id supplier_code supplier_name confirmed_at","WHERE batch_id=? COLLATE NOCASE",(bid,))
        binding=records(tc,"batch_supplier_bindings","roomid","WHERE batch_id=? COLLATE NOCASE",(bid,))
        selection=records(tc,"batch_developer_roster_selections","fingerprint source_sha256 source_seq sku_set_sha256 note selected_at","WHERE batch_id=? COLLATE NOCASE",(bid,))
        groups=records(tc,"supplier_groups","roomid group_name supplier_code supplier_name")
        aliases=records(tc,"supplier_aliases","supplier_name supplier_code")
        archive=records(tc,"batch_archive","status note","WHERE batch_id=? COLLATE NOCASE",(bid,))
        sheet=records(tc,"kdocs_rows","sku","WHERE batch_id=? COLLATE NOCASE",(bid,))
    reg=next((r for r in regs if r["batch_id"].upper()==bid),{})
    devs=developers(settings)
    if not reg and not intake:
        raise ValueError("没有此批次的登记记录")
    code=str((intake[0] if intake else {}).get("supplier_code") or reg.get("supplier_code") or "").strip().upper()
    known={str(r["batch_id"]).upper() for r in regs}|{bid}
    groups={r["roomid"]:r for r in groups}
    internal={k for k,r in groups.items() if "资料整理" in str(r.get("group_name") or "")}
    internal.update(r["roomid"] for r in regs if "资料整理" in str(r.get("group_name") or ""))
    forbidden={k for k,r in groups.items() if any(w in str(r.get("group_name") or "") for w in INTERNAL)}
    matches={k for k,r in groups.items() if code and str(r.get("supplier_code") or "").upper()==code and k not in forbidden}
    explicit=str(binding[0]["roomid"]) if binding else ""
    room=explicit or (reg.get("roomid") if reg.get("roomid") in matches else None) or (next(iter(matches)) if len(matches)==1 else "")
    supplier=(intake[0].get("supplier_name") if intake else "") or next((a["supplier_name"] for a in aliases if str(a.get("supplier_code","")).upper()==code), "") or groups.get(room,{}).get("supplier_name","")
    meta={"batch_id":bid,"supplier_code":code,"supplier_name":supplier,"distribution":reg.get("distribution") or "",
          "roomid":room or "","skus":sorted({str(row["sku"]).strip() for row in sheet if row.get("sku")}),
          "category":"","archive_path":"","limitations":[],"_selection":selection[0] if selection else {}}
    if not room:
        meta["limitations"].append("尚无唯一可核对的供应商群绑定")
    if archive and archive[0].get("status")=="uploaded":
        path=re.search(r"(?:实际(?:归档)?路径|归档路径|网盘路径|路径)\s*[:：]\s*(\\\\[^\r\n]+|/[^\r\n]+|[A-Za-z]:[\\/][^\r\n]+)",str(archive[0].get("note") or ""))
        if path: meta["archive_path"]=path[1].strip()
    if not Path(settings.db_path).is_file():
        meta["limitations"].append("会话存档不可用")
        return meta,[],[]
    with closing(sqlite3.connect(Path(settings.db_path).resolve().as_uri()+"?mode=ro",uri=True)) as ac:
        ac.row_factory=sqlite3.Row
        rows=records(ac,"messages","msgid seq msgtime from_user roomid msgtype raw_json")
        media=records(ac,"media_files","parent_msgid msgid seq file_path file_name error media_type byte_size")
    byroom=defaultdict(list); declaration_rooms=defaultdict(set); file_index=defaultdict(list)
    revoked=set()
    for r in rows:
        if r["msgtype"]=="revoke":
            try:revoked.add(json.loads(r.get("raw_json") or "{}").get("revoke",{}).get("pre_msgid"))
            except (TypeError,ValueError):pass
    for f in media:
        file_index[f.get("parent_msgid") or f.get("msgid")].append(f)
    for row in rows:
        rid=row["roomid"]
        if not rid or row["msgid"] in revoked:continue  # Never read direct messages as group evidence.
        try:raw=json.loads(row.get("raw_json") or "{}")
        except (ValueError,TypeError):continue
        text=_message_text(raw)
        if row["msgtype"] in ("file","image") and not file_index[row["msgid"]]:
            file_index[row["msgid"]].append({"file_name":str(raw.get("file",{}).get("filename") or "未下载图片"),"error":"local_copy_unavailable"})
        # Quoted reply sections may contain an old batch's question or answer.
        for delim in ("------","- - - - - - - - - - - - - - -","—— 以上"):
            if delim in text:text=text.split(delim,1)[-1]
        item={"rid":rid,"seq":row["seq"],"id":row["msgid"],"time":_time(row.get("msgtime")),
              "sender":str(row.get("from_user") or ""),"text":text,"decl":{s.upper() for s in DECL.findall(text)},
              "raw_name":str((raw.get("file") or {}).get("filename") or "")}
        byroom[rid].append(item)
        # Assignment format plus a rostered batch. No customer message can designate an internal room.
        if (item["sender"].casefold() in devs and "供应商" in text and "分销" in text):
            declaration_rooms[rid].update(item["decl"] & known)
    for rid,ids in declaration_rooms.items():
        if rid!=room and (len(ids)>=2 or (rid==reg.get("roomid") and bid in ids)):
            internal.add(rid)
    if room in internal|forbidden:
        room=""
        meta["roomid"]=""
        meta["limitations"].append("原群指向内部资料群，供应商群尚待确认")
    starts=[_time(r.get("first_seen")) for r in regs if str(r.get("supplier_code") or "").upper()==code
            and r["batch_id"].upper()!=bid and _time(r.get("first_seen"))>0]
    anchors=[]; sources=[]; files=[]
    for rid,items in byroom.items():
        items.sort(key=lambda m:(m["time"],m["seq"]))
        if rid not in internal: continue
        ds=[m for m in items if m["decl"] and m["sender"].casefold() in devs]
        anchors.extend(m["time"] for m in ds if m["decl"]=={bid})
        times=[m["time"] for m in ds]
        for m in items:
            if not m["time"]:continue
            if m["decl"]=={bid} and m in ds:
                sources.append({**m,"kind":"assignment"})
            for f in file_index.get(m["id"],[]):
                fname=str(f.get("file_name") or m["raw_name"] or "")
                other=any(_file_tag(fname,x) for x in known if x!=bid)
                if other or m["sender"].casefold() not in devs:continue
                i=bisect_left(times,m["time"])
                adjacent=[d for d in ds[max(i-1,0):i+2] if d["sender"]==m["sender"] and abs(d["time"]-m["time"])<=1800]
                adjacent.sort(key=lambda d:abs(d["time"]-m["time"]))
                # Competing neighboring declarations make an unlabeled attachment ambiguous.
                # A time window by itself cannot link a file to a batch: require a contiguous
                # same-author file/declaration exchange or an explicit batch identifier.
                unique=False
                if adjacent and adjacent[0]["decl"]=={bid} and len(set.union(*(d["decl"] for d in adjacent)))==1:
                    lo,hi=sorted([items.index(m),items.index(adjacent[0])])
                    unique=all(x["sender"]==m["sender"] and not x["text"] for x in items[lo+1:hi])
                if not(_file_tag(fname,bid) or unique):
                    if adjacent and any(bid in d["decl"] for d in adjacent):
                        meta["limitations"].append("资料整理群附件 #"+str(m["seq"])+" 批次归属待核实")
                    continue
                files.append({**m,"kind":"developer_file","name":fname,"path":_safe_media(f.get("file_path"),settings.media_dir) if not f.get("error") else None})
    begin=min(anchors,default=_time(reg.get("first_seen"))) or 0
    end=min((t for t in starts if t>begin),default=float("inf"))
    competing=[r for r in regs if r["batch_id"].upper()!=bid and ((code and str(r.get("supplier_code") or "").upper()==code) or (room and r.get("roomid")==room))]
    with store._conn() as tc:
        all_skus=records(tc,"kdocs_rows","sku batch_id")
        memberships=records(tc,"batch_developer_roster_memberships","batch_id fingerprint sku_sha256")
    sku_owners=defaultdict(set)
    for r in all_skus:sku_owners[str(r["sku"]).upper()].add(str(r["batch_id"]).upper())
    saved=meta["_selection"]
    own_skus=_verified_chat_skus(files,saved) if saved else {s.upper() for s in meta["skus"]}
    for sku in own_skus:sku_owners[sku].add(bid)
    by_fingerprint=defaultdict(set)
    for row in memberships:
        if row["batch_id"].upper()!=bid:
            by_fingerprint[(row["batch_id"].upper(),row["fingerprint"])].add(row["sku_sha256"])
    for sku in own_skus:
        for (other,fingerprint),members in by_fingerprint.items():
            if Store._roster_member_hash(fingerprint,sku) in members:sku_owners[sku].add(other)
    relevant={s for s in own_skus if sku_owners[s]=={bid}}
    excluded=_sku_pattern(set(sku_owners)-own_skus) if saved else None
    shared=_sku_pattern(own_skus-relevant)
    qualified=_sku_pattern(relevant)
    family=re.compile(r"(?<![A-Za-z0-9])"+re.escape(code)+r"\d{"+str(len(bid)-len(code))+r"}(?![A-Za-z0-9])",re.I) if code and bid.startswith(code) and bid[len(code):].isdigit() else None
    active=""
    previous=None
    for m in byroom.get(room,[]) if room else []:
        fname=" ".join(str(f.get("file_name") or "") for f in file_index.get(m["id"],[]))
        subject=m["text"]+" "+fname
        mentioned=m["decl"]|{s for s in known if _tag(m["text"],s) or _file_tag(fname,s)}
        if family:mentioned.update(s.upper() for s in family.findall(subject))
        if (excluded and excluded.search(subject)) or (mentioned!={bid} and shared and shared.search(subject)):
            previous=None
            continue
        recognized_sku=bool(qualified and qualified.search(subject))
        if mentioned-{bid}:recognized_sku=False
        if mentioned: active=bid if mentioned=={bid} else "other"
        direct=mentioned=={bid} or (not mentioned and recognized_sku)
        # Allow one adjacent answer to a question that textually identifies this batch.
        reply=bool(previous and previous["direct"] and previous["question"] and previous["sender"]!=m["sender"]
                   and m["time"]-previous["time"]<=300 and not mentioned)
        current_scope=not saved or bool(own_skus)
        anchored=direct or reply or (current_scope and not competing and not mentioned and begin and begin<=m["time"]<end and active!="other")
        previous={"direct":direct,"time":m["time"],"sender":m["sender"],
                  "question":not m["sender"].startswith(("wm","wo")) and bool(re.search(r"请|能否|是否|[?？]|吗",m["text"]))}
        if not anchored:
            if competing and not mentioned and begin<=m["time"]<end and m["sender"].startswith(("wm","wo")):
                warning="同一供应商的多批次对话中有未注明归属的消息，暂缓将缺项对外追问"
                if warning not in meta["limitations"]:meta["limitations"].append(warning)
            continue
        if m["text"]:
            sources.append({**m,"kind":"supplier_chat" if m["sender"].startswith(("wm","wo")) else "context_question"})
        if m["sender"].startswith(("wm","wo")):
            for f in file_index.get(m["id"],[]):
                fname=str(f.get("file_name") or m["raw_name"] or "")
                if any(_file_tag(fname,x) for x in known if x!=bid):continue
                files.append({**m,"kind":"supplier_file","name":fname,"path":_safe_media(f.get("file_path"),settings.media_dir) if not f.get("error") else None})
    return meta,sources,files
