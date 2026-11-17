"""团队协作系统的数据层：账号、待办、反馈、改动记录。

与归档库分开存（team.db），避免整理流程的数据和人员数据混在一起。

设计要点：
- 注册后是 ``pending``，管理员批准才变 ``active``；密码只存 PBKDF2 哈希。
- 待办按岗位（开发 / 运营 / 数据）归属，员工只能看到自己的。
- 每次智能体改动了东西，写一条 change，记清「谁提的、改了什么、旧值新值、路径」，
  管理员和本人各看一份。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from collections.abc import Iterator
import time
from pathlib import Path
from typing import Any, Iterable

ROLES = ("developer", "operations", "data")
ROLE_LABELS = {
    "admin": "管理员",
    "developer": "开发",
    "operations": "运营",
    "data": "数据",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    role TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    approved_at TEXT,
    approved_by TEXT,
    last_login TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL DEFAULT '',
    sku TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    handled_by TEXT,
    handled_at TEXT,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    feedback_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'rule',
    target TEXT NOT NULL DEFAULT '',
    field TEXT NOT NULL DEFAULT '',
    old_value TEXT NOT NULL DEFAULT '',
    new_value TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT,
    decision_note TEXT NOT NULL DEFAULT ''
);

-- 批次档案：群里声明过的批次（供应商：X 批次编号：Y @01）。
-- 与 todos 解耦——没有资料缺口的批次也要出现在下拉里，所以单独建档。
CREATE TABLE IF NOT EXISTS batch_registry (
    batch_id TEXT PRIMARY KEY,
    supplier_code TEXT NOT NULL DEFAULT '',
    roomid TEXT NOT NULL DEFAULT '',
    group_name TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL DEFAULT '',
    last_seen TEXT NOT NULL DEFAULT '',
    source_text TEXT NOT NULL DEFAULT '',
    -- 批次阶段：active=整理中 / ready_for_upload=已完成待上传 / uploaded=已归档待运营审核 / audited=审核通过
    status TEXT NOT NULL DEFAULT 'active',
    completed_at TEXT NOT NULL DEFAULT '',
    -- 分销类型：一部分销 / 二部分销（资料整理群学不到时人工补录）
    distribution TEXT NOT NULL DEFAULT '',
    -- 已处理批次里「还原」过的标记：restored 表示已放回工作流，不再出现在已处理列表
    archived_flag TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_todos_role ON todos(role, status);
CREATE INDEX IF NOT EXISTS idx_suggestions_status ON suggestions(status);

CREATE TABLE IF NOT EXISTS execute_dialog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    todo_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dialog_todo ON execute_dialog(todo_id, id);

CREATE TABLE IF NOT EXISTS acceptances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail_json TEXT,
    status TEXT NOT NULL DEFAULT 'unaudited',
    decided_by TEXT,
    decided_at TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_acceptances_status ON acceptances(status);
CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);

-- 供应商群档案：一个供应商一个群，群是待办/资料/批次的唯一容器
CREATE TABLE IF NOT EXISTS supplier_groups (
    roomid TEXT PRIMARY KEY,
    group_name TEXT NOT NULL DEFAULT '',
    supplier_code TEXT NOT NULL DEFAULT '',
    supplier_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT 'auto',
    last_msg_at INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 供应商缩写 ↔ 中文名称 对照表。
-- 开发在群里只发「供应商：GBSUC 编号：GBSUC20000104」这种缩写，中文全称要问开发；
-- 问到的答案存这里，下次同一个缩写直接查，不再重复问。出现冲突（同一缩写两个名字）
-- 才再找开发确认。
CREATE TABLE IF NOT EXISTS supplier_aliases (
    supplier_code TEXT PRIMARY KEY,
    supplier_name TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'developer',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

-- 数据组从自己账号的开发私聊确认的批次入口信息
CREATE TABLE IF NOT EXISTS batch_intake (
    batch_id TEXT PRIMARY KEY,
    supplier_code TEXT NOT NULL DEFAULT '',
    supplier_name TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS batch_supplier_bindings (
    batch_id TEXT COLLATE NOCASE PRIMARY KEY,
    roomid TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_developer_roster_selections (
    batch_id TEXT COLLATE NOCASE PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    source_seq INTEGER NOT NULL,
    sku_set_sha256 TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    selected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batch_developer_roster_memberships (
    batch_id TEXT COLLATE NOCASE NOT NULL,
    fingerprint TEXT NOT NULL,
    sku_sha256 TEXT NOT NULL,
    PRIMARY KEY(batch_id,fingerprint,sku_sha256)
);

-- 模板草稿：todo_id=0 表示某批次/目标群的合并模板
CREATE TABLE IF NOT EXISTS template_drafts (
    todo_id INTEGER NOT NULL DEFAULT 0,
    batch_id TEXT NOT NULL DEFAULT '',
    roomid TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT 'supplier_group',
    content TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (todo_id, target_type)
);

-- 合并模板按批次保存；todo_id=0 不能作为全局唯一键。
CREATE TABLE IF NOT EXISTS batch_template_drafts (
    batch_id TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT 'supplier_group',
    roomid TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, target_type)
);

-- 模板复制/实际发送回流凭证
CREATE TABLE IF NOT EXISTS template_copies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    todo_id INTEGER NOT NULL DEFAULT 0,
    batch_id TEXT NOT NULL DEFAULT '',
    roomid TEXT NOT NULL DEFAULT '',
    target_type TEXT NOT NULL DEFAULT 'supplier_group',
    content TEXT NOT NULL,
    baseline_seq INTEGER NOT NULL DEFAULT 0,
    copied_by TEXT NOT NULL DEFAULT '',
    copied_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'copied'
);

CREATE INDEX IF NOT EXISTS idx_template_copies_todo ON template_copies(todo_id, status);
CREATE INDEX IF NOT EXISTS idx_template_copies_batch ON template_copies(batch_id, status);

-- 运营只在库存和补货都不足 50 时做一次是否整理决定。
CREATE TABLE IF NOT EXISTS zero_stock_reviews (
    batch_id TEXT COLLATE NOCASE PRIMARY KEY,
    skus_json TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'pending' CHECK(decision IN ('pending','has_plan','no_plan')),
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS zero_stock_history (
    id INTEGER PRIMARY KEY,
    batch_id TEXT COLLATE NOCASE NOT NULL,
    skus_json TEXT NOT NULL,
    decision TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operations_decisions (
    batch_id TEXT PRIMARY KEY,
    decision TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS archive_reviews (
    batch_id TEXT PRIMARY KEY,
    decision TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

-- 批次交付状态：两个独立出口各自记状态
--   网盘：云端连不到内网（\\192.0.2.42），由数据组上传后手工标记
--   六表：由系统写入（连接器），写完回写状态
CREATE TABLE IF NOT EXISTS batch_archive (
    batch_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending',
    kdocs_status TEXT NOT NULL DEFAULT 'pending',
    file_count INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_groups_supplier ON supplier_groups(supplier_code);

-- 金山六表待写入行：每批每个 SKU 一行，存结构化字段值，供前端「一键复制」用
CREATE TABLE IF NOT EXISTS kdocs_rows (
    batch_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, sku)
);

CREATE INDEX IF NOT EXISTS idx_kdocs_batch ON kdocs_rows(batch_id);
"""


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password: str, salt: str) -> str:
    """PBKDF2-SHA256, 20 万次迭代。标准库实现，避免引入额外依赖。"""
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000)
    return digest.hex()



def looks_like_code(value: str | None) -> bool:
    """纯 ASCII 字母数字/下划线（如 VGLOT、VDBW、WKBZ）视为缩写，不当中文名用。"""
    if not value:
        return True
    s = str(value).strip()
    if not s:
        return True
    if len(s) > 24:
        return False
    return all(ord(ch) < 128 for ch in s)


def pick_group_display_name(group_name, alias_name, supplier_name, supplier_code, roomid) -> str:
    """群列表展示名：**缩写表里人工确认的简短中文名优先**，其次真实群名。

    为什么不优先群名：供应商/开发会在群里改群名，而且常写成公司全名
    （如「东莞市安哲罗电器科技有限公司&多」，撞 30 字符上限被截断），
    显示出来又长又断；缩写表里的「安哲罗」是人确认过的简短叫法，更适合当标题。
    群名仍保留在库里，作为兜底和溯源。

    优先级：缩写表中文名（非缩写）→ 真实群名（非缩写）→ 供应商中文名（非缩写）
            → 真实群名原值 → 缩写表原值 → 供应商原名 → 群 roomid 前 12 位。
    """
    candidates = [alias_name, group_name, supplier_name]
    for cand in candidates:
        if cand and not looks_like_code(cand):
            return str(cand)
    for cand in candidates:
        if cand:
            return str(cand)
    if supplier_code and not looks_like_code(supplier_code):
        return str(supplier_code)
    return "群 " + str(roomid or "")[:12]


