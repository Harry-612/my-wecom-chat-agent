"""Confirmed, batch-scoped delivery to an operator-mounted directory."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path


class DeliveryError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


_INSTANCE = uuid.uuid4().hex
_LOCK = threading.Lock()
_TABLE = """CREATE TABLE IF NOT EXISTS mounted_deliveries (
    id TEXT PRIMARY KEY, batch TEXT NOT NULL, plan TEXT NOT NULL,
    status TEXT NOT NULL, done INTEGER NOT NULL, total INTEGER NOT NULL,
    bytes_verified INTEGER NOT NULL, message TEXT NOT NULL, actor TEXT NOT NULL,
    instance TEXT NOT NULL, touched REAL NOT NULL, UNIQUE(batch,plan))"""
_READ = "SELECT id,status,done,total,bytes_verified,message,instance FROM mounted_deliveries"


def _component(value):
    name = str(value or "")
    if (not name or name in {".", ".."} or name != name.strip() or name.endswith(".")
            or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
            or Path(name).stem.split(".")[0].upper() in {
                "CON", "PRN", "NUL", "AUX", *(f"{s}{n}" for s in ("COM", "LPT") for n in range(1,10))
            }):
        raise DeliveryError(409, "清单中有不安全的文件名或目录名，请修正后重新预览。")
    return name


def _base(raw):
    return str(raw or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _inside(root, path):
    if not path.is_relative_to(root) or ".." in path.parts:
        raise DeliveryError(409, "文件路径越过选定目录。")
    if any(p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()) for p in (path, *path.parents)):
        raise DeliveryError(409, "文件路径越过选定目录或经过符号链接。")
    return path.resolve()


def _hash(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def _publish_new(temp, dest):
    """Atomic publication without replacing an independently created target."""
    if os.name == "nt":
        os.rename(temp, dest)  # Windows fails if dest exists.
        return
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is not None:
        if rename(-100, os.fsencode(temp), -100, os.fsencode(dest), 1) == 0:
            return
        error = ctypes.get_errno()
        if error not in {errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL}:
            raise OSError(error, os.strerror(error))
    os.link(temp, dest)


class Delivery:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        self.label = os.getenv("NETDISK_DESTINATION_ID", "").strip()
        loc = os.getenv("NETDISK_MOUNT", "").strip()
        self.root = _inside(Path(loc), Path(loc)) if loc and Path(loc).is_absolute() else None

    def _source(self, raw):
        leaf = _component(_base(raw))
        normalized = "/" + str(raw).replace("\\", "/").strip("/") + "/"
        roots = (
            ("ai_ready", self.settings.data_home / "data" / "ai_ready"),
            ("naming_staging", self.settings.reports_dir / "naming_staging"),
            ("media", self.settings.media_dir),
        )
        for marker, root in roots:
            anchor = f"/{marker}/"
            if anchor in normalized:
                parts = normalized.rsplit(anchor, 1)[1].strip("/").split("/")
                return _inside(root, root.joinpath(*(_component(p) for p in parts)))
        # A portable report may store just the archive file's base name.
        return _inside(self.settings.media_dir, self.settings.media_dir / leaf)

    def _roster(self, batch):
        saved = self.store.developer_roster_selection(batch)
        if not saved:
            return {"state": "none", "fingerprint": ""}
        from .batch_evidence import build_batch_evidence
        try:
            evidence = build_batch_evidence(self.settings, self.store, batch)
        except (OSError, ValueError, sqlite3.Error):
            return {"state": "stale", "fingerprint": saved["fingerprint"]}
        current = evidence["developer_roster_selection"]
        skus = {sku.strip().casefold() for sku in evidence["skus"] if sku.strip()}
        if (current["state"] != "confirmed" or not skus
                or current["fingerprint"] != saved["fingerprint"]):
            return {"state": "stale", "fingerprint": saved["fingerprint"]}
        return {"state": "confirmed", "fingerprint": saved["fingerprint"],
                "skus": skus, "sha256": saved["source_sha256"]}

    def _check_roster(self, batch, expected):
        roster = self._roster(batch)
        if roster["state"] == "stale" or roster["fingerprint"] != expected:
            raise DeliveryError(409, "开发清单已变更，请重新核对并预览。")

    def _candidates(self, batch):
        report = self.settings.reports_dir / "sop_run.json"
        if report.is_file():
            run = json.loads(report.read_text(encoding="utf-8-sig"))
            manifest = [r for r in (run.get("netdisk") or {}).get("manifest") or []
                        if str(r.get("batch_id") or "").strip().upper() == batch]
            if manifest:
                for item in manifest:
                    prefix = ["AI", "开发原始文件"] if item.get("raw") else [
                        "AI", "AI整理", item.get("category") or "未分类",
                        item.get("supplier_code") or batch, item.get("sku") or batch,
                    ]
                    yield (item.get("source"), prefix + [item.get("target_name") or item.get("file_name") or _base(item.get("source"))],
                           item.get("sha256"), item.get("byte_size"), "",
                           {str(item["sku"]).strip().casefold()} if item.get("sku") and not item.get("raw") else set(),
                           bool(item.get("raw")))
                return
        with self.store._conn() as db:
            row = db.execute("SELECT supplier_code,file_audit,ai_files FROM batch_registry WHERE batch_id=?", (batch,)).fetchone()
        if not row:
            return
        prepared = {str(i.get("original") or ""):i for i in json.loads(row["ai_files"] or "[]") if i.get("original")}
        audited = {str(i.get("file_path") or ""): i for i in json.loads(row["file_audit"] or "[]")
                   if i.get("file_path") and i.get("status") != "skip" and not i.get("archive_entry")}
        for source in sorted(prepared.keys() | audited.keys()):
            final = prepared.get(source) or {}
            audit = audited.get(source) or {}
            path = final.get("final") or source
            name = final.get("target_name") or final.get("name") or audit.get("name") or _base(path)
            if path != source:
                name = _base(path)
            reason = "原件未通过审核，尚无处理版。" if audit.get("status") == "fail" and path == source else ""
            skus = {str(record["sku"]).strip().casefold() for record in (final, audit) if record.get("sku")}
            yield path, ["AI", "AI整理", row["supplier_code"] or batch, batch, name], None, None, reason, skus, path == source

    def _plan(self, batch):
        batch = _component(str(batch or "").strip().upper())
        blocked = self.store.zero_stock_blocked(batch)
        roster = self._roster(batch)
        mounted = bool(self.label and self.root and self.root.is_dir() and self.root.resolve() == self.root)
        info_path = self.settings.data_home / "config" / "netdisk-check.json"
        check = {}
        if info_path.is_file():
            try:
                check = json.loads(info_path.read_text(encoding="utf-8-sig"))
            except (OSError,ValueError):
                pass
        configured = mounted or check.get("configured") is True
        write_enabled = os.environ.get("NETDISK_WRITE_ENABLED") == "1"
        entries, public, targets = [], [], {}
        outside = unscoped = 0
        candidates = () if roster["state"] == "stale" else self._candidates(batch)
        for raw, parts, expected, length, reason, skus, original in candidates:
            if roster["state"] == "confirmed" and skus and skus.isdisjoint(roster["skus"]):
                outside += 1
                continue
            source = self._source(raw)
            if roster["state"] == "confirmed" and (len(skus) != 1 or not skus.issubset(roster["skus"])):
                # Unattributed cache/manifest rows are never assigned by their destination name.
                if (not skus and original and source.suffix.lower() in {".xlsx", ".xlsm", ".et"}
                        and source.is_file() and _hash(source) == roster["sha256"]):
                    parts = ["AI", "开发原始文件", parts[-1]]
                    expected = roster["sha256"]
                else:
                    unscoped += 1
                    continue
            relative = Path(*[_component(part) for part in parts])
            key = relative.as_posix().casefold()
            if key in targets:
                if targets[key] == source:
                    continue
                reason = "多个源文件映射到同一目标文件，请调整命名。"
            targets[key] = source
            info = source.stat() if source.is_file() else None
            if info is None:
                reason = "本地副本缺少此附件。"
            elif not stat.S_ISREG(info.st_mode) or (length is not None and int(length) != info.st_size):
                reason = "附件大小与清单不符。"
            if mounted:
                _inside(self.root, self.root / relative)
            entries.append((source, relative, info.st_size if info else 0, info.st_mtime_ns if info else 0, expected))
            public.append(dict(source_name=source.name, destination=relative.as_posix(), size=info.st_size if info else 0,
                               available=not reason, reason=reason))
        identity = [batch,self.label,[(str(s), r.as_posix(), size, mtime, h) for s,r,size,mtime,h in entries]]
        if roster["state"] != "none":
            identity.extend([roster["fingerprint"], unscoped])
        fingerprint = json.dumps(identity,ensure_ascii=False).encode()
        plan_id = hashlib.sha256(fingerprint).hexdigest()
        writable = mounted and os.access(self.root, os.W_OK)
        if roster["state"] == "stale":
            message = "此前确认的开发清单已变更或当前无法核验，请重新核对版本。"
        elif blocked:
            message = "该批次为零库存，需运营确认补货计划。"
        elif not write_enabled:
            message = "当前部署只核对连接与权限，已关闭上传。"
        elif not mounted:
            message = "尚未挂载已授权的交付目录，请配置 DS_NETDISK_PATH 和 DS_NETDISK_ID 后启动服务。"
        elif not writable:
            message = "容器对挂载目录没有写权限。"
        elif not public:
            message = "该批次没有已归属的交付文件清单。"
        elif any(not i["available"] for i in public):
            message = "清单有缺件、命名冲突或待处理文件，请补齐后重试。"
        else:
            message = "确认后写入选定的目录并逐文件校验。"
        if roster["state"] == "confirmed":
            message += f" 已按确认的开发清单筛选，排除清单外 {outside} 项，另有 {unscoped} 项归属待核。"
        return entries, dict(ok=True,configured=configured,blocked=blocked,batch_id=batch,plan_id=plan_id,
                             write_enabled=write_enabled, connection_verified=check.get("connection_verified") is True,
                             checked_at=check.get("checked_at"), writable_condition=check.get("writable_condition","unknown"),
                             target_exists=check.get("target_exists"), parent_create_rights=check.get("parent_create_rights","unknown"),
                             check_stage=check.get("stage"), actual_upload_tested=False, mounted=mounted,
                             can_upload=bool(write_enabled and writable and not blocked and public and all(i["available"] for i in public)),
                             roster_state=roster["state"],roster_fingerprint=roster["fingerprint"],
                             out_of_roster_count=outside,unscoped_count=unscoped,
                             target_label=self.label, message=message, items=public,file_count=len(public),
                             total_bytes=sum(i["size"] for i in public))

    def preview(self, batch_id):
        return self._plan(batch_id)[1]

    @staticmethod
    def _receipt(row):
        if not row:
            return None
        result=dict(row)
        if result.pop("instance") != _INSTANCE and result["status"] == "running":
            result.update(status="interrupted",message="服务上次运行中断，请重新确认。已写入的文件将重新校验。")
        return result

    def latest(self, batch_id):
        with self.store._conn() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mounted_deliveries'").fetchone()
            if not exists:
                return None
            return self._receipt(db.execute(_READ + " WHERE batch=? ORDER BY touched DESC LIMIT 1",
                                            (str(batch_id).strip().upper(),)).fetchone())

    def confirm(self, batch_id, plan_id, confirm, username):
        if os.environ.get("NETDISK_WRITE_ENABLED") != "1":
            raise DeliveryError(403, "当前部署只验证原网盘连接，禁止实际写入。")
        if confirm is not True:
            raise DeliveryError(400, "需要明确确认本次上传。")
        entries, plan = self._plan(batch_id)
        if not plan["can_upload"] or plan_id != plan["plan_id"]:
            raise DeliveryError(409, plan["message"] if not plan["can_upload"] else "清单已发生变化，请重新预览。")
        batch = plan["batch_id"]
        with _LOCK:
            with self.store._conn() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_TABLE)
                existing = self._receipt(db.execute(_READ+" WHERE batch=? AND plan=?", (batch,plan_id)).fetchone())
                if existing and existing["status"] in {"running","completed"}:
                    return existing
                if db.execute("SELECT 1 FROM mounted_deliveries WHERE batch=? AND status='running' AND instance=?",
                              (batch,_INSTANCE)).fetchone():
                    raise DeliveryError(409, "该批次已有上传任务。")
                receipt_id = existing["id"] if existing else uuid.uuid4().hex
                db.execute("INSERT OR REPLACE INTO mounted_deliveries VALUES (?,?,?,'running',0,?,0,?,?,?,?)",
                           (receipt_id,batch,plan_id,len(entries),"正在写入并校验",str(username),_INSTANCE,time.time()))
            threading.Thread(target=self._upload,args=(receipt_id,batch,entries,str(username),plan),daemon=True).start()
        return self.latest(batch)

    def _upload(self, receipt_id, batch, entries, actor, plan):
        done, byte_count = 0, 0
        def update(status, message):
            with self.store._conn() as db:
                db.execute("UPDATE mounted_deliveries SET status=?,done=?,bytes_verified=?,message=?,touched=? WHERE id=?",
                           (status,done,byte_count,message,time.time(),receipt_id))
        try:
            for source, relative, size, mtime, expected in entries:
                if self.store.zero_stock_blocked(batch):
                    raise DeliveryError(409, "批次已暂停；未交付剩余文件。")
                self._check_roster(batch,plan["roster_fingerprint"])
                destination = _inside(self.root, self.root / relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                _inside(self.root, destination)
                self._copy_one(batch,source,destination,size,mtime,expected,plan["roster_fingerprint"])
                done += 1
                byte_count += size
                update("running","正在写入并校验")
            self._check_roster(batch,plan["roster_fingerprint"])
            if plan["unscoped_count"]:
                update("completed",f"已核验并交付 {done} 个文件。仍有 {plan['unscoped_count']} 项归属待核，批次未登记完成。")
                return
            if not self.store.set_archive_status(batch,"uploaded",file_count=done,by=actor,note=f"已逐文件读回并校验 SHA-256，回执 {receipt_id}"):
                raise DeliveryError(409,"文件已校验，但批次当前状态不允许登记为已上传。")
            update("completed","全部文件已读回并通过 SHA-256 校验。")
        except Exception as exc:
            message = str(exc) if isinstance(exc,DeliveryError) else f"上传失败（{type(exc).__name__}），请检查附件、目标权限及容量。"
            update("failed",message)

    def _copy_one(self, batch, source, destination, size, mtime, expected, roster_fingerprint):
        if source.resolve() != source or source.stat().st_mtime_ns != mtime or source.stat().st_size != size:
            raise DeliveryError(409, "源文件已改变，请重新预览。")
        if destination.exists():
            if not destination.is_file() or destination.stat().st_size != size:
                raise DeliveryError(409, "同名目标已存在且内容不同，未覆盖。")
            digest = _hash(source)
            if (expected and digest.lower() != str(expected).lower()) or _hash(destination) != digest:
                raise DeliveryError(409, "源文件校验或目标内容不匹配，未覆盖。")
            return
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".wecom-",suffix=".part",delete=False) as tmp:
            temp = Path(tmp.name)
        try:
            sha = hashlib.sha256()
            with source.open("rb") as src, temp.open("wb") as out:
                while chunk := src.read(1024*1024):
                    sha.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            digest = sha.hexdigest()
            if (temp.stat().st_size != size or (expected and digest.lower() != str(expected).lower())
                    or source.stat().st_mtime_ns != mtime or _hash(temp) != digest):
                raise DeliveryError(409,"源文件或临时文件校验失败。")
            _inside(self.root,destination)
            # Serialize the final publication with inventory decisions in the same SQLite database.
            self._check_roster(batch,roster_fingerprint)
            with self.store._conn() as db:
                db.execute("BEGIN IMMEDIATE")
                if self.store._stock_blocked_in(db,batch):
                    raise DeliveryError(409,"该批次已被库存规则暂停。")
                selection = db.execute("SELECT fingerprint FROM batch_developer_roster_selections WHERE batch_id=? COLLATE NOCASE",
                                       (batch,)).fetchone()
                if (selection[0] if selection else "") != roster_fingerprint:
                    raise DeliveryError(409,"开发清单已重新选择，请重新预览。")
                try:
                    _publish_new(temp,destination)
                except FileExistsError:
                    pass
            if destination.is_symlink() or not destination.is_file() or _hash(destination) != digest:
                raise DeliveryError(409,"同名目标已存在且内容不同，未覆盖。")
        finally:
            temp.unlink(missing_ok=True)