class Store:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
            # 老库补列（batch_registry 后加 status/completed_at）
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(batch_registry)").fetchall()}
                if "status" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
                if "completed_at" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN completed_at TEXT NOT NULL DEFAULT ''")
                if "distribution" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN distribution TEXT NOT NULL DEFAULT ''")
                if "archived_flag" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN archived_flag TEXT NOT NULL DEFAULT ''")
                if "file_audit" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN file_audit TEXT NOT NULL DEFAULT ''")
                if "ask_cache" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN ask_cache TEXT NOT NULL DEFAULT ''")
                if "report_cache" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN report_cache TEXT NOT NULL DEFAULT ''")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS intake_audit ("
                    " file_path TEXT PRIMARY KEY,"
                    " name TEXT NOT NULL DEFAULT '',"
                    " kind TEXT NOT NULL DEFAULT '',"
                    " status TEXT NOT NULL DEFAULT '',"
                    " issues TEXT NOT NULL DEFAULT '',"
                    " actions TEXT NOT NULL DEFAULT '',"
                    " width INTEGER NOT NULL DEFAULT 0,"
                    " height INTEGER NOT NULL DEFAULT 0,"
                    " mtime INTEGER NOT NULL DEFAULT 0,"
                    " size INTEGER NOT NULL DEFAULT 0,"
                    " ai_final TEXT NOT NULL DEFAULT '',"
                    " ai_status TEXT NOT NULL DEFAULT '',"
                    " batch_id TEXT NOT NULL DEFAULT '',"
                    " updated_at TEXT NOT NULL DEFAULT ''"
                    ")"
                )
                try:
                    _iacols = [r[1] for r in conn.execute("PRAGMA table_info(intake_audit)")]
                    if _iacols and "batch_id" not in _iacols:
                        conn.execute("ALTER TABLE intake_audit ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''")
                except Exception:
                    pass
                if "ai_files" not in cols:
                    conn.execute("ALTER TABLE batch_registry ADD COLUMN ai_files TEXT NOT NULL DEFAULT ''")
            except Exception:
                pass

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """轻量迁移：给老库补列。新库执行时无副作用。"""
        cols = {row[1] for row in conn.execute("PRAGMA table_info(todos)")}
        if "roomid" not in cols:
            conn.execute("ALTER TABLE todos ADD COLUMN roomid TEXT NOT NULL DEFAULT ''")
        # 人工改派岗位后要锁定，否则每小时自算按规则重算 role 会把人的决定冲掉
        if "role_locked" not in cols:
            conn.execute("ALTER TABLE todos ADD COLUMN role_locked INTEGER NOT NULL DEFAULT 0")
        # batch_archive 早期只有网盘状态，后来加了六表写入状态
        arch_cols = {row[1] for row in conn.execute("PRAGMA table_info(batch_archive)")}
        if arch_cols and "kdocs_status" not in arch_cols:
            conn.execute(
                "ALTER TABLE batch_archive ADD COLUMN kdocs_status TEXT NOT NULL DEFAULT 'pending'"
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_todos_roomid ON todos(roomid)")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=15)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn

    # ---------- 账号 ----------

    def ensure_admin(self, username: str, password: str, display_name: str = "管理员") -> bool:
        """首次启动时建一个管理员；已存在则不动，避免覆盖改过的密码。"""
        with self._conn() as conn:
            row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
            if row:
                return False
            salt = secrets.token_hex(16)
            conn.execute(
                "INSERT INTO users (username, display_name, password_hash, salt, role, status, created_at, approved_at, approved_by)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (username, display_name, hash_password(password, salt), salt, "admin", "active", now(), now(), "system"),
            )
            return True

    def register(self, username: str, password: str, display_name: str, role: str) -> dict[str, Any]:
        username = username.strip()
        display_name = (display_name or "").strip()
        if len(username) < 3:
            return {"ok": False, "error": "账号至少 3 个字符"}
        if len(password) < 6:
            return {"ok": False, "error": "密码至少 6 位"}
        if role not in ROLES:
            return {"ok": False, "error": "岗位只能是开发、运营、数据"}
        if not display_name:
            return {"ok": False, "error": "请填写姓名"}
        salt = secrets.token_hex(16)
        try:
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO users (username, display_name, password_hash, salt, role, status, created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (username, display_name, hash_password(password, salt), salt, role, "pending", now()),
                )
        except sqlite3.IntegrityError:
            return {"ok": False, "error": "这个账号已被注册"}
        return {"ok": True, "status": "pending", "message": "注册成功，等管理员批准后即可登录"}

    def login(self, username: str, password: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
            if not row:
                return {"ok": False, "error": "账号或密码不对"}
            if hash_password(password, row["salt"]) != row["password_hash"]:
                return {"ok": False, "error": "账号或密码不对"}
            if row["status"] == "pending":
                return {"ok": False, "error": "账号还在等管理员批准"}
            if row["status"] == "rejected":
                return {"ok": False, "error": "账号申请被拒绝，请联系管理员"}
            token = secrets.token_urlsafe(32)
            expires = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 7 * 86400))
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                (token, row["id"], now(), expires),
            )
            conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (now(), row["id"]))
            return {
                "ok": True,
                "token": token,
                "user": {
                    "id": row["id"],
                    "username": row["username"],
                    "display_name": row["display_name"],
                    "role": row["role"],
                    "role_label": ROLE_LABELS.get(row["role"], row["role"]),
                },
            }

    def user_by_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id"
                " WHERE s.token = ? AND s.expires_at > ?",
                (token, now()),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "role_label": ROLE_LABELS.get(row["role"], row["role"]),
        }

    def logout(self, token: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    def pending_users(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, username, display_name, role, status, created_at FROM users"
                " WHERE status = 'pending' ORDER BY created_at"
            ).fetchall()
        return [dict(r, role_label=ROLE_LABELS.get(r["role"], r["role"])) for r in rows]

    def all_users(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, username, display_name, role, status, created_at, approved_at, last_login"
                " FROM users WHERE role != 'admin' ORDER BY status, created_at"
            ).fetchall()
        return [dict(r, role_label=ROLE_LABELS.get(r["role"], r["role"])) for r in rows]

    def set_user_status(self, user_id: int, status: str, admin_name: str) -> bool:
        if status not in ("active", "rejected"):
            return False
        with self._conn() as conn:
            conn.execute(
                "UPDATE users SET status = ?, approved_at = ?, approved_by = ? WHERE id = ?",
                (status, now(), admin_name, user_id),
            )
        return True

    # ---------- 供应商群 ----------

    def upsert_batch_registry(self, rows: list[dict[str, Any]]) -> int:
        """登记批次档案（群 ↔ 供应商缩写 ↔ 批次编号）。

        只补空缺、只前移最近出现时间，不覆盖已有供应商缩写/群名（人工/规则修过的优先）。
        返回新增批次数量。
        """
        if not rows:
            return 0
        added = 0
        with self._conn() as conn:
            for row in rows:
                batch_id = str(row.get("batch_id") or "").strip().upper()
                if not batch_id:
                    continue
                code = str(row.get("supplier_code") or "").strip().upper()
                roomid = str(row.get("roomid") or "").strip()
                msgtime = int(row.get("msgtime") or 0)
                last_seen = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(msgtime / 1000)) if msgtime > 1e12 else str(row.get("msgtime") or "")
                source_text = str(row.get("text") or "")[:200]
                now = time.strftime("%Y-%m-%d %H:%M:%S")
                cur = conn.execute("SELECT batch_id, supplier_code, roomid, first_seen FROM batch_registry WHERE batch_id = ?", (batch_id,)).fetchone()
                if cur is None:
                    conn.execute(
                        "INSERT INTO batch_registry (batch_id, supplier_code, roomid, group_name, first_seen, last_seen, source_text, updated_at)"
                        " VALUES (?, ?, ?, '', ?, ?, ?, ?)",
                        (batch_id, code, roomid, last_seen, last_seen, source_text, now),
                    )
                    added += 1
                else:
                    sets, args = [], []
                    if code and not str(cur["supplier_code"] or "").strip():
                        sets.append("supplier_code = ?")
                        args.append(code)
                    if roomid and not str(cur["roomid"] or "").strip():
                        sets.append("roomid = ?")
                        args.append(roomid)
                    if last_seen and last_seen > str(cur["first_seen"] or ""):
                        sets.append("last_seen = ?")
                        args.append(last_seen)
                    if sets:
                        sets.append("updated_at = ?")
                        args.append(now)
                        args.append(batch_id)
                        conn.execute(
                            "UPDATE batch_registry SET " + ", ".join(sets) + " WHERE batch_id = ?", args
                        )
        return added

    def set_batch_distribution(self, batch_id: str, distribution: str) -> bool:
        """手工补录批次的分销类型（一部分销/二部分销）。"""
        bid = str(batch_id or "").strip().upper()
        dist = str(distribution or "").strip()
        if not bid or dist not in ("一部分销", "二部分销"):
            return False
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE batch_registry SET distribution = ?, updated_at = ? WHERE batch_id = ?",
                (dist, now, bid),
            )
            return cur.rowcount > 0

    def get_finish_cache(self, batch_id: str) -> dict[str, Any]:
        """读批次持久化的完成汇报缓存（点一次生成后复用，避免连点堆请求）。"""
        import json as _json

        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT report_cache FROM batch_registry WHERE batch_id = ?",
                    (str(batch_id or "").upper(),),
                ).fetchone()
                if row and row[0]:
                    return _json.loads(str(row[0]))
        except Exception:
            pass
        return {}

    def set_finish_cache(self, batch_id: str, payload: dict[str, Any]) -> bool:
        """写完成汇报缓存：只存展示所需字段，带生成时间。"""
        import json as _json

        bid = str(batch_id or "").upper()
        if not bid:
            return False
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        keep = {k: payload.get(k) for k in ("text", "format", "warnings", "images", "batch_id")}
        keep["generated_at"] = now
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE batch_registry SET report_cache = ?, updated_at = ? WHERE batch_id = ?",
                (_json.dumps(keep, ensure_ascii=False), now, bid),
            )
            return cur.rowcount > 0

    def get_ask_cache(self, batch_id: str) -> dict[str, Any]:
        """读批次持久化的追问缓存：{ts, summary, source_hash}。"""
        import json as _json

        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT ask_cache FROM batch_registry WHERE batch_id = ?", (str(batch_id or "").upper(),)
                ).fetchone()
                if row and row[0]:
                    return _json.loads(str(row[0]))
        except Exception:
            pass
        return {}

    def set_ask_cache(self, batch_id: str, data: dict[str, Any]) -> bool:
        """写批次持久化的追问缓存（全量跑一次后，增量只看 source_hash）。"""
        import json as _json

        bid = str(batch_id or "").upper()
        if not bid:
            return False
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE batch_registry SET ask_cache = ?, updated_at = ? WHERE batch_id = ?",
                (_json.dumps(data, ensure_ascii=False), now, bid),
            )
            return cur.rowcount > 0

    def set_archived_flag(self, batch_id: str, flag: str) -> bool:
        """标记批次在「已处理批次」里的去留（restored = 已还原回工作流）。"""
        bid = str(batch_id or "").strip().upper()
        if not bid:
            return False
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE batch_registry SET archived_flag = ?, updated_at = ? WHERE batch_id = ?",
                (str(flag or ""), now, bid),
            )
            return cur.rowcount > 0

    def set_batch_status(self, batch_id: str, status: str) -> bool:
        """设置批次阶段（active / ready_for_upload / uploaded / audited）。"""
        bid = str(batch_id or "").strip().upper()
        if not bid or not status:
            return False
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE batch_registry SET status = ?, completed_at = ?, updated_at = ? WHERE batch_id = ?",
                (status, now if status == "ready_for_upload" else "", now, bid),
            )
            return cur.rowcount > 0

    def list_batch_registry(self) -> list[dict[str, Any]]:
        """全部批次档案，附带该批次的未完成待办数。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT r.batch_id, r.supplier_code, r.roomid, r.group_name, r.first_seen, r.last_seen,"
                " r.status, r.completed_at, r.distribution, r.archived_flag, r.file_audit, r.ask_cache, r.ai_files,"
                " (SELECT COUNT(*) FROM todos t WHERE t.batch_id = r.batch_id AND t.status = 'open') AS open_count"
                " FROM batch_registry r ORDER BY r.last_seen DESC, r.batch_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_group(
        self,
        roomid: str,
        group_name: str = "",
        supplier_code: str = "",
        supplier_name: str = "",
        source: str = "auto",
        last_msg_at: int = 0,
    ) -> None:
        """登记或更新一个供应商群。

        已存在时只补空缺字段，不覆盖人工修正过的群名/供应商名——
        自动识别可能猜错，人工改过的值优先级更高。
        """
        roomid = str(roomid or "").strip()
        if not roomid:
            return
        # 群名是开发建群时写的供应商线索（苏州水源@示例企业、示例企业&PMZV广东企盟）。
        # 只有一处能拿到群名时，用它反推供应商名/代码，省得人工再填一遍。
        if group_name and (not supplier_name or not supplier_code):
            try:
                from .group_name import parse_group_name

                parsed = parse_group_name(group_name)
                supplier_name = supplier_name or str(parsed.get("supplier_name") or "")
                supplier_code = supplier_code or str(parsed.get("supplier_code") or "")
            except Exception:
                pass
        ts = now()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM supplier_groups WHERE roomid = ?", (roomid,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO supplier_groups"
                    " (roomid, group_name, supplier_code, supplier_name, source, last_msg_at, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (roomid, group_name, supplier_code, supplier_name, source, int(last_msg_at or 0), ts, ts),
                )
                return
            conn.execute(
                "UPDATE supplier_groups SET group_name=?, supplier_code=?, supplier_name=?,"
                " last_msg_at=MAX(last_msg_at, ?), updated_at=? WHERE roomid=?",
                (
                    row["group_name"] or group_name,
                    row["supplier_code"] or supplier_code,
                    row["supplier_name"] or supplier_name,
                    int(last_msg_at or 0),
                    ts,
                    roomid,
                ),
            )

    def update_group(
        self,
        roomid: str,
        group_name: str | None = None,
        supplier_code: str | None = None,
        supplier_name: str | None = None,
    ) -> bool:
        """人工修正群档案（强制覆盖，且把 source 标成 manual）。

        与 upsert_group 的区别：那个只补空缺，防止自动识别覆盖人工结果；
        这个是人的明确修改，必须生效。人工改过之后 source=manual，
        以后自动登记仍然只补空缺，不会把人的修改冲掉。
        """
        sets: list[str] = []
        args: list[Any] = []
        for col, val in (
            ("group_name", group_name),
            ("supplier_code", supplier_code),
            ("supplier_name", supplier_name),
        ):
            if val is not None:
                sets.append(f"{col} = ?")
                args.append(str(val).strip())
        if not sets:
            return False
        sets.append("source = ?")
        args.append("manual")
        sets.append("updated_at = ?")
        args.append(now())
        args.append(str(roomid))
        with self._conn() as conn:
            cur = conn.execute(
                f"UPDATE supplier_groups SET {', '.join(sets)} WHERE roomid = ?", args
            )
            return cur.rowcount > 0

    def list_groups(self, role: str | None = None) -> list[dict[str, Any]]:
        """群列表，每群带上未完成待办数与总数。按最近活跃倒序。

        role 非空时只统计该岗位的待办数，与群详情页的过滤保持一致，
        否则会出现「列表显示 3 条、点进去一条都没有」。
        """
        role_clause = " AND t.role = :role" if role else ""
        sql = f"""
        SELECT g.roomid, g.group_name, g.supplier_code, g.supplier_name, g.status,
               g.last_msg_at, g.source, g.updated_at,
               a.supplier_name AS alias_name,
               (SELECT COUNT(*) FROM todos t WHERE t.roomid = g.roomid
                  AND t.status = 'open'{role_clause}) AS open_count,
               (SELECT COUNT(*) FROM todos t WHERE t.roomid = g.roomid{role_clause}) AS total_count
        FROM supplier_groups g
        LEFT JOIN supplier_aliases a
               ON g.supplier_code != '' AND a.supplier_code = g.supplier_code
        WHERE g.status != 'archived'
        ORDER BY g.last_msg_at DESC, g.roomid
        """
        params = {"role": role} if role else {}
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["display_name"] = pick_group_display_name(
                item.get("group_name"),
                item.get("alias_name"),
                item.get("supplier_name"),
                item.get("supplier_code"),
                item.get("roomid"),
            )
            out.append(item)
        return out

    def get_group(self, roomid: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM supplier_groups WHERE roomid = ?", (roomid,)).fetchone()
        return dict(row) if row else None

    def group_todos(self, roomid: str, status: str = "open") -> list[dict[str, Any]]:
        """某个群下的待办。"""
        sql = "SELECT * FROM todos WHERE roomid = ?"
        args: list[Any] = [str(roomid)]
        if status != "all":
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY id"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["evidence"] = json.loads(item.get("evidence") or "[]")
            except ValueError:
                item["evidence"] = []
            item["role_label"] = ROLE_LABELS.get(item["role"], item["role"])
            out.append(item)
        return out

    # ---------- 供应商缩写 ↔ 中文名称 ----------

    def get_alias(self, supplier_code: str) -> dict[str, Any] | None:
        code = str(supplier_code or "").strip().upper()
        if not code:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM supplier_aliases WHERE supplier_code=?",
                               (code,)).fetchone()
            return dict(row) if row else None

    def set_alias(self, supplier_code: str, supplier_name: str, *,
                  source: str = "developer", note: str = "") -> str:
        """写入/更新缩写对照。同缩写出现不同名称时保留旧的、记 note，等人工决定。"""
        code = str(supplier_code or "").strip().upper()
        name = str(supplier_name or "").strip()
        if not code or not name:
            raise ValueError("缩写和名称都不能为空")
        ts = now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT supplier_name FROM supplier_aliases WHERE supplier_code=?",
                               (code,)).fetchone()
            if old and str(old["supplier_name"]) != name:
                name = str(old["supplier_name"])
                note = (note + "；" if note else "") + "开发另说为不同名称，保留原值待人工确认"
            conn.execute(
                "INSERT INTO supplier_aliases (supplier_code, supplier_name, source, note,"
                " updated_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(supplier_code) DO UPDATE SET supplier_name=excluded.supplier_name,"
                " source=excluded.source, note=excluded.note, updated_at=excluded.updated_at",
                (code, name, source, note, ts))
            # 群档案可能先于别名被发现。保存人工确认的名称后，补齐
            # 代码相同或群名已包含该代码/名称的空字段；已有人工值不覆盖。
            conn.execute(
                "UPDATE supplier_groups SET "
                "supplier_code=CASE WHEN trim(coalesce(supplier_code,''))='' THEN ? ELSE supplier_code END, "
                "supplier_name=CASE WHEN trim(coalesce(supplier_name,''))='' THEN ? ELSE supplier_name END, "
                "updated_at=? WHERE "
                "upper(trim(coalesce(supplier_code,'')))=? OR "
                "instr(upper(coalesce(group_name,'')), upper(?))>0 OR "
                "instr(upper(coalesce(group_name,'')), upper(?))>0",
                (code, name, ts, code, code, name),
            )
        return name

    def list_aliases(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM supplier_aliases ORDER BY supplier_code")]

    def supplier_alias_directory(self) -> dict[str, list[dict[str, Any]]]:
        with self._conn() as conn:
            aliases = {r["supplier_code"].upper(): dict(r) for r in conn.execute(
                "SELECT * FROM supplier_aliases ORDER BY supplier_code")}
            batches = conn.execute("""
                WITH batches(batch_id) AS (
                    SELECT upper(trim(batch_id)) FROM batch_registry
                    UNION SELECT upper(trim(batch_id)) FROM batch_intake
                    UNION SELECT upper(trim(batch_id)) FROM todos WHERE status IN ('open','done')
                )
                SELECT b.batch_id, coalesce(nullif(i.supplier_code,''),r.supplier_code,'') AS code,
                       i.supplier_name AS intake_name
                FROM batches b
                LEFT JOIN batch_registry r ON r.batch_id=b.batch_id COLLATE NOCASE
                LEFT JOIN batch_intake i ON i.batch_id=b.batch_id COLLATE NOCASE
                WHERE b.batch_id<>'' AND b.batch_id NOT LIKE 'UNASSIGNED%'
                ORDER BY b.batch_id DESC
            """).fetchall()
        batch_ids: dict[str, list[str]] = {}
        intake_names: dict[str, set[str]] = {}
        for row in batches:
            bid = row["batch_id"]
            code = str(row["code"]).strip().upper()
            if not code:
                # Older tasks may predate the registry and only have a batch number.
                match = re.fullmatch(r"([A-Z]{2,})\d[A-Z0-9_-]*", bid)
                if not match:
                    continue
                code = match[1]
            batch_ids.setdefault(code, []).append(bid)
            if row["intake_name"]:
                intake_names.setdefault(code, set()).add(row["intake_name"])
        missing = []
        for code, ids in sorted(batch_ids.items()):
            names = intake_names.get(code, set())
            if code not in aliases and len(names) == 1:
                aliases[code] = {"supplier_code": code, "supplier_name": next(iter(names)),
                                 "source": "batch_intake", "note": "批次已确认的供应商名称"}
            if code in aliases:
                aliases[code]["batch_ids"] = ids
            else:
                missing.append({"supplier_code": code, "batch_id": ids[0], "batch_ids": ids})
        return {"aliases": [aliases[code] for code in sorted(aliases)], "missing": missing}

    def replace_kdocs_rows(self, batch_id: str, rows: list[dict[str, Any]]) -> int:
        """覆盖某批次的待写入行。每行是 {sku, fields: {字段名: 值}}。"""
        bid = str(batch_id or "")
        if not bid:
            return 0
        ts = now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._stock_blocked_in(conn, bid):
                return 0
            conn.execute("DELETE FROM kdocs_rows WHERE batch_id = ?", (bid,))
            for idx, item in enumerate(rows):
                conn.execute(
                    "INSERT OR REPLACE INTO kdocs_rows (batch_id, sku, seq, payload, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (
                        bid,
                        str(item.get("sku") or ""),
                        idx,
                        json.dumps(item.get("fields") or {}, ensure_ascii=False),
                        ts,
                    ),
                )
        return len(rows)

    def kdocs_rows(self, batch_id: str) -> list[dict[str, Any]]:
        """取某批次的待写入行，按顺序返回 [{sku, fields}]。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT sku, payload FROM kdocs_rows WHERE batch_id = ? COLLATE NOCASE "
                "AND NOT EXISTS (SELECT 1 FROM zero_stock_reviews z WHERE z.batch_id=kdocs_rows.batch_id "
                "AND z.decision!='has_plan') ORDER BY seq", (str(batch_id).strip(),)
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                fields = json.loads(r["payload"] or "{}")
            except ValueError:
                fields = {}
            out.append({"sku": r["sku"], "fields": fields})
        return out

    def prune_kdocs_rows(self, keep_batches: set[str]) -> int:
        """删除不在给定批次集合里的待写入行，清掉历史内部群批次留下的脏数据。"""
        keep = {str(b) for b in (keep_batches or set())}
        if not keep:
            with self._conn() as conn:
                cur = conn.execute("DELETE FROM kdocs_rows WHERE batch_id COLLATE NOCASE NOT IN (SELECT batch_id FROM zero_stock_reviews)")
                return int(cur.rowcount)
        marks = ",".join("?" * len(keep))
        with self._conn() as conn:
            cur = conn.execute(
                f"DELETE FROM kdocs_rows WHERE batch_id NOT IN ({marks}) AND batch_id COLLATE NOCASE NOT IN "
                "(SELECT batch_id FROM zero_stock_reviews)", tuple(keep))
            return int(cur.rowcount)

    # ---------- 待办 ----------

    def replace_todos(self, items: list[dict[str, Any]]) -> int:
        """按 source 增量同步待办：存在则原地更新，不存在才插入，多余的删除。

        为什么不能 DELETE 重建：todos 的 id 是自增的，每次重建都会换一批新 id，
        而 execute_dialog（智能体对话记录）是按 todo_id 关联的——重建一次，
        历史对话就变成孤儿，员工下次打开同一条待办看不到之前的问答。
        改成原地更新后 id 稳定，对话记录自然跟着待办走。
        """
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            held = {r[0] for r in conn.execute("SELECT batch_id FROM zero_stock_reviews WHERE decision!='has_plan'")}
            existing = {
                r["source"]: dict(r)
                for r in conn.execute("SELECT id, source, status, batch_id, role_locked FROM todos").fetchall()
            }
            skipped_batches = {
                str(r["batch_id"])
                for r in conn.execute("SELECT batch_id FROM operations_decisions WHERE decision='skip'").fetchall()
            }
            keep_ids: set[int] = set()
            for item in items:
                src = str(item.get("source") or "")
                if str(item.get("batch_id") or "").strip().upper() in held or src.startswith("zero_stock:"):
                    continue
                values = (
                    str(item.get("batch_id") or ""),
                    str(item.get("roomid") or ""),
                    str(item.get("sku") or ""),
                    str(item.get("role") or "data"),
                    str(item.get("title") or ""),
                    str(item.get("detail") or ""),
                    json.dumps(item.get("evidence") or [], ensure_ascii=False),
                )
                prev = existing.get(src)
                if prev:
                    # 原地更新：id / status / 处理人 / 备注全部保留。
                    # role 若被人工改派过（role_locked=1），继续沿用人工值，
                    # 否则按本轮规则重算——否则数据组刚接手的活下一小时又被推回开发。
                    if int(prev.get("role_locked") or 0) == 1:
                        conn.execute(
                            "UPDATE todos SET batch_id=?, roomid=?, sku=?, title=?, detail=?,"
                            " evidence=? WHERE id=?",
                            (
                                values[0], values[1], values[2],
                                values[4], values[5], values[6], prev["id"],
                            ),
                        )
                    else:
                        conn.execute(
                            "UPDATE todos SET batch_id=?, roomid=?, sku=?, role=?, title=?, detail=?,"
                            " evidence=? WHERE id=?",
                            values + (prev["id"],),
                        )
                    if values[0] in skipped_batches and values[3] in {"data", "developer"}:
                        conn.execute(
                            "UPDATE todos SET status='rejected', handled_by=?, handled_at=?, note=? WHERE id=? AND status='open'",
                            ("运营（已确认不整理）", now(), "运营确认不整理，已停止该批次后续待办", prev["id"]),
                        )
                    keep_ids.add(prev["id"])
                else:
                    initial_status = "rejected" if values[0] in skipped_batches and values[3] in {"data", "developer"} else "open"
                    initial_note = "运营确认不整理，已停止该批次后续待办" if initial_status == "rejected" else ""
                    cur = conn.execute(
                        "INSERT INTO todos (batch_id, roomid, sku, role, title, detail, evidence,"
                        " source, status, note, handled_by, handled_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        values + (src, initial_status, initial_note,
                                  "运营（已确认不整理）" if initial_status == "rejected" else None,
                                  now() if initial_status == "rejected" else None, now()),
                    )
                    keep_ids.add(int(cur.lastrowid))
            # 本轮不存在的老待办才删除；如果它有人工复制记录，且归档里
            # 先出现了模板消息、随后又出现供应商回复，则保留为已完成审计项。
            stale = [rid for rid in existing.values() if rid["id"] not in keep_ids and rid["batch_id"] not in held and not str(rid.get("source") or "").startswith(("archive_review:", "archive_fix:", "zero_stock:"))]
            for row in stale:
                if str(row.get("status") or "") == "open" and self._apply_template_completion(conn, row):
                    keep_ids.add(row["id"])
                    continue
                conn.execute("DELETE FROM todos WHERE id = ?", (row["id"],))
        return len(items)

    @staticmethod
    def _zero_stock_record(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["skus"] = json.loads(data.pop("skus_json"))
        return data

    def zero_stock_batches(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            records = [self._zero_stock_record(row) for row in conn.execute(
                "SELECT * FROM zero_stock_reviews ORDER BY (decision='pending') DESC, batch_id"
            )]
            history = {}
            for row in conn.execute("SELECT * FROM zero_stock_history ORDER BY id DESC"):
                history.setdefault(row["batch_id"], []).append(self._zero_stock_record(row))
            for record in records:
                record["history"] = history.get(record["batch_id"], [])
        return records

    def zero_stock_batch(self, batch_id: str) -> dict[str, Any] | None:
        batch_id = str(batch_id or "").strip().upper()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM zero_stock_reviews WHERE batch_id=?", (batch_id,)).fetchone()
            if row is None:
                return None
            record = self._zero_stock_record(row)
            record["history"] = [self._zero_stock_record(h) for h in conn.execute(
                "SELECT * FROM zero_stock_history WHERE batch_id=? ORDER BY id DESC", (batch_id,))]
        return record

    def zero_stock_blocked(self, batch_id: str) -> bool:
        with self._conn() as conn:
            return self._stock_blocked_in(conn, batch_id)

    def allowed_stock_rows(self, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        held = {r["batch_id"] for r in self.zero_stock_batches() if r["decision"] != "has_plan"}
        return [r for r in rows if str(r.get("batch_id") or "").strip().upper() not in held]

    @staticmethod
    def _stock_blocked_in(conn: sqlite3.Connection, batch_id: str) -> bool:
        return bool(conn.execute("SELECT 1 FROM zero_stock_reviews WHERE batch_id=? AND decision!='has_plan'",
                                 (str(batch_id or "").strip().upper(),)).fetchone())

    def register_zero_stock(self, batch_id: str, skus: list[str]) -> dict[str, Any]:
        batch_id = str(batch_id or "").strip().upper()
        skus = sorted({str(s).strip().upper() for s in skus if str(s or "").strip()})
        if not batch_id or not skus:
            raise ValueError("需要批次和零库存证据")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM zero_stock_reviews WHERE batch_id=?", (batch_id,)).fetchone()
            selection = conn.execute("SELECT fingerprint FROM batch_developer_roster_selections WHERE batch_id=?", (batch_id,)).fetchone()
            if selection:
                fingerprint=selection["fingerprint"]
                allowed={r[0] for r in conn.execute("SELECT sku_sha256 FROM batch_developer_roster_memberships WHERE batch_id=? AND fingerprint=?",(batch_id,fingerprint))}
                skus=[s for s in skus if self._roster_member_hash(fingerprint,s) in allowed]
                if not skus:
                    return self._zero_stock_record(row) if row else {}
            merged = sorted(set(skus) | (set(json.loads(row["skus_json"])) if row else set()))
            if row and row["decision"] == "has_plan" and set(skus) - set(json.loads(row["skus_json"])):
                # The recorded plan covered the previous SKU set only.
                conn.execute("UPDATE zero_stock_reviews SET decision='pending',decided_by='',decided_at='',note='' "
                             "WHERE batch_id=?", (batch_id,))
                row = None
            conn.execute("INSERT INTO zero_stock_reviews(batch_id, skus_json) VALUES (?,?) "
                         "ON CONFLICT(batch_id) DO UPDATE SET skus_json=excluded.skus_json",
                         (batch_id, json.dumps(merged, ensure_ascii=False)))
            if not row or row["decision"] != "has_plan":
                conn.execute("UPDATE todos SET status='stock_hold' WHERE batch_id=? AND status='open' AND source!=?",
                             (batch_id, "zero_stock:"+batch_id))
            if not row or row["decision"] == "pending":
                source = "zero_stock:" + batch_id
                detail = "库存为 0：" + "、".join(merged) + "。运营确认有补货计划后继续，无计划则数据组停止整理整批。"
                existing = conn.execute("SELECT id FROM todos WHERE source=?", (source,)).fetchone()
                if existing:
                    conn.execute("UPDATE todos SET role='operations', status='open', detail=? WHERE source=?", (detail, source))
                else:
                    conn.execute("INSERT INTO todos(batch_id,role,title,detail,source,status,created_at) "
                                 "VALUES (?,'operations','零库存：运营确认补货计划',?,?,'open',?)",
                                 (batch_id, detail, source, now()))
            row = conn.execute("SELECT * FROM zero_stock_reviews WHERE batch_id=?", (batch_id,)).fetchone()
        return self._zero_stock_record(row)

    def set_zero_stock_decision(self, batch_id: str, decision: str, decided_by: str, note: str = "",
                                *, expected_skus: list[str] | None = None) -> dict[str, Any]:
        batch_id = str(batch_id or "").strip().upper()
        if decision not in {"has_plan", "no_plan"} or not str(decided_by).strip():
            raise ValueError("请由运营明确确认有无补货计划")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM zero_stock_reviews WHERE batch_id=?", (batch_id,)).fetchone()
            if row is None:
                raise ValueError("该批次没有已登记的零库存记录")
            if expected_skus is not None and set(expected_skus) != set(json.loads(row["skus_json"])):
                raise ValueError("零库存 SKU 清单已更新，请刷新核对后再确认")
            if row["decision"] == decision:
                return self._zero_stock_record(row)
            if row["decision"] != "pending":
                raise ValueError("该批次已有运营确认结果")
            ts = now()
            conn.execute("INSERT INTO zero_stock_history(batch_id,skus_json,decision,decided_by,decided_at,note) "
                         "VALUES (?,?,?,?,?,?)", (batch_id, row["skus_json"], decision, str(decided_by), ts, str(note or "")[:1000]))
            conn.execute("UPDATE zero_stock_reviews SET decision=?,decided_by=?,decided_at=?,note=? WHERE batch_id=?",
                         (decision, str(decided_by), ts, str(note or "")[:1000], batch_id))
            if decision == "no_plan":
                conn.execute("UPDATE todos SET status='rejected',handled_by=?,handled_at=?,note=? "
                             "WHERE batch_id=? AND status IN ('stock_hold','open')",
                             (str(decided_by), ts, "运营确认无补货计划，整批不整理", batch_id))
            else:
                conn.execute("UPDATE todos SET status='open' WHERE batch_id=? AND status='stock_hold'", (batch_id,))
            conn.execute("UPDATE todos SET status='done', handled_by=?,handled_at=?,note=? WHERE source=?",
                         (str(decided_by), ts, "有补货计划" if decision=="has_plan" else "无补货计划，整批不整理",
                          "zero_stock:"+batch_id))
            row = conn.execute("SELECT * FROM zero_stock_reviews WHERE batch_id=?", (batch_id,)).fetchone()
        return self._zero_stock_record(row)

    def operation_decision(self, batch_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM operations_decisions WHERE batch_id=?", (str(batch_id or ""),)
            ).fetchone()
        return dict(row) if row else None

    def set_operation_decision(
        self, batch_id: str, decision: str, decided_by: str, note: str = ""
    ) -> dict[str, Any]:
        bid = str(batch_id or "").strip()
        dec = str(decision or "").strip().lower()
        if not bid or dec not in {"continue", "skip"}:
            raise ValueError("运营决定只能是继续整理或不整理")
        ts = now()
        note_text = str(note or "").strip()[:1000]
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM zero_stock_reviews WHERE batch_id=?", (bid,)).fetchone():
                raise ValueError("零库存批次请使用运营补货确认")
            conn.execute(
                "INSERT INTO operations_decisions(batch_id,decision,decided_by,decided_at,note)"
                " VALUES (?,?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
                "decision=excluded.decision, decided_by=excluded.decided_by,"
                "decided_at=excluded.decided_at, note=excluded.note",
                (bid, dec, str(decided_by or ""), ts, note_text),
            )
            if dec == "skip":
                conn.execute(
                    "UPDATE todos SET status='rejected', handled_by=?, handled_at=?, note=? "
                    "WHERE batch_id=? AND role IN ('data','developer') AND status='open'",
                    (str(decided_by or ""), ts, "运营确认不整理，已停止该批次后续待办", bid),
                )
            row = conn.execute(
                "SELECT * FROM operations_decisions WHERE batch_id=?", (bid,)
            ).fetchone()
        return dict(row) if row else {}

    def reassign_todo(self, todo_id: int, role: str, *, by: str = "", note: str = "") -> bool:
        """人工改派待办岗位，并锁定 role，避免自算按规则覆盖回去。

        业务场景：收款账号/合作方式这类信息默认由开发私聊取得；开发拿不到时
        转给数据组，由数据在群里向供应商追问。
        """
        role = str(role or "").strip()
        if role not in {"developer", "data", "operations"}:
            return False
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE todos SET role=?, role_locked=1, handled_by=?, note=?"
                " WHERE id=?",
                (role, by or None, note or "", int(todo_id)),
            )
            return cur.rowcount > 0

    def set_archive_status(
        self,
        batch_id: str,
        status: str = "",
        *,
        kdocs_status: str = "",
        file_count: int = 0,
        note: str = "",
        by: str = "",
    ) -> bool:
        """记录网盘/六表交付状态，并维护运营网盘复核待办。"""
        bid = str(batch_id or "").strip()
        status = str(status or "").strip().lower()
        kdocs_status = str(kdocs_status or "").strip().lower()
        if not bid or status not in {"", "pending", "requested", "uploaded", "failed"}:
            return False
        if kdocs_status not in {"", "pending", "written", "failed"}:
            return False
        if not status and not kdocs_status:
            return False
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if self._stock_blocked_in(conn, bid):
                return False
            row = conn.execute(
                "SELECT status, kdocs_status, file_count, note, updated_by FROM batch_archive WHERE batch_id=?",
                (bid,),
            ).fetchone()
            if status == "uploaded" and int(file_count or 0) <= 0:
                status = "failed"
                note = "网盘没有可供检查的文件"
            if not status and row:
                note = row["note"] or note
                by = row["updated_by"] or by
            new_status = status or (row["status"] if row else "pending")
            new_kdocs = kdocs_status or (row["kdocs_status"] if row else "pending")
            new_count = int(file_count or 0) if status else int(row["file_count"] if row else 0)
            conn.execute(
                "INSERT INTO batch_archive (batch_id,status,kdocs_status,file_count,note,updated_by,updated_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
                "status=excluded.status,kdocs_status=excluded.kdocs_status,file_count=excluded.file_count,"
                "note=excluded.note,updated_by=excluded.updated_by,updated_at=excluded.updated_at",
                (bid, new_status, new_kdocs, new_count, note or "", by or "", now()),
            )
            if status == "uploaded" and new_count > 0:
                source = "archive_review:" + bid
                existing = conn.execute("SELECT id,status FROM todos WHERE source=?", (source,)).fetchone()
                detail = f"批次 {bid} 网盘已归档 {new_count} 个文件，请检查本批图片、说明书、认证、文件名和目录是否按资料整理规则整理；确认无误后标记通过，发现问题请退回数据组。"
                if existing is None:
                    conn.execute(
                        "INSERT INTO todos(batch_id,roomid,sku,role,title,detail,evidence,source,status,note,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (bid, "", "", "operations", "网盘资料待运营检查", detail, "[]", source, "open", "", now()),
                    )
                elif row is None or row["status"] != "uploaded":
                    conn.execute(
                        "UPDATE todos SET status='open',detail=?,note='',handled_by=NULL,handled_at=NULL WHERE id=?",
                        (detail, int(existing["id"])),
                    )
                if row is None or row["status"] != "uploaded":
                    conn.execute("DELETE FROM archive_reviews WHERE batch_id=?", (bid,))
                conn.execute(
                    "UPDATE todos SET status='done',handled_by=?,handled_at=?,note=? WHERE source=? AND status='open'",
                    (by or "系统", now(), "已重新上传网盘，待运营复核", "archive_fix:" + bid),
                )
        return True

    def archive_review(self, batch_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM archive_reviews WHERE batch_id=?", (str(batch_id or ""),)).fetchone()
        return dict(row) if row else None

    def set_archive_review(
        self, batch_id: str, decision: str, decided_by: str, note: str = "",
        *, user_id: int, todo_id: int = 0,
    ) -> dict[str, Any]:
        bid = str(batch_id or "").strip()
        dec = str(decision or "").strip().lower()
        reason = str(note or "").strip()[:1000]
        if not bid or dec not in {"approved", "needs_fix"}:
            raise ValueError("请选择检查通过或需要整改")
        if dec == "needs_fix" and not reason:
            raise ValueError("请填写整改原因")
        ts = now()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            todo = conn.execute(
                "SELECT id,status FROM todos WHERE source=? AND batch_id=?",
                ("archive_review:" + bid, bid),
            ).fetchone()
            if not todo or (todo_id and int(todo_id) != int(todo["id"])):
                raise ValueError("该批次没有对应的网盘复核待办")
            arc = conn.execute("SELECT status,file_count FROM batch_archive WHERE batch_id=?", (bid,)).fetchone()
            if todo["status"] != "open" or not arc or arc["status"] != "uploaded" or int(arc["file_count"] or 0) <= 0:
                raise ValueError("请等待本批网盘文件上传成功后再复核")
            conn.execute(
                "INSERT INTO archive_reviews(batch_id,decision,decided_by,decided_at,note) VALUES (?,?,?,?,?) "
                "ON CONFLICT(batch_id) DO UPDATE SET decision=excluded.decision,decided_by=excluded.decided_by,"
                "decided_at=excluded.decided_at,note=excluded.note",
                (bid, dec, str(decided_by or ""), ts, reason),
            )
            caption = "检查通过" if dec == "approved" else "需要整改：" + reason
            conn.execute(
                "UPDATE todos SET status=?,handled_by=?,handled_at=?,note=? WHERE id=?",
                ("done" if dec == "approved" else "open", str(decided_by or ""), ts, caption, int(todo["id"])),
            )
            if dec == "needs_fix":
                fix_source = "archive_fix:" + bid
                detail = "运营退回本批网盘资料：" + reason + "。请按整理规则修正后重新上传网盘。"
                fix = conn.execute("SELECT id FROM todos WHERE source=?", (fix_source,)).fetchone()
                if fix:
                    conn.execute(
                        "UPDATE todos SET status='open',detail=?,note='',handled_by=NULL,handled_at=NULL WHERE id=?",
                        (detail, int(fix["id"])),
                    )
                else:
                    conn.execute(
                        "INSERT INTO todos(batch_id,roomid,sku,role,title,detail,evidence,source,status,note,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (bid, "", "", "data", "网盘资料需整改", detail, "[]", fix_source, "open", "", ts),
                    )
                conn.execute(
                    "UPDATE batch_archive SET status='pending',note=?,updated_at=?,updated_by=? WHERE batch_id=?",
                    (caption, ts, str(decided_by or ""), bid),
                )
            conn.execute(
                "INSERT INTO changes(user_id,kind,target,field,old_value,new_value,path,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (int(user_id), "archive_review", bid, "网盘资料检查", "待运营检查", caption, "批次工作流", ts),
            )
            out = conn.execute("SELECT * FROM archive_reviews WHERE batch_id=?", (bid,)).fetchone()
        return dict(out) if out else {}

    def archive_status(self, batch_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM batch_archive WHERE batch_id = ?", (str(batch_id),)
            ).fetchone()
        if not row:
            return {"batch_id": batch_id, "status": "pending", "kdocs_status": "pending",
                    "file_count": 0, "note": "", "updated_by": "", "updated_at": ""}
        return dict(row)

    def pending_uploads(self) -> list[dict[str, Any]]:
        """本机执行器要处理的网盘上传请求（按钮点过、还没传的批次）。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM batch_archive WHERE status = 'requested' AND batch_id NOT IN "
                "(SELECT batch_id FROM zero_stock_reviews WHERE decision!='has_plan') ORDER BY updated_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def media_for_room(self, roomid: str, archive_db: Path | None = None) -> list[dict[str, Any]]:
        """列出某群的全部媒体文件，供本机执行器下载后传内网网盘。

        媒体记录在 archive.db（另一个库），所以这里单独连一次。
        file_path 只返回相对 media 目录的文件名，执行器拼自己的临时目录用。
        """
        db = Path(archive_db) if archive_db else self.db_path.with_name("archive.db")
        if not db.exists():
            return []
        out: list[dict[str, Any]] = []
        with sqlite3.connect(db) as conn:
            conn.row_factory = sqlite3.Row
            cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)")}
            key = "parent_msgid" if "parent_msgid" in cols else "msgid"
            # 按消息顺序走一遍，给每个文件带上「它之前最近一句有文字的话」。
            # 供应商发图时通常先说一句「这是 XX 的图」，那句话就是归属依据。
            sql = (
                "SELECT m.{k} AS parent, m.file_name, m.file_path, m.byte_size, m.media_type,"
                " msg.msgid, msg.raw_json, msg.seq"
                " FROM media_files m JOIN messages msg ON msg.msgid = m.{k}"
                " WHERE msg.roomid = ? ORDER BY msg.seq"
            ).format(k=key)
            rows = conn.execute(sql, (str(roomid),)).fetchall()

            # 该群所有文本消息，用来给文件找上文
            texts = []
            for r in conn.execute(
                "SELECT seq, raw_json FROM messages WHERE roomid = ? ORDER BY seq",
                (str(roomid),),
            ):
                try:
                    raw = json.loads(r["raw_json"] or "{}")
                    if raw.get("msgtype") == "text":
                        t = str((raw.get("text") or {}).get("content") or "").strip()
                        if t:
                            texts.append((int(r["seq"] or 0), t))
                except Exception:
                    continue

            for r in rows:
                fp = str(r["file_path"] or "")
                seq_no = int(r["seq"] or 0)
                context = ""
                for s, t in texts:
                    if s <= seq_no:
                        context = t
                    else:
                        break
                out.append({
                    "name": str(r["file_name"] or Path(fp).name),
                    "file": Path(fp).name,
                    "size": int(r["byte_size"] or 0),
                    "type": str(r["media_type"] or ""),
                    "msgid": str(r["msgid"] or ""),
                    "context": context[:500],
                })
        return out

    def todos_for_batch(self, batch_id: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM todos WHERE batch_id = ? ORDER BY id", (str(batch_id),)
            ).fetchall()
        return [dict(r) for r in rows]

    def group_by_roomid(self, roomid: str) -> dict[str, Any] | None:
        if not roomid:
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM supplier_groups WHERE roomid = ?", (str(roomid),)
            ).fetchone()
        return dict(row) if row else None

    def todo_by_id(self, todo_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM todos WHERE id = ?", (int(todo_id),)).fetchone()
        return dict(row) if row else None

    def todos_for(self, role: str | None, status: str = "open") -> list[dict[str, Any]]:
        sql = "SELECT * FROM todos WHERE 1=1"
        args: list[Any] = []
        if role and role != "admin":
            sql += " AND role = ?"
            args.append(role)
        if status != "all":
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY batch_id, id"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
            draft_rows = conn.execute(
                "SELECT todo_id, target_type, content FROM template_drafts WHERE todo_id>0"
            ).fetchall() if rows else []
        draft_map = {(int(r["todo_id"]), str(r["target_type"])): str(r["content"] or "") for r in draft_rows}
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["evidence"] = json.loads(item.get("evidence") or "[]")
            except ValueError:
                item["evidence"] = []
            item["role_label"] = ROLE_LABELS.get(item["role"], item["role"])
            typ = "developer_private" if str(item.get("role") or "") == "developer" else "supplier_group"
            custom = draft_map.get((int(item["id"]), typ))
            if custom and str(item.get("status") or "") == "open":
                item["note"] = custom
                item["template_custom"] = True
            out.append(item)
        return out

    def todo_counts(self) -> dict[str, dict[str, int]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT role, status, COUNT(*) n FROM todos GROUP BY role, status"
            ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["role"], {})[r["status"]] = r["n"]
        return out

    def set_todo_status(self, todo_id: int, status: str, user_name: str, note: str = "") -> bool:
        if status not in ("open", "done", "rejected"):
            return False
        with self._conn() as conn:
            result = conn.execute(
                "UPDATE todos SET status = ?, handled_by = ?, handled_at = ?, note = ? WHERE id = ?"
                " AND source NOT LIKE 'zero_stock:%' AND batch_id NOT IN "
                "(SELECT batch_id FROM zero_stock_reviews WHERE decision!='has_plan')",
                (status, user_name, now(), note, todo_id),
            )
        return bool(result.rowcount)

    def set_todo_role(self, todo_id: int, role: str) -> bool:
        with self._conn() as conn:
            conn.execute("UPDATE todos SET role = ? WHERE id = ?", (role, todo_id))
        return True

    def set_todo_note(self, todo_id: int, note: str) -> bool:
        with self._conn() as conn:
            conn.execute("UPDATE todos SET note = ? WHERE id = ?", (note, todo_id))
        return True

    # ---------- 批次入口、模板版本与回流 ----------

    def save_batch_intake(
        self, batch_id: str, supplier_code: str, supplier_name: str,
        confirmed_by: str, note: str = ""
    ) -> dict[str, Any]:
        bid = str(batch_id or "").strip()
        code = str(supplier_code or "").strip().upper()
        name = str(supplier_name or "").strip()
        if not bid or not code or not name:
            raise ValueError("供应商缩写、中文全称、批次编号都不能为空")
        ts = now()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO batch_intake (batch_id,supplier_code,supplier_name,confirmed_by,confirmed_at,note)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
                "supplier_code=excluded.supplier_code, supplier_name=excluded.supplier_name,"
                "confirmed_by=excluded.confirmed_by, confirmed_at=excluded.confirmed_at, note=excluded.note",
                (bid, code, name, str(confirmed_by or ""), ts, str(note or "")[:1000]),
            )
            row = conn.execute("SELECT * FROM batch_intake WHERE batch_id=?", (bid,)).fetchone()
        return dict(row) if row else {}

    def batch_intake(self, batch_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM batch_intake WHERE batch_id=?", (str(batch_id),)).fetchone()
        return dict(row) if row else None

    def developer_roster_selection(self, batch_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM batch_developer_roster_selections WHERE batch_id=? COLLATE NOCASE",(batch_id,)).fetchone()
        return dict(row) if row else {}

    @staticmethod
    def _roster_member_hash(fingerprint: str, sku: str) -> str:
        value=fingerprint+"\n"+str(sku).strip().casefold()
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def save_developer_roster_selection(self, batch_id: str, candidate: dict[str, Any], note: str) -> None:
        bid=str(batch_id or "").strip().upper()
        # The caller validates a fresh candidate against the local development archive.
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT batch_id FROM batch_registry WHERE batch_id=? COLLATE NOCASE UNION SELECT batch_id FROM batch_intake WHERE batch_id=? COLLATE NOCASE",(bid,bid)).fetchone():
                raise ValueError("没有此批次的登记记录")
            conn.execute("""INSERT INTO batch_developer_roster_selections
                (batch_id,fingerprint,source_sha256,source_seq,sku_set_sha256,note,selected_at)
                VALUES(?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                ON CONFLICT(batch_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                source_sha256=excluded.source_sha256,source_seq=excluded.source_seq,
                sku_set_sha256=excluded.sku_set_sha256,note=excluded.note,selected_at=excluded.selected_at""",
                (bid,candidate["fingerprint"],candidate["source_sha256"],candidate["source_seq"],candidate["sku_set_sha256"],str(note or "")[:500]))
            fingerprint=candidate["fingerprint"]
            conn.execute("DELETE FROM batch_developer_roster_memberships WHERE batch_id=?",(bid,))
            conn.executemany("INSERT INTO batch_developer_roster_memberships(batch_id,fingerprint,sku_sha256) VALUES(?,?,?)",
                             [(bid,fingerprint,self._roster_member_hash(fingerprint,sku)) for sku in candidate["skus"]])

    def bind_batch_group(self, batch_id: str, roomid: str) -> int:
        bid = str(batch_id or "").strip().upper()
        rid = str(roomid or "").strip()
        if not bid or not rid:
            raise ValueError("需要批次编号和供应商群")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            batch = conn.execute("SELECT supplier_code FROM batch_registry WHERE batch_id=? COLLATE NOCASE", (bid,)).fetchone()
            intake = conn.execute("SELECT supplier_code FROM batch_intake WHERE batch_id=? COLLATE NOCASE", (bid,)).fetchone()
            if not batch and not intake:
                raise ValueError("找不到该批次，不能绑定供应商群")
            group = conn.execute("SELECT supplier_code,group_name FROM supplier_groups WHERE roomid=?", (rid,)).fetchone()
            if not group or any(word in (group["group_name"] or "") for word in ("资料整理","运营部","内部群","产品信息通知")):
                raise ValueError("请选择已登记的供应商群")
            codes = {str(row["supplier_code"]).strip().upper() for row in (intake,batch) if row and row["supplier_code"]}
            if len(codes)>1:
                raise ValueError("批次登记与入口确认中的供应商编号不一致")
            code = next(iter(codes),"")
            group_code = str(group["supplier_code"] or "").strip().upper()
            if code and group_code and code != group_code:
                raise ValueError("供应商群编号与批次不一致")
            conn.execute("INSERT INTO batch_supplier_bindings(batch_id,roomid) VALUES(?,?) "
                         "ON CONFLICT(batch_id) DO UPDATE SET roomid=excluded.roomid",(bid, rid))
            cur = conn.execute(
                "UPDATE todos SET roomid=? WHERE batch_id=? COLLATE NOCASE AND status='open'",
                (rid, bid),
            )
            return int(cur.rowcount)

    def get_template_draft(
        self, todo_id: int = 0, batch_id: str = "", target_type: str = "supplier_group"
    ) -> dict[str, Any] | None:
        typ = str(target_type or "supplier_group")
        with self._conn() as conn:
            if int(todo_id or 0) == 0:
                row = conn.execute(
                    "SELECT batch_id, 0 AS todo_id, roomid, target_type, content, version, updated_by, updated_at "
                    "FROM batch_template_drafts WHERE batch_id=? AND target_type=?",
                    (str(batch_id or ""), typ),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM template_drafts WHERE todo_id=? AND target_type=?",
                    (int(todo_id or 0), typ),
                ).fetchone()
        return dict(row) if row else None

    def set_template_draft(
        self, todo_id: int, batch_id: str, roomid: str, target_type: str,
        content: str, updated_by: str
    ) -> dict[str, Any]:
        content = str(content or "").strip()
        if not content:
            raise ValueError("模板内容不能为空")
        tid = int(todo_id or 0)
        bid = str(batch_id or "")
        typ = str(target_type or "supplier_group")
        ts = now()
        with self._conn() as conn:
            if tid == 0:
                old = conn.execute(
                    "SELECT version FROM batch_template_drafts WHERE batch_id=? AND target_type=?",
                    (bid, typ),
                ).fetchone()
                ver = int(old["version"] or 0) + 1 if old else 1
                conn.execute(
                    "INSERT INTO batch_template_drafts (batch_id,target_type,roomid,content,version,updated_by,updated_at)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(batch_id,target_type) DO UPDATE SET "
                    "roomid=excluded.roomid, content=excluded.content, version=excluded.version,"
                    "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    (bid, typ, str(roomid or ""), content[:12000], ver, str(updated_by or ""), ts),
                )
                row = conn.execute(
                    "SELECT batch_id, 0 AS todo_id, roomid, target_type, content, version, updated_by, updated_at "
                    "FROM batch_template_drafts WHERE batch_id=? AND target_type=?",
                    (bid, typ),
                ).fetchone()
            else:
                old = conn.execute(
                    "SELECT version FROM template_drafts WHERE todo_id=? AND target_type=?",
                    (tid, typ),
                ).fetchone()
                ver = int(old["version"] or 0) + 1 if old else 1
                conn.execute(
                    "INSERT INTO template_drafts (todo_id,batch_id,roomid,target_type,content,version,updated_by,updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(todo_id,target_type) DO UPDATE SET "
                    "batch_id=excluded.batch_id, roomid=excluded.roomid, content=excluded.content,"
                    "version=excluded.version, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    (tid, bid, str(roomid or ""), typ, content[:12000], ver,
                     str(updated_by or ""), ts),
                )
                row = conn.execute(
                    "SELECT * FROM template_drafts WHERE todo_id=? AND target_type=?",
                    (tid, typ),
                ).fetchone()
        return dict(row) if row else {}

    def _archive_baseline(self, roomid: str) -> int:
        archive = self.db_path.with_name("archive.db")
        if not archive.exists():
            return 0
        try:
            with sqlite3.connect(str(archive)) as conn:
                if roomid:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(seq),0) FROM messages WHERE roomid=? AND seq<900000",
                        (str(roomid),),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(seq),0) FROM messages WHERE roomid='' AND seq<900000"
                    ).fetchone()
            return int(row[0] or 0)
        except sqlite3.Error:
            return 0

    def record_template_copy(
        self, todo_ids: list[int], batch_id: str, roomid: str, target_type: str,
        content: str, copied_by: str
    ) -> int:
        body = str(content or "").strip()
        if not body:
            raise ValueError("模板内容不能为空")
        ids = sorted({int(x) for x in (todo_ids or []) if int(x or 0) > 0})
        if not ids:
            ids = [0]
        baseline = self._archive_baseline(roomid)
        ts = now()
        with self._conn() as conn:
            cur_id = 0
            for tid in ids:
                cur = conn.execute(
                    "INSERT INTO template_copies (todo_id,batch_id,roomid,target_type,content,baseline_seq,copied_by,copied_at,status)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (tid, str(batch_id or ""), str(roomid or ""), str(target_type or "supplier_group"),
                     body[:12000], baseline, str(copied_by or ""), ts, "copied"),
                )
                cur_id = int(cur.lastrowid)
        return cur_id

    @staticmethod
    def _message_text(raw: dict[str, Any]) -> str:
        value = raw.get("text")
        if isinstance(value, dict):
            return str(value.get("content") or "")
        return str(value or "")

    def _template_has_reply(self, copy_row: dict[str, Any]) -> bool:
        archive = self.db_path.with_name("archive.db")
        if not archive.exists():
            return False
        content = re.sub(r"\s+", "", str(copy_row.get("content") or ""))
        if not content:
            return False
        prefix = content[:36]
        roomid = str(copy_row.get("roomid") or "")
        baseline = int(copy_row.get("baseline_seq") or 0)
        try:
            with sqlite3.connect(str(archive)) as conn:
                rows = conn.execute(
                    "SELECT seq,msgtype,raw_json FROM messages "
                    "WHERE seq>? AND seq<900000 AND roomid=? ORDER BY seq",
                    (baseline, roomid),
                ).fetchall()
        except sqlite3.Error:
            return False
        sent_seq = 0
        for seq, msgtype, raw_json in rows:
            try:
                raw = json.loads(raw_json or "{}")
            except (TypeError, ValueError):
                raw = {}
            text = re.sub(r"\s+", "", self._message_text(raw))
            if text and (prefix in text or text[:36] in content):
                sent_seq = int(seq)
                break
        if not sent_seq:
            return False
        for seq, msgtype, raw_json in rows:
            if int(seq) <= sent_seq:
                continue
            try:
                raw = json.loads(raw_json or "{}")
            except (TypeError, ValueError):
                raw = {}
            text = re.sub(r"\s+", "", self._message_text(raw))
            if text or str(msgtype or "") in {"image", "file", "voice", "chatrecord"}:
                return True
        return False

    def _apply_template_completion(self, conn: sqlite3.Connection, row: dict[str, Any]) -> bool:
        copies = conn.execute(
            "SELECT * FROM template_copies WHERE todo_id=? AND status='copied' ORDER BY id DESC",
            (int(row["id"]),),
        ).fetchall()
        for cp in copies:
            if self._template_has_reply(dict(cp)):
                conn.execute(
                    "UPDATE template_copies SET status='completed' WHERE id=?",
                    (int(cp["id"]),),
                )
                conn.execute(
                    "UPDATE todos SET status='done', handled_by=?, handled_at=?, note=? WHERE id=?",
                    ("系统（检测到发送并收到回复）", now(),
                     "已检测到模板消息及供应商回复，字段已由最新整理结果确认",
                     int(row["id"])),
                )
                return True
        return False

    def add_acceptance(self, kind: str, batch_id: str, summary: str, detail_json: str = "") -> int:
        """AI 产出验收项：unaudited 待人工审核。"""
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO acceptances (kind, batch_id, summary, detail_json, status, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (kind[:40], batch_id[:60], summary[:500], detail_json[:8000], "unaudited", now()),
            )
            return int(cur.lastrowid)

    def upsert_acceptance(self, kind: str, batch_id: str, summary: str,
                          detail_json: str = "") -> None:
        """按批次维护一条验收项：已有就更新摘要/明细，**不动已定的验收结论**。

        每轮重算都会调用，所以不能每次新增——否则验收台会被同一个批次刷屏；
        也不能把已通过的重新打回 unaudited。
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM acceptances WHERE kind=? AND batch_id=? ORDER BY id DESC LIMIT 1",
                (kind[:40], batch_id[:60])).fetchone()
            if row:
                conn.execute("UPDATE acceptances SET summary=?, detail_json=? WHERE id=?",
                             (summary[:500], detail_json[:8000], int(row["id"])))
                return
            conn.execute(
                "INSERT INTO acceptances (kind, batch_id, summary, detail_json, status, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (kind[:40], batch_id[:60], summary[:500], detail_json[:8000], "unaudited", now()),
            )

    def acceptances_for(self, status: str = "unaudited") -> list[dict[str, Any]]:
        sql = "SELECT * FROM acceptances"
        args: list[Any] = []
        if status != "all":
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT 200"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def decide_acceptance(self, aid: int, status: str, admin_name: str, note: str = "") -> bool:
        """验收决定：approved 通过 / rejected 打回。"""
        if status not in ("approved", "rejected"):
            return False
        with self._conn() as conn:
            conn.execute(
                "UPDATE acceptances SET status=?, decided_by=?, decided_at=?, note=? WHERE id=?",
                (status, admin_name, now(), note[:500], aid),
            )
        return True

    def add_dialog(self, todo_id: int, role: str, content: str) -> None:
        """立即办理的对话留痕：关闭弹窗再打开还在。"""
        if role not in ("user", "assistant") or not content:
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO execute_dialog (todo_id, role, content, created_at) VALUES (?,?,?,?)",
                (todo_id, role, content[:4000], now()),
            )

    def dialog_for(self, todo_id: int) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT role, content, created_at FROM execute_dialog WHERE todo_id = ? ORDER BY id",
                (todo_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_todo_detail(self, todo_id: int, detail: str) -> bool:
        with self._conn() as conn:
            conn.execute("UPDATE todos SET detail = ? WHERE id = ?", (detail, todo_id))
        return True

    # ---------- 反馈 ----------

    def add_feedback(self, user_id: int, role: str, question: str, answer: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO feedback (user_id, role, question, answer, created_at) VALUES (?,?,?,?,?)",
                (user_id, role, question, answer, now()),
            )
            return int(cur.lastrowid)

    def feedback_for(self, user_id: int | None, role: str) -> list[dict[str, Any]]:
        sql = "SELECT f.*, u.display_name FROM feedback f JOIN users u ON u.id = f.user_id"
        args: list[Any] = []
        if role != "admin" and user_id is not None:
            sql += " WHERE f.user_id = ?"
            args.append(user_id)
        sql += " ORDER BY f.id DESC LIMIT 200"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    # ---------- 规则建议 ----------

    def add_suggestion(self, user_id: int, role: str, title: str, detail: str, target: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO suggestions (user_id, role, title, detail, target, status, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (user_id, role, title[:200], detail[:2000], target[:200], "pending", now()),
            )
            return int(cur.lastrowid)

    def suggestions_for(self, user_id: int | None, role: str, status: str = "all") -> list[dict[str, Any]]:
        sql = "SELECT s.*, u.display_name FROM suggestions s JOIN users u ON u.id = s.user_id"
        cond, args = [], []
        if role != "admin" and user_id is not None:
            cond.append("s.user_id = ?")
            args.append(user_id)
        if status != "all":
            cond.append("s.status = ?")
            args.append(status)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY s.id DESC LIMIT 200"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["role_label"] = ROLE_LABELS.get(item["role"], item["role"])
            out.append(item)
        return out

    def decide_suggestion(self, sid: int, status: str, admin_name: str, note: str = "") -> dict[str, Any] | None:
        """管理员批准或驳回。返回该条建议，便于写改动记录。"""
        if status not in ("approved", "rejected"):
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE suggestions SET status = ?, decided_by = ?, decided_at = ?, decision_note = ? WHERE id = ?",
                (status, admin_name, now(), note[:500], sid),
            )
            return dict(row)

    # ---------- 改动记录 ----------

    def add_change(
        self,
        user_id: int,
        feedback_id: int | None,
        kind: str,
        target: str,
        field: str,
        old_value: str,
        new_value: str,
        path: str,
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO changes (user_id, feedback_id, kind, target, field, old_value, new_value, path, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (user_id, feedback_id, kind, target, field, old_value, new_value, path, now()),
            )
            return int(cur.lastrowid)

    def changes_for(self, user_id: int | None, role: str) -> list[dict[str, Any]]:
        sql = "SELECT c.*, u.display_name, u.username AS account FROM changes c JOIN users u ON u.id = c.user_id"
        args: list[Any] = []
        if role != "admin" and user_id is not None:
            sql += " WHERE c.user_id = ?"
            args.append(user_id)
        sql += " ORDER BY c.id DESC LIMIT 300"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            users = conn.execute("SELECT role, status, COUNT(*) n FROM users WHERE role != 'admin' GROUP BY role, status").fetchall()
            todos = conn.execute("SELECT status, COUNT(*) n FROM todos GROUP BY status").fetchall()
            fb = conn.execute("SELECT COUNT(*) n FROM feedback").fetchone()["n"]
            ch = conn.execute("SELECT COUNT(*) n FROM changes").fetchone()["n"]
        return {
            "users": [dict(r) for r in users],
            "todos": [dict(r) for r in todos],
            "feedback": fb,
            "changes": ch,
        }
